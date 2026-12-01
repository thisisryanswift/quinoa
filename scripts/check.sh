#!/bin/bash
# Canonical local/CI quality gate for Quinoa.
# Run from the project root.
#
# Usage:
#   ./scripts/check.sh         # Full gate (requires libpipewire-0.3-dev)
#   ./scripts/check.sh --mock  # Mock-only gate (no PipeWire headers required)

set -euo pipefail

cd "$(dirname "$0")/.."

MOCK_ONLY=false
if [[ "${1:-}" == "--mock" ]]; then
    MOCK_ONLY=true
elif [[ -n "${1:-}" ]]; then
    echo "Usage: $0 [--mock]" >&2
    exit 2
fi

if [[ "$MOCK_ONLY" == false ]] && ! pkg-config --exists libpipewire-0.3 2>/dev/null; then
    echo "ERROR: libpipewire-0.3 development headers not found." >&2
    echo "Install pipewire-devel (Fedora) / libpipewire-0.3-dev (Debian/Ubuntu)," >&2
    echo "or run ./scripts/check.sh --mock for the mock-audio verification suite." >&2
    exit 1
fi

UV_RUN=(uv run)
if [[ "$MOCK_ONLY" == true ]]; then
    UV_RUN=(uv run --no-sync)
fi

echo "==> uv lock --check"
uv lock --check

if [[ "$MOCK_ONLY" == true ]]; then
    echo "==> uv sync --locked --all-groups --no-install-project"
    uv sync --locked --all-groups --no-install-project
fi

echo "==> ${UV_RUN[*]} ruff format --check quinoa tests"
"${UV_RUN[@]}" ruff format --check quinoa tests

echo "==> ${UV_RUN[*]} ruff check quinoa tests"
"${UV_RUN[@]}" ruff check quinoa tests

echo "==> ${UV_RUN[*]} mypy quinoa tests"
"${UV_RUN[@]}" mypy quinoa tests

echo "==> Build mock audio extension for Python tests"
(
    cd quinoa_audio
    "${UV_RUN[@]}" maturin develop --no-default-features --features extension-module,mock
)

echo "==> ${UV_RUN[*]} pytest tests/python"
"${UV_RUN[@]}" pytest tests/python

# Pin PyO3 to the exact uv-managed Python executable and ensure Cargo test
# executables can find its libpython.
PYO3_PYTHON_EXE="$("${UV_RUN[@]}" python -c 'import sys; print(sys.executable)')"
export PYO3_PYTHON="$PYO3_PYTHON_EXE"
export LD_LIBRARY_PATH="$("$PYO3_PYTHON_EXE" -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))')${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"

echo "==> cargo fmt --all -- --check"
cargo fmt --all -- --check

if [[ "$MOCK_ONLY" == false ]]; then
    echo "==> cargo check --locked --no-default-features --features real-audio"
    cargo check --locked --no-default-features --features real-audio
fi

echo "==> cargo check --locked --no-default-features --features mock"
cargo check --locked --no-default-features --features mock

echo "==> cargo test --locked --no-default-features --features mock"
cargo test --locked --no-default-features --features mock

if [[ "$MOCK_ONLY" == false ]]; then
    echo "==> cargo test --locked --no-default-features --features real-audio"
    cargo test --locked --no-default-features --features real-audio

    echo "==> Restore real PipeWire extension"
    uv run maturin develop
fi

echo "==> bash -n scripts/bundle.sh"
bash -n scripts/bundle.sh

echo "==> desktop-file-validate quinoa.desktop"
if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate quinoa.desktop
else
    echo "desktop-file-validate not installed; skipping desktop entry validation."
    echo "Install desktop-file-utils to run this check locally, or rely on CI."
fi

if [[ "$MOCK_ONLY" == true ]]; then
    echo "All mock checks passed (real-audio PipeWire checks skipped)."
else
    echo "All checks passed."
fi
