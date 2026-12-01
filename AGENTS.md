# Agent Guidelines for Quinoa

Quinoa is a Linux meeting recording, transcription, and note-taking app: Python 3.12+ (PyQt6 GUI, SQLite, Gemini, Google Calendar, FFmpeg) + Rust (`quinoa_audio/`, PipeWire capture exposed via PyO3).

## Context Pointers

Read these before changing the areas they govern:

- **Domain language** — read [GLOSSARY.md](GLOSSARY.md) before naming types, UI copy, config keys, or tickets (`Call`, `Meeting`, `Recording`, `Hover Pill`, `Follow System Default`, `Auto-Stop Countdown`, `Call Ignore List`).
- **Architectural decisions** — read [docs/adr/](docs/adr/) before changing PipeWire Call detection (`0001`), Follow System Default audio routing (`0002`), or Hover Pill / KDE Wayland layer-shell integration (`0003`).
- **Active work & specs** — use `tk` (`.tickets/`): run `tk ready` for unblocked work and `tk show <id>` for full spec/acceptance criteria. Preserve closed ticket records; open a follow-up ticket for new work rather than altering closed history.
- **PyQt6 UI & threading patterns** — load `.agents/skills/pyqt6-dev/SKILL.md` when adding widgets, layouts, or `QThread` workers.

## Verification

Run the canonical quality gate before finishing:

```bash
./scripts/check.sh         # Full gate (requires libpipewire-0.3-dev)
./scripts/check.sh --mock  # Hosts without libpipewire-0.3-dev (skips real-audio Cargo checks)
```

**No-PipeWire host gotcha:** `pyproject.toml` configures Maturin with `real-audio` by default, so plain `uv run ...` or `uv sync` fails when `libpipewire-0.3-dev` is absent. On those hosts, sync with `uv sync --locked --all-groups --no-install-project`, run Python commands with `uv run --no-sync ...`, and build the mock extension via `(cd quinoa_audio && uv run --no-sync maturin develop --no-default-features --features extension-module,mock)` — or simply run `./scripts/check.sh --mock`.

## Unwritten Conventions & Gotchas

- **PyO3 feature boundary:** Maturin builds enable `extension-module` via `pyproject.toml`; normal `cargo check`/`cargo test` must omit `extension-module` and pin `PYO3_PYTHON` + `LD_LIBRARY_PATH` to the `uv` venv Python (handled automatically by `scripts/check.sh`).
- **Headless Qt tests:** Set `os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")` before importing PyQt6 widgets in any new UI test file.
- **QThread lifecycle:** Use cooperative cancellation (`_is_cancelled` / `requestInterruption()`) and emit an unconditional `done` signal from `finally` (avoid shadowing `QThread.finished`; never call `QThread.terminate()`). Retain worker references until `done` fires (see `quinoa/transcription/manager.py` and `quinoa/ui/enhance_worker.py`).
- **Database migrations & time:** Update `_create_schema()` in `quinoa/storage/database.py` with defensive column/table existence checks for existing DBs. Store timestamps as canonical UTC ISO text via `quinoa/datetime_utils.py`.
- **Logging & style:** Use `logging.getLogger("quinoa")` in application code (reserve `print()` for tests). Target Python 3.12+ union syntax (`str | None`). Keep shared constants in `quinoa/constants.py` and shared Qt styles in `quinoa/ui/styles.py`.
- **Secrets & runtime deps:** Gemini API key and File Search store name live in the system keyring (`config.get("api_key")`), not `GEMINI_API_KEY`. `ffmpeg` and `ffprobe` are required in `PATH` at runtime for mixing/trimming.

## Guardrails

- **Offline tests only:** Mock Gemini, Google Calendar, and audio devices in automated tests; make live API/Calendar calls only when explicitly requested.
- **Avoid production state mutation:** `uv run python -m quinoa.main --test` records into `~/Music/Quinoa/` and mutates `~/.local/share/quinoa/quinoa.db`; run it only when intentionally creating recording state.
- **Keep secrets out of git:** Keep API keys, OAuth tokens (`secrets.json`), and local credentials untracked and unprinted.
- **Subagent scope:** Stay within assigned files and ticket scope; run `./scripts/check.sh` (or `--mock` on hosts without PipeWire headers) and report exact commands run and any skipped checks.
