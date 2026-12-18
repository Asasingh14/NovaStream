"""Tests for saved settings, theming and the small GUI helpers."""

import os
from types import SimpleNamespace

import pytest

from src import gui, settings, theme

tk = gui.tk


# ----- settings -------------------------------------------------------------

def test_app_data_dir_posix(monkeypatch, tmp_path):
    monkeypatch.setattr(settings.os, "name", "posix")
    monkeypatch.setattr(settings.os.path, "expanduser", lambda _path: str(tmp_path))
    assert settings.app_data_dir() == os.path.join(str(tmp_path), ".novastream")
    assert settings.settings_file_path() == os.path.join(str(tmp_path), ".novastream", "settings.json")


def test_app_data_dir_windows(monkeypatch):
    monkeypatch.setattr(settings.os, "name", "nt")
    monkeypatch.setenv("APPDATA", "C:/Roaming")
    assert settings.app_data_dir() == os.path.join("C:/Roaming", "NovaStream")


def test_gui_settings_path_uses_app_data(monkeypatch, tmp_path):
    monkeypatch.setattr(settings.os, "name", "posix")
    monkeypatch.setattr(settings.os.path, "expanduser", lambda _path: str(tmp_path))
    assert gui._settings_file_path() == os.path.join(str(tmp_path), ".novastream", "settings.json")


def test_normalize_settings_defaults_for_garbage():
    assert settings.normalize_settings("not a dict") == settings.DEFAULT_SETTINGS


def test_normalize_settings_clamps_and_validates():
    result = settings.normalize_settings(
        {
            "theme": "DARK",
            "output": "  /videos  ",
            "workers": "99",
            "retries": -4,
            "geometry": "1200x800+-10+20",
        },
        max_workers=8,
    )
    assert result == {
        "theme": "dark",
        "output": "/videos",
        "workers": 8,
        "retries": 0,
        "geometry": "1200x800+-10+20",
    }


@pytest.mark.parametrize(
    "raw",
    [
        {"theme": "neon", "output": "   ", "workers": "many", "retries": None, "geometry": "huge"},
        {"output": 5, "geometry": 1},
    ],
)
def test_normalize_settings_rejects_bad_values(raw):
    result = settings.normalize_settings(raw, max_workers=2)
    assert result["theme"] == "system"
    assert result["output"] == "downloads"
    assert result["workers"] == 2
    assert result["retries"] == 3
    assert result["geometry"] == ""


def test_settings_round_trip(tmp_path):
    path = tmp_path / "nested" / "settings.json"
    assert settings.save_settings(str(path), {"theme": "light", "workers": 2}) is True
    loaded = settings.load_settings(str(path), max_workers=16)
    assert loaded["theme"] == "light"
    assert loaded["workers"] == 2


def test_load_settings_missing_file_gives_defaults(tmp_path):
    assert settings.load_settings(str(tmp_path / "none.json")) == settings.DEFAULT_SETTINGS


def test_load_settings_corrupt_file_is_logged(tmp_path, caplog):
    path = tmp_path / "settings.json"
    path.write_text("{broken", encoding="utf-8")
    assert settings.load_settings(str(path)) == settings.DEFAULT_SETTINGS
    assert any("Failed to load settings" in record.getMessage() for record in caplog.records)


def test_save_settings_failure_returns_false(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert settings.save_settings(str(blocker / "settings.json"), {}) is False
    assert any("Failed to save settings" in record.getMessage() for record in caplog.records)


# ----- appearance detection --------------------------------------------------

@pytest.mark.parametrize("detected, expected", [("Dark", "dark"), ("Light", "light"), (None, "light")])
def test_system_appearance(monkeypatch, detected, expected):
    monkeypatch.setattr(theme, "darkdetect", SimpleNamespace(theme=lambda: detected))
    assert theme.system_appearance() == expected


def test_system_appearance_survives_detection_errors(monkeypatch):
    def broken():
        raise OSError("no settings daemon")

    monkeypatch.setattr(theme, "darkdetect", SimpleNamespace(theme=broken))
    assert theme.system_appearance() == "light"


def test_resolve_appearance(monkeypatch):
    monkeypatch.setattr(theme, "system_appearance", lambda: "dark")
    assert theme.resolve_appearance("light") == "light"
    assert theme.resolve_appearance("dark") == "dark"
    assert theme.resolve_appearance("system") == "dark"


# ----- HiDPI -----------------------------------------------------------------

def test_enable_hidpi_does_nothing_off_windows(monkeypatch):
    monkeypatch.setattr(theme.sys, "platform", "linux")
    assert theme.enable_hidpi() is False


def _windll(shcore=None, user32=None):
    return SimpleNamespace(windll=SimpleNamespace(shcore=shcore, user32=user32))


def test_enable_hidpi_on_windows(monkeypatch):
    calls = []
    monkeypatch.setattr(theme.sys, "platform", "win32")
    monkeypatch.setattr(
        theme, "ctypes", _windll(shcore=SimpleNamespace(SetProcessDpiAwareness=lambda level: calls.append(level)))
    )
    assert theme.enable_hidpi() is True
    assert calls == [1]


def test_enable_hidpi_falls_back_to_older_api(monkeypatch):
    calls = []

    def missing(_level):
        raise OSError("shcore missing")

    monkeypatch.setattr(theme.sys, "platform", "win32")
    monkeypatch.setattr(
        theme,
        "ctypes",
        _windll(
            shcore=SimpleNamespace(SetProcessDpiAwareness=missing),
            user32=SimpleNamespace(SetProcessDPIAware=lambda: calls.append("legacy")),
        ),
    )
    assert theme.enable_hidpi() is True
    assert calls == ["legacy"]


def test_enable_hidpi_gives_up_quietly(monkeypatch):
    monkeypatch.setattr(theme.sys, "platform", "win32")
    monkeypatch.setattr(theme, "ctypes", _windll(shcore=None, user32=None))
    assert theme.enable_hidpi() is False


# ----- small GUI helpers ------------------------------------------------------

def test_field_errors_reports_each_field():
    assert gui.field_errors({"url": "x", "download_all": False, "episode_list": ""}) == {
        "url": "Enter a valid http:// or https:// drama URL.",
        "episodes": "Enter an episode selection or enable Download ALL episodes.",
    }
    assert gui.field_errors({"url": "https://a.b", "download_all": True}) == {}


def test_episodes_label():
    assert gui.episodes_label({"download_all": True}) == "All"
    assert gui.episodes_label({"download_all": False, "episode_list": "1-3"}) == "1-3"
    assert gui.episodes_label({"download_all": False}) == "-"


def test_progress_text():
    assert gui.progress_text(0, 1) == "0 of 1 episode finished"
    assert gui.progress_text(3, 5, 1) == "3 of 5 episodes finished, 1 failed"


def test_safe_int():
    class Var:
        def __init__(self, value):
            self.value = value

        def get(self):
            if isinstance(self.value, Exception):
                raise self.value
            return self.value

    assert gui.safe_int(Var(5), 1) == 5
    assert gui.safe_int(Var(tk.TclError("expected integer")), 7) == 7
    assert gui.safe_int(Var("x"), 2) == 2


def test_shortcut_modifier():
    assert gui.shortcut_modifier("aqua") == ("Command", "Cmd")
    assert gui.shortcut_modifier("x11") == ("Control", "Ctrl")
    assert gui.shortcut_modifier("win32") == ("Control", "Ctrl")


def test_is_digits_or_empty():
    assert gui.is_digits_or_empty("")
    assert gui.is_digits_or_empty("12")
    assert not gui.is_digits_or_empty("1a")
    assert not gui.is_digits_or_empty("-1")


def test_open_folder(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", lambda uri: opened.append(uri) or True)
    assert gui.open_folder(str(tmp_path)) is True
    assert opened == [tmp_path.resolve().as_uri()]
    assert gui.open_folder(None) is False
    assert gui.open_folder(str(tmp_path / "missing")) is False


def test_shortcuts_text_uses_platform_label():
    text = gui.shortcuts_text("Cmd")
    assert "Cmd+Enter\tDownload now" in text
    assert "Esc\tCancel the running download" in text


# ----- theme in a real window ---------------------------------------------------

@pytest.fixture
def root():
    if not hasattr(tk, "TkVersion"):  # pragma: no cover
        pytest.skip("tkinter is not installed")
    try:
        window = tk.Tk()
    except tk.TclError as exc:  # pragma: no cover
        if os.environ.get("NOVASTREAM_REQUIRE_GUI_TESTS"):
            pytest.fail(f"GUI tests are required but cannot run: {exc}")
        pytest.skip(f"no display available: {exc}")
    yield window
    window.destroy()


def test_apply_theme_uses_sun_valley(root):
    appearance, palette = theme.apply_theme(root, "dark")
    assert appearance == "dark"
    assert palette == theme.PALETTES["dark"]
    style = theme.ttk.Style(root)
    assert style.theme_use() == "sun-valley-dark"
    assert style.lookup("Error.TLabel", "foreground") == theme.PALETTES["dark"]["error"]
    assert style.lookup("Title.TLabel", "font") == "SunValleySubtitleFont"


def test_missing_sun_valley_fonts_use_platform_font(root):
    theme.apply_theme(root, "light")
    families = {family.lower() for family in theme.tkfont.families(root)}
    for name in theme.tkfont.names(root):
        if name.startswith("SunValley"):
            assert str(theme.tkfont.nametofont(name, root=root).cget("family")).lower() in families


def test_fallback_theme_when_sun_valley_is_missing(root, monkeypatch):
    monkeypatch.setattr(theme, "sv_ttk", None)
    appearance, _palette = theme.apply_theme(root, "dark")
    style = theme.ttk.Style(root)
    assert appearance == "dark"
    assert style.theme_use() == "clam"
    assert style.lookup("Title.TLabel", "font") == "NovaTitleFont"
    assert str(root.cget("background")) == "#202020"
    # Applying again reuses the fonts it made.
    theme.apply_theme(root, "light")
    assert str(root.cget("background")) == "#f3f3f3"


def test_fallback_theme_when_sun_valley_fails(root, monkeypatch, caplog):
    def broken(*_args, **_kwargs):
        raise tk.TclError("can't find package")

    monkeypatch.setattr(theme, "sv_ttk", SimpleNamespace(set_theme=broken))
    theme.apply_theme(root, "light")
    assert theme.ttk.Style(root).theme_use() == "clam"
    assert any("Sun Valley theme unavailable" in record.getMessage() for record in caplog.records)


def test_forced_text_colours_are_released_after_theme_change(root):
    label = theme.ttk.Label(root, text="hint", style="Hint.TLabel")
    frame = theme.ttk.Frame(root)
    nested = theme.ttk.Label(frame, text="nested")
    button = theme.ttk.Button(frame, text="go")
    theme.apply_theme(root, "light")
    label.configure(foreground="#123456")
    nested.configure(foreground="#123456")
    root.event_generate("<<ThemeChanged>>")
    root.update()
    assert str(label.cget("foreground")) == ""
    assert str(nested.cget("foreground")) == ""
    assert str(button.cget("text")) == "go"
    # A second apply doesn't bind the handler twice.
    theme.watch_theme_changes(root)
    assert root._novastream_watching_theme is True


