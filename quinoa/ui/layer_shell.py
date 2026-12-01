"""Platform surface adapter for the Hover Pill (ADR 0003).

Isolates KDE Plasma Wayland layer-shell (``zwlr_layer_shell_v1``) surface
pinning behind a thin adapter with an automatic fallback to a standard
non-focus-stealing floating PyQt6 tool window on X11, non-layer-shell Wayland
compositors, and headless CI.
"""

from __future__ import annotations

import ctypes
import importlib
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, cast

from PyQt6 import sip
from PyQt6.QtCore import QLibraryInfo, QMargins, QObject, QPoint, Qt
from PyQt6.QtGui import QCursor, QGuiApplication
from PyQt6.QtWidgets import QWidget

from quinoa.constants import HOVER_PILL_MARGIN

logger = logging.getLogger("quinoa")

# LayerShellQt::Window enum values (KDE Plasma 6 libLayerShellQtInterface.so.6)
_LAYER_OVERLAY = 3
_ANCHOR_TOP = 1
_ANCHOR_BOTTOM = 2
_ANCHOR_LEFT = 4
_ANCHOR_RIGHT = 8
_KEYBOARD_INTERACTIVITY_NONE = 0

_SYMBOL_WINDOW_GET = "_ZN12LayerShellQt6Window3getEP7QWindow"
_SYMBOL_SET_LAYER = "_ZN12LayerShellQt6Window8setLayerENS0_5LayerE"
_SYMBOL_SET_ANCHORS = "_ZN12LayerShellQt6Window10setAnchorsE6QFlagsINS0_6AnchorEE"
_SYMBOL_SET_EXCLUSIVE_ZONE = "_ZN12LayerShellQt6Window16setExclusiveZoneEi"
_SYMBOL_SET_KEYBOARD_INTERACTIVITY = (
    "_ZN12LayerShellQt6Window24setKeyboardInteractivityENS0_21KeyboardInteractivityE"
)
_SYMBOL_SET_MARGINS = "_ZN12LayerShellQt6Window10setMarginsERK8QMargins"
_SYMBOL_SET_SCOPE = "_ZN12LayerShellQt6Window8setScopeERK7QString"


class _QMarginsStruct(ctypes.Structure):
    """Binary layout matching Qt6 ``QMargins`` (left, top, right, bottom)."""

    _fields_ = [
        ("left", ctypes.c_int),
        ("top", ctypes.c_int),
        ("right", ctypes.c_int),
        ("bottom", ctypes.c_int),
    ]


class SurfaceMode(Enum):
    """Active surface presentation mode for the Hover Pill."""

    LAYER_SHELL = "layer_shell"
    TOOL_WINDOW_FALLBACK = "tool_window_fallback"


class SurfaceAnchor(Enum):
    """Screen corner where the Hover Pill is pinned."""

    TOP_RIGHT = "top_right"
    TOP_LEFT = "top_left"
    BOTTOM_RIGHT = "bottom_right"
    BOTTOM_LEFT = "bottom_left"


@dataclass(frozen=True)
class SurfaceConfig:
    """Configuration for pinning the Hover Pill to a screen edge."""

    anchor: SurfaceAnchor = SurfaceAnchor.TOP_RIGHT
    margin_top: int = HOVER_PILL_MARGIN
    margin_right: int = HOVER_PILL_MARGIN
    margin_bottom: int = HOVER_PILL_MARGIN
    margin_left: int = HOVER_PILL_MARGIN
    namespace: str = "quinoa-hover-pill"


class LayerShellBackend(Protocol):
    """Low-level ``zwlr_layer_shell_v1`` surface configuration backend."""

    def is_available(self) -> bool:
        """Return True when the layer-shell runtime is active and usable."""
        ...

    def apply_surface(self, widget: QWidget, config: SurfaceConfig) -> bool:
        """Configure ``widget`` as an edge-pinned, non-focus-stealing layer-shell surface."""
        ...


class HoverPillSurfaceAdapter(Protocol):
    """Platform boundary decoupling Hover Pill UI state from windowing details."""

    @property
    def mode(self) -> SurfaceMode:
        """Return the currently active surface mode."""
        ...

    def configure(self, widget: QWidget, config: SurfaceConfig) -> None:
        """Apply platform window flags and surface attributes to ``widget``."""
        ...

    def reposition(self, widget: QWidget) -> None:
        """Adjust size and keep ``widget`` aligned with its configured screen edge."""
        ...

    def present(self, widget: QWidget) -> None:
        """Show ``widget`` without stealing focus from the active Call window."""
        ...

    def hide(self, widget: QWidget) -> None:
        """Hide ``widget``."""
        ...


def _anchor_mask(anchor: SurfaceAnchor) -> int:
    if anchor is SurfaceAnchor.TOP_RIGHT:
        return _ANCHOR_TOP | _ANCHOR_RIGHT
    if anchor is SurfaceAnchor.TOP_LEFT:
        return _ANCHOR_TOP | _ANCHOR_LEFT
    if anchor is SurfaceAnchor.BOTTOM_RIGHT:
        return _ANCHOR_BOTTOM | _ANCHOR_RIGHT
    return _ANCHOR_BOTTOM | _ANCHOR_LEFT


def _is_bundled_pyqt_qt(qt_lib_dir: str) -> bool:
    """Return True if Qt6 libraries come from a bundled PyQt6 wheel rather than system Qt6."""
    normalized = qt_lib_dir.replace("\\", "/").lower()
    return (
        "/pyqt6/qt6" in normalized
        or "site-packages/pyqt6" in normalized
        or "dist-packages/pyqt6" in normalized
    )


class LayerShellQtBackend:
    """KDE Plasma Wayland ``zwlr_layer_shell_v1`` backend via per-window LayerShellQt probing.

    Activates on Wayland without requiring global ``QT_WAYLAND_SHELL_INTEGRATION=layer-shell``
    (which would affect every top-level Qt window). Prefers installed ``LayerShellQt`` Python
    bindings when present, and otherwise uses guarded ``ctypes`` access to
    ``libLayerShellQtInterface.so.6`` only when PyQt6 shares the system Qt6 ABI.
    Any load, ABI, or invocation failure returns False so the adapter degrades cleanly to the
    floating tool-window fallback.
    """

    def __init__(
        self,
        *,
        platform_name: str | None = None,
        env: Mapping[str, str] | None = None,
        library_name: str = "libLayerShellQtInterface.so.6",
        python_bindings: Any | None = None,
        probe_python_bindings: bool = True,
        qt_lib_dir: str | None = None,
        library_loader: Callable[[str], Any] | None = None,
        scope_setter: Callable[[Any, str], None] | None = None,
    ) -> None:
        self._platform_name = platform_name
        self._env = env if env is not None else os.environ
        self._library_name = library_name
        self._python_bindings: Any | None = python_bindings
        self._python_bindings_probed = python_bindings is not None or not probe_python_bindings
        self._qt_lib_dir = qt_lib_dir
        self._library_loader: Callable[[str], Any] = (
            library_loader if library_loader is not None else ctypes.CDLL
        )
        self._scope_setter = scope_setter
        self._lib: Any | None = None

    def _effective_platform_name(self) -> str:
        if self._platform_name is not None:
            return self._platform_name.lower()
        return QGuiApplication.platformName().lower()

    def _effective_qt_lib_dir(self) -> str:
        if self._qt_lib_dir is not None:
            return self._qt_lib_dir
        return QLibraryInfo.path(QLibraryInfo.LibraryPath.LibrariesPath)

    def _load_python_bindings(self) -> Any | None:
        if self._python_bindings is not None:
            return self._python_bindings
        if self._python_bindings_probed:
            return None
        self._python_bindings_probed = True
        try:
            mod = importlib.import_module("LayerShellQt")
            window_cls = getattr(mod, "Window", None)
            if window_cls is not None and callable(getattr(window_cls, "get", None)):
                self._python_bindings = mod
                return mod
        except Exception as exc:  # noqa: BLE001 — optional runtime bindings
            logger.debug("LayerShellQt Python bindings unavailable: %s", exc)
        return None

    def _is_qt_abi_compatible(self) -> bool:
        """Ensure ctypes LayerShellQt matches the active PyQt6 Qt6 runtime."""
        qt_lib_dir = self._effective_qt_lib_dir()
        if not qt_lib_dir:
            return False
        if _is_bundled_pyqt_qt(qt_lib_dir):
            colocated = os.path.join(qt_lib_dir, self._library_name)
            if not os.path.exists(colocated):
                logger.debug(
                    "Skipping ctypes %s because PyQt6 uses bundled Qt6 (%s); "
                    "falling back to floating tool window",
                    self._library_name,
                    qt_lib_dir,
                )
                return False
        return True

    def _load_library(self) -> Any | None:
        if self._lib is not None:
            return self._lib
        if not self._is_qt_abi_compatible():
            return None
        try:
            lib = self._library_loader(self._library_name)
            for symbol in (
                _SYMBOL_WINDOW_GET,
                _SYMBOL_SET_LAYER,
                _SYMBOL_SET_ANCHORS,
                _SYMBOL_SET_EXCLUSIVE_ZONE,
                _SYMBOL_SET_KEYBOARD_INTERACTIVITY,
                _SYMBOL_SET_MARGINS,
            ):
                getattr(lib, symbol)
            self._lib = lib
            return lib
        except (OSError, AttributeError) as exc:
            logger.debug("LayerShellQt library unavailable (%s): %s", self._library_name, exc)
            return None

    def is_available(self) -> bool:
        if not self._effective_platform_name().startswith("wayland"):
            return False
        if self._load_python_bindings() is not None:
            return True
        return self._load_library() is not None

    def _apply_via_python_bindings(
        self, bindings: Any, window_handle: Any, config: SurfaceConfig
    ) -> bool:
        layer_window = bindings.Window.get(window_handle)
        if layer_window is None:
            return False

        layer_window.setLayer(_LAYER_OVERLAY)
        layer_window.setAnchors(_anchor_mask(config.anchor))
        layer_window.setExclusiveZone(0)
        layer_window.setKeyboardInteractivity(_KEYBOARD_INTERACTIVITY_NONE)
        layer_window.setMargins(
            QMargins(
                config.margin_left,
                config.margin_top,
                config.margin_right,
                config.margin_bottom,
            )
        )
        if config.namespace and hasattr(layer_window, "setScope"):
            layer_window.setScope(config.namespace)
        return True

    def _apply_scope_ctypes(self, lib: Any, layer_window: Any, namespace: str) -> None:
        if not namespace:
            return
        if self._scope_setter is not None:
            self._scope_setter(layer_window, namespace)
            return
        if isinstance(lib, ctypes.CDLL):
            # LayerShellQt::Window is a QObject with Q_PROPERTY(QString scope WRITE setScope).
            wrap_instance = cast(Callable[[int, type[QObject]], QObject | None], sip.wrapinstance)
            qobj = wrap_instance(int(layer_window), QObject)
            if qobj is not None:
                qobj.setProperty("scope", namespace)
        elif hasattr(lib, _SYMBOL_SET_SCOPE):
            getattr(lib, _SYMBOL_SET_SCOPE)(layer_window, namespace)

    def apply_surface(self, widget: QWidget, config: SurfaceConfig) -> bool:
        try:
            # Ensure the native QWindow exists before attaching LayerShellQt properties.
            widget.winId()
            window_handle = widget.windowHandle()
            if window_handle is None:
                return False

            bindings = self._load_python_bindings()
            if bindings is not None:
                return self._apply_via_python_bindings(bindings, window_handle, config)

            lib = self._load_library()
            if lib is None:
                return False

            unwrap_instance = cast(Callable[[Any], int], sip.unwrapinstance)
            qwindow_ptr = ctypes.c_void_p(unwrap_instance(window_handle))
            window_get = getattr(lib, _SYMBOL_WINDOW_GET)
            window_get.argtypes = [ctypes.c_void_p]
            window_get.restype = ctypes.c_void_p

            layer_window = window_get(qwindow_ptr)
            if not layer_window:
                return False

            set_layer = getattr(lib, _SYMBOL_SET_LAYER)
            set_layer.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_layer.restype = None
            set_layer(layer_window, _LAYER_OVERLAY)

            set_anchors = getattr(lib, _SYMBOL_SET_ANCHORS)
            set_anchors.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_anchors.restype = None
            set_anchors(layer_window, _anchor_mask(config.anchor))

            set_exclusive = getattr(lib, _SYMBOL_SET_EXCLUSIVE_ZONE)
            set_exclusive.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_exclusive.restype = None
            set_exclusive(layer_window, 0)

            set_keyboard = getattr(lib, _SYMBOL_SET_KEYBOARD_INTERACTIVITY)
            set_keyboard.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_keyboard.restype = None
            set_keyboard(layer_window, _KEYBOARD_INTERACTIVITY_NONE)

            margins = _QMarginsStruct(
                left=config.margin_left,
                top=config.margin_top,
                right=config.margin_right,
                bottom=config.margin_bottom,
            )
            set_margins = getattr(lib, _SYMBOL_SET_MARGINS)
            set_margins.argtypes = [ctypes.c_void_p, ctypes.POINTER(_QMarginsStruct)]
            set_margins.restype = None
            set_margins(layer_window, ctypes.byref(margins))

            self._apply_scope_ctypes(lib, layer_window, config.namespace)
            return True
        except Exception as exc:  # noqa: BLE001 — native boundary must always fall back safely
            logger.warning("Failed to configure Wayland layer-shell surface: %s", exc)
            return False


class ToolWindowSurfaceAdapter:
    """Standard floating PyQt6 tool-window fallback adapter.

    Used on X11, non-layer-shell Wayland compositors, and headless CI.
    """

    def __init__(self) -> None:
        self._config = SurfaceConfig()

    @property
    def mode(self) -> SurfaceMode:
        return SurfaceMode.TOOL_WINDOW_FALLBACK

    def configure(self, widget: QWidget, config: SurfaceConfig) -> None:
        self._config = config
        widget.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    def reposition(self, widget: QWidget) -> None:
        widget.adjustSize()
        size = widget.sizeHint().expandedTo(widget.size())

        custom_pos = getattr(widget, "custom_position", None)
        if isinstance(custom_pos, QPoint):
            target_screen = (
                QGuiApplication.screenAt(custom_pos)
                or QGuiApplication.screenAt(QCursor.pos())
                or QGuiApplication.primaryScreen()
            )
            if target_screen is None:
                widget.move(custom_pos)
                return
            geo = target_screen.availableGeometry()
            x = max(geo.left(), min(custom_pos.x(), geo.right() - size.width()))
            y = max(geo.top(), min(custom_pos.y(), geo.bottom() - size.height()))
            widget.move(x, y)
            return

        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        if self._config.anchor in (SurfaceAnchor.TOP_RIGHT, SurfaceAnchor.BOTTOM_RIGHT):
            x = geo.right() - size.width() - self._config.margin_right
        else:
            x = geo.left() + self._config.margin_left

        if self._config.anchor in (SurfaceAnchor.TOP_RIGHT, SurfaceAnchor.TOP_LEFT):
            y = geo.top() + self._config.margin_top
        else:
            y = geo.bottom() - size.height() - self._config.margin_bottom

        widget.move(max(geo.left(), x), max(geo.top(), y))

    def present(self, widget: QWidget) -> None:
        self.reposition(widget)
        widget.show()

    def hide(self, widget: QWidget) -> None:
        widget.hide()


class WaylandLayerShellSurfaceAdapter:
    """Wayland layer-shell surface adapter with automatic tool-window fallback."""

    def __init__(
        self,
        *,
        backend: LayerShellBackend | None = None,
        fallback: ToolWindowSurfaceAdapter | None = None,
    ) -> None:
        self._backend: LayerShellBackend = backend if backend is not None else LayerShellQtBackend()
        self._fallback = fallback if fallback is not None else ToolWindowSurfaceAdapter()
        self._mode = (
            SurfaceMode.LAYER_SHELL
            if self._backend.is_available()
            else SurfaceMode.TOOL_WINDOW_FALLBACK
        )

    @property
    def mode(self) -> SurfaceMode:
        return self._mode

    def configure(self, widget: QWidget, config: SurfaceConfig) -> None:
        if self._mode is SurfaceMode.LAYER_SHELL:
            widget.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            try:
                applied = self._backend.apply_surface(widget, config)
            except Exception as exc:  # noqa: BLE001 — degrade gracefully on backend failure
                logger.warning("Layer-shell backend raised during configure: %s", exc)
                applied = False
            if applied:
                return
            logger.info("Falling back to floating tool window for Hover Pill")
            self._mode = SurfaceMode.TOOL_WINDOW_FALLBACK

        self._fallback.configure(widget, config)

    def reposition(self, widget: QWidget) -> None:
        if self._mode is SurfaceMode.LAYER_SHELL:
            widget.adjustSize()
            return
        self._fallback.reposition(widget)

    def present(self, widget: QWidget) -> None:
        if self._mode is SurfaceMode.LAYER_SHELL:
            widget.adjustSize()
            widget.show()
            return
        self._fallback.present(widget)

    def hide(self, widget: QWidget) -> None:
        widget.hide()


def create_surface_adapter(
    *,
    platform_name: str | None = None,
    backend: LayerShellBackend | None = None,
    env: Mapping[str, str] | None = None,
) -> HoverPillSurfaceAdapter:
    """Select Wayland layer-shell when available, otherwise the tool-window fallback."""
    effective_platform = (
        platform_name.lower()
        if platform_name is not None
        else QGuiApplication.platformName().lower()
    )
    if effective_platform.startswith("wayland"):
        resolved_backend = (
            backend
            if backend is not None
            else LayerShellQtBackend(platform_name=effective_platform, env=env)
        )
        if resolved_backend.is_available():
            return WaylandLayerShellSurfaceAdapter(backend=resolved_backend)

    return ToolWindowSurfaceAdapter()
