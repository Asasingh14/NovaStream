"""Look and feel for the NovaStream window.

The Sun Valley ttk theme (sv-ttk) gives the window a modern light and dark
look. If it isn't installed, or Tk can't load it, NovaStream falls back to
the built-in "clam" theme with the same named styles, so the app still runs.
"""

import ctypes
import logging
import sys
from tkinter import TclError, ttk
from tkinter import font as tkfont

try:
    import sv_ttk
except ImportError:  # pragma: no cover - sv-ttk is a declared dependency
    sv_ttk = None

try:
    import darkdetect
except ImportError:  # pragma: no cover - darkdetect is a declared dependency
    darkdetect = None

logger = logging.getLogger(__name__)

# Fluent-style status colours that stay readable on each background.
PALETTES = {
    "light": {
        "success": "#0f7b0f",
        "warning": "#9d5d00",
        "error": "#c42b1c",
        "muted": "#5f5f5f",
        "accent": "#005fb8",
    },
    "dark": {
        "success": "#6ccb5f",
        "warning": "#fce100",
        "error": "#ff99a4",
        "muted": "#9d9d9d",
        "accent": "#57c8ff",
    },
}

_FALLBACK_COLORS = {
    "light": {"bg": "#f3f3f3", "fg": "#1c1c1c", "field": "#ffffff", "select": "#005fb8"},
    "dark": {"bg": "#202020", "fg": "#fafafa", "field": "#2b2b2b", "select": "#2f60d8"},
}


def system_appearance():
    """Return "dark" or "light" for the OS appearance ("light" if unknown)."""
    if darkdetect is None:  # pragma: no cover - darkdetect is a declared dependency
        return "light"
    try:
        detected = darkdetect.theme()
    except Exception:  # detection is best effort on every platform
        logger.debug("Could not detect the system appearance", exc_info=True)
        return "light"
    return "dark" if str(detected).lower() == "dark" else "light"


def resolve_appearance(mode):
    """Turn a saved theme mode (system/light/dark) into light or dark."""
    if mode in ("light", "dark"):
        return mode
    return system_appearance()


def _fonts(root, style):
    """Return (title, section, small, body) font names for the active theme."""
    if _uses_sun_valley(style):
        return ("SunValleySubtitleFont", "SunValleyBodyStrongFont", "SunValleyCaptionFont",
                "SunValleyBodyFont")
    family = tkfont.nametofont("TkDefaultFont", root=root).actual("family")
    for name, size, weight in (("NovaTitleFont", 18, "bold"), ("NovaSectionFont", 11, "bold"),
                               ("NovaSmallFont", 9, "normal")):
        try:
            tkfont.nametofont(name, root=root).configure(family=family, size=size, weight=weight)
        except TclError:
            tkfont.Font(root=root, name=name, family=family, size=size, weight=weight)
    return ("NovaTitleFont", "NovaSectionFont", "NovaSmallFont", "TkDefaultFont")


def _use_installed_fonts(root):
    """Point Sun Valley fonts at the platform font when their family is missing.

    sv-ttk asks for Windows 11's "Segoe UI Variable", which macOS, Linux and
    Windows 10 don't have; Tk would then pick an unrelated fallback.
    """
    available = {family.lower() for family in tkfont.families(root)}
    default_family = tkfont.nametofont("TkDefaultFont", root=root).actual("family")
    for name in tkfont.names(root):
        if not name.startswith("SunValley"):
            continue
        named = tkfont.nametofont(name, root=root)
        family = str(named.cget("family"))
        if family.lower() in available:
            continue
        weight = "bold" if "semibold" in family.lower() else "normal"
        named.configure(family=default_family, weight=weight)


# ttk widget classes that take a -foreground option of their own. Their text
# colour should come from the active style instead.
_STYLED_TEXT_CLASSES = {"TLabel"}


def release_widget_colors(widget):
    """Let ttk styles colour widget text again.

    sv-ttk calls tk_setPalette, which writes the theme's plain foreground
    into every widget's -foreground option. That option outranks the style,
    so hint, error and disabled colours would never show. Clearing it hands
    the colour back to the style.
    """
    pending = [widget]
    while pending:
        current = pending.pop()
        if current.winfo_class() in _STYLED_TEXT_CLASSES:
            current.configure(foreground="")
        pending.extend(current.winfo_children())


def watch_theme_changes(root):
    """Clear forced text colours once each theme change has been applied."""
    if getattr(root, "_novastream_watching_theme", False):
        return
    root._novastream_watching_theme = True
    scheduled = {"value": False}

    def release():
        scheduled["value"] = False
        release_widget_colors(root)

    def on_theme_changed(_event):
        if not scheduled["value"]:
            scheduled["value"] = True
            root.after_idle(release)

    root.bind("<<ThemeChanged>>", on_theme_changed, add="+")


def _uses_sun_valley(style):
    return style.theme_use().startswith("sun-valley")


def _style_named_variants(root, style, appearance):
    palette = PALETTES[appearance]
    title, section, small, body = _fonts(root, style)
    style.configure("Title.TLabel", font=title)
    style.configure("Subtitle.TLabel", foreground=palette["muted"])
    style.configure("Section.TLabel", font=section)
    style.configure("Hint.TLabel", foreground=palette["muted"], font=small)
    style.configure("Error.TLabel", foreground=palette["error"], font=small)
    style.configure("Status.TLabel", foreground=palette["muted"], padding=(12, 4))
    style.configure("Treeview", rowheight=28)
    style.configure("Treeview.Heading", font=body)
    return palette


def _apply_fallback(root, style, appearance):
    colors = _FALLBACK_COLORS[appearance]
    style.theme_use("clam")
    style.configure(".", background=colors["bg"], foreground=colors["fg"])
    style.configure("TEntry", fieldbackground=colors["field"], foreground=colors["fg"])
    style.configure("TSpinbox", fieldbackground=colors["field"], foreground=colors["fg"])
    style.configure("Treeview", background=colors["field"], fieldbackground=colors["field"],
                    foreground=colors["fg"])
    style.map("Treeview", background=[("selected", colors["select"])],
              foreground=[("selected", "#ffffff")])
    style.configure("Accent.TButton", foreground="#ffffff", background=colors["select"])
    style.map("TEntry", bordercolor=[("invalid", PALETTES[appearance]["error"])])
    root.configure(background=colors["bg"])


def apply_theme(root, mode="system"):
    """Apply the theme for ``mode`` and return (appearance, palette)."""
    appearance = resolve_appearance(mode)
    style = ttk.Style(root)
    watch_theme_changes(root)
    applied = False
    if sv_ttk is not None:
        try:
            sv_ttk.set_theme(appearance, root)
            _use_installed_fonts(root)
            applied = True
        except (TclError, RuntimeError, TypeError) as e:
            logger.warning("Sun Valley theme unavailable, using the built-in theme: %s", e)
    if not applied:
        _apply_fallback(root, style, appearance)
    palette = _style_named_variants(root, style, appearance)
    return appearance, palette


def enable_hidpi():
    """Ask Windows for crisp (non-blurred) rendering on high-DPI screens.

    Must run before the first Tk window is made. Other platforms already
    render at the right scale, so it does nothing there.
    """
    if sys.platform != "win32":
        return False
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            return False
    return True
