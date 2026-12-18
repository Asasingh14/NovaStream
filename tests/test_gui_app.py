"""Tests that build the real NovaStream window and drive it.

They need tkinter and a display. CI runs them under Xvfb; where either is
missing they are skipped. Downloads and scraping are replaced with fakes, so
nothing touches the network or ffmpeg.
"""

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from src import gui, theme

tk = gui.tk


STARTED_THREADS = []


@pytest.fixture(autouse=True)
def track_threads(monkeypatch):
    """Record the background threads the GUI starts so tests can wait for them."""
    STARTED_THREADS.clear()
    real_thread = gui.Thread

    def tracked(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        STARTED_THREADS.append(thread)
        return thread

    monkeypatch.setattr(gui, "Thread", tracked)


class DialogLog(list):
    """Recorded dialogs; ``answers`` sets what ask dialogs return."""


@pytest.fixture
def dialogs(monkeypatch):
    calls = DialogLog()

    def recorder(kind):
        def record(title, message=None, **_kwargs):
            calls.append((kind, title, message))

        return record

    answers = {"askyesno": True}

    def askyesno(title, message=None, **_kwargs):
        calls.append(("askyesno", title, message))
        return answers["askyesno"]

    monkeypatch.setattr(
        gui,
        "messagebox",
        SimpleNamespace(
            showinfo=recorder("showinfo"),
            showerror=recorder("showerror"),
            showwarning=recorder("showwarning"),
            askyesno=askyesno,
        ),
    )
    calls.answers = answers
    return calls


@pytest.fixture
def queue_path(tmp_path, monkeypatch):
    path = tmp_path / "config" / "drama_queue.json"
    monkeypatch.setattr(gui, "_queue_file_path", lambda: str(path))
    monkeypatch.chdir(tmp_path)
    return path


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "config" / "settings.json"
    monkeypatch.setattr(gui, "_settings_file_path", lambda: str(path))
    # Keep the tests independent of the machine's light or dark setting.
    monkeypatch.setattr(gui, "system_appearance", lambda: "light")
    monkeypatch.setattr(theme, "system_appearance", lambda: "light")
    return path


def skip_or_fail(reason):  # pragma: no cover - only runs when the GUI tests cannot
    # CI sets NOVASTREAM_REQUIRE_GUI_TESTS so these tests can't be skipped there unnoticed.
    if os.environ.get("NOVASTREAM_REQUIRE_GUI_TESTS"):
        pytest.fail(f"GUI tests are required but cannot run: {reason}")
    pytest.skip(reason)


@pytest.fixture
def make_app(queue_path, settings_path, dialogs):
    if not hasattr(tk, "TkVersion"):  # pragma: no cover
        skip_or_fail("tkinter is not installed")
    roots = []

    def factory():
        try:
            root = tk.Tk()
        except tk.TclError as exc:  # pragma: no cover
            skip_or_fail(f"no display available: {exc}")
        roots.append(root)
        app = gui.build_app(root)
        root.update()
        return app

    yield factory
    for root in roots:
        try:
            for pending in root.tk.splitlist(root.tk.call("after", "info")):
                root.tk.call("after", "cancel", pending)
            root.destroy()
        except tk.TclError:  # pragma: no cover - window already gone
            pass


@pytest.fixture
def app(make_app):
    return make_app()


def pump_until(app, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.root.update()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("GUI did not reach the expected state in time")  # pragma: no cover


def widget_state(widget):
    if widget.instate(["disabled"]):
        return "disabled"
    return str(widget.cget("state"))


def queue_names(app):
    return [app.queue_tree.set(item, "name") for item in app.queue_tree.get_children()]


def queue_statuses(app):
    return [app.queue_tree.set(item, "status") for item in app.queue_tree.get_children()]


def select_queue(app, *indices):
    items = app.queue_tree.get_children()
    app.queue_tree.selection_set([items[index] for index in indices])
    app.root.update()


def episode_rows(app):
    return [tuple(app.episode_tree.item(item, "values")) for item in app.episode_tree.get_children()]


def status_text(app):
    return app.status_var.get()


def fill_form(app, url="https://example.com/show", name="", download_all=True, episodes=""):
    app.url_var.set(url)
    app.name_var.set(name)
    app.all_var.set(download_all)
    app.episodes_var.set(episodes)


class FakeDownloads:
    """Stand-in for download_episode that records its arguments."""

    def __init__(self, results=None, block=False):
        self.results = results or {}
        self.block = block
        self.calls = []
        self.started = threading.Event()
        self.lock = threading.Lock()

    def __call__(self, args):
        with self.lock:
            self.calls.append(args)
        self.started.set()
        control = args[-1]
        if self.block:
            control.cancelled.wait(10)
            return False
        return self.results.get(args[1], True)


@pytest.fixture
def fake_site(monkeypatch):
    links = {"value": [(2, "https://example.com/show/ep-2"), (1, "https://example.com/show/ep-1")]}

    def find_links(url, control=None):
        return list(links["value"])

    monkeypatch.setattr(gui, "find_episode_links", find_links)
    return links


def install_downloads(monkeypatch, fake):
    monkeypatch.setattr(gui, "download_episode", fake)
    return fake


def test_window_starts_ready(app):
    assert app.root.title() == "NovaStream"
    assert status_text(app) == "Ready"
    assert widget_state(app.start_btn) == "normal"
    assert widget_state(app.start_selected_btn) == "disabled"
    assert widget_state(app.start_all_btn) == "disabled"
    assert widget_state(app.remove_btn) == "disabled"
    assert widget_state(app.pause_btn) == "disabled"
    assert widget_state(app.cancel_btn) == "disabled"
    assert widget_state(app.open_btn) == "disabled"
    assert widget_state(app.episodes_entry) == "disabled"
    assert app.output_var.get() == "downloads"
    assert app.queue_count.cget("text") == "Empty"
    assert 1 <= app.workers_var.get() <= app.max_workers
    assert app.root.focus_get() == app.url_entry
    min_width, min_height = app.root.minsize()
    assert min_width > 0 and min_height > 0


def test_window_uses_sun_valley_theme(app):
    assert gui.ttk.Style(app.root).theme_use() == "sun-valley-light"
    assert app.theme_state["appearance"] == "light"


def test_styled_labels_keep_their_style_colour(app):
    # sv-ttk forces a plain foreground onto widgets; the app hands it back to the style.
    pump_until(app, lambda: str(app.url_error.cget("foreground")) == "")
    assert str(app.url_error.cget("foreground")) == ""


def test_episode_entry_follows_radio_choice(app):
    app.all_var.set(False)
    assert widget_state(app.episodes_entry) == "normal"
    app.all_var.set(True)
    assert widget_state(app.episodes_entry) == "disabled"


def test_invalid_form_shows_inline_errors_and_focuses_field(app, dialogs, queue_path):
    fill_form(app, url="not a url", download_all=False, episodes="3-")
    app.add_to_queue()
    app.root.update()
    assert dialogs == []
    assert app.drama_queue == []
    assert not queue_path.exists()
    assert app.url_error.cget("text") == "Enter a valid http:// or https:// drama URL."
    assert app.episodes_error.cget("text") == "Episode selection must look like 1,3-5."
    assert app.url_entry.instate(["invalid"])
    assert app.episodes_entry.instate(["invalid"])
    assert not app.episodes_hint.winfo_ismapped()
    assert app.root.focus_get() == app.url_entry
    assert status_text(app) == "Fix the highlighted fields to continue."


def test_inline_errors_clear_as_the_user_fixes_them(app):
    fill_form(app, url="bad")
    app.start_current()
    assert app.url_error.cget("text")
    app.url_var.set("https://example.com/show")
    assert app.url_error.cget("text") == ""
    assert not app.url_entry.instate(["invalid"])


def test_errors_are_not_shown_before_first_submit(app):
    app.url_var.set("typing")
    assert app.url_error.cget("text") == ""


def test_add_to_queue_saves_and_enables_queue_buttons(app, queue_path):
    fill_form(app, name="First")
    app.add_to_queue()
    fill_form(app, url="https://example.com/second", download_all=False, episodes="1,3")
    app.add_to_queue()

    assert queue_names(app) == ["First", "https://example.com/second"]
    assert [app.queue_tree.set(item, "episodes") for item in app.queue_tree.get_children()] == ["All", "1,3"]
    assert queue_statuses(app) == ["Pending", "Pending"]
    assert app.queue_count.cget("text") == "2 items"
    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    assert [entry["url"] for entry in saved] == ["https://example.com/show", "https://example.com/second"]
    assert saved[1]["episode_list"] == "1,3"
    assert widget_state(app.start_all_btn) == "normal"
    assert widget_state(app.start_selected_btn) == "disabled"
    assert status_text(app) == "Added https://example.com/second to the queue."

    select_queue(app, 0)
    assert widget_state(app.start_selected_btn) == "normal"
    assert widget_state(app.remove_btn) == "normal"


def test_one_item_count_is_singular(app):
    fill_form(app)
    app.add_to_queue()
    assert app.queue_count.cget("text") == "1 item"


def test_saved_queue_is_loaded_on_start(make_app, queue_path):
    queue_path.parent.mkdir(parents=True)
    queue_path.write_text(
        json.dumps([{"url": "https://example.com/a", "name": "A"}, {"name": "no url"}]),
        encoding="utf-8",
    )
    app = make_app()
    assert queue_names(app) == ["A"]
    assert widget_state(app.start_all_btn) == "normal"


def test_legacy_queue_file_is_loaded(make_app, tmp_path):
    legacy = tmp_path / "data" / "drama_queue.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps([{"url": "https://example.com/old"}]), encoding="utf-8")
    app = make_app()
    assert queue_names(app) == ["https://example.com/old"]


def test_save_failure_is_reported(make_app, dialogs, monkeypatch, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a folder")
    monkeypatch.setattr(gui, "_queue_file_path", lambda: str(blocker / "queue.json"))
    app = make_app()
    fill_form(app)
    app.add_to_queue()
    assert app.drama_queue  # still queued for this session
    assert dialogs and dialogs[0][:2] == ("showerror", "Queue Error")


def queue_three(app):
    for name in ("A", "B", "C"):
        fill_form(app, url=f"https://example.com/{name.lower()}", name=name)
        app.add_to_queue()


def test_remove_selected_entries(app, queue_path):
    queue_three(app)
    select_queue(app, 0, 2)
    app.remove_from_queue()
    assert queue_names(app) == ["B"]
    assert [entry["name"] for entry in json.loads(queue_path.read_text(encoding="utf-8"))] == ["B"]
    assert app.queue_count.cget("text") == "1 item"


def test_delete_key_removes_selected_entry(app):
    queue_three(app)
    select_queue(app, 1)
    app.queue_tree.focus_set()
    app.queue_tree.event_generate("<Delete>")
    app.root.update()
    assert queue_names(app) == ["A", "C"]


def test_remove_with_nothing_selected_changes_nothing(app):
    queue_three(app)
    app.remove_from_queue()
    assert queue_names(app) == ["A", "B", "C"]


def test_move_entries_up_and_down(app, queue_path):
    queue_three(app)
    select_queue(app, 2)
    app.move_queue(-1)
    assert queue_names(app) == ["A", "C", "B"]
    assert app.selected_indices() == [1]
    assert [entry["name"] for entry in app.drama_queue] == ["A", "C", "B"]
    assert [entry["name"] for entry in json.loads(queue_path.read_text(encoding="utf-8"))] == ["A", "C", "B"]

    app.clear_selection()
    select_queue(app, 0)
    app.down_btn.invoke()
    assert queue_names(app) == ["C", "A", "B"]
    app.up_btn.invoke()
    assert queue_names(app) == ["A", "C", "B"]


def test_alt_arrows_move_entries(app):
    queue_three(app)
    select_queue(app, 0)
    app.queue_tree.focus_set()
    app.queue_tree.event_generate("<Alt-Down>")
    app.root.update()
    assert queue_names(app) == ["B", "A", "C"]
    app.queue_tree.event_generate("<Alt-Up>")
    app.root.update()
    assert queue_names(app) == ["A", "B", "C"]


def test_move_ignores_edges_and_multiple_selection(app):
    queue_three(app)
    select_queue(app, 0)
    app.move_queue(-1)
    select_queue(app, 0, 1)
    app.move_queue(1)
    assert queue_names(app) == ["A", "B", "C"]


def test_load_selected_config_fills_form(app):
    app.drama_queue.append(
        {
            "url": "https://example.com/z",
            "name": "Z",
            "output": "elsewhere",
            "download_all": False,
            "episode_list": "2-4",
            "workers": 1,
            "retries": 5,
            "delay": 7,
        }
    )
    app.queue_tree.insert("", "end", values=("Z", "2-4", "Pending"))
    assert app.load_selected_config() is None  # nothing selected: no change
    assert app.url_var.get() == ""

    select_queue(app, 0)
    app.queue_tree.focus_set()
    app.queue_tree.event_generate("<Return>")
    app.root.update()
    assert app.url_var.get() == "https://example.com/z"
    assert app.name_var.get() == "Z"
    assert app.output_var.get() == "elsewhere"
    assert app.all_var.get() is False
    assert app.episodes_var.get() == "2-4"
    assert app.workers_var.get() == 1
    assert app.retries_var.get() == 5
    assert app.schedule_var.get() == 7
    assert status_text(app) == "Loaded Z into the form."


def test_browse_output_uses_chosen_folder(app, monkeypatch):
    answers = iter(["/picked/folder", ""])
    calls = []

    def askdirectory(**kwargs):
        calls.append(kwargs)
        return next(answers)

    monkeypatch.setattr(gui, "filedialog", SimpleNamespace(askdirectory=askdirectory))
    assert app.browse_output() == "break"
    assert app.output_var.get() == "/picked/folder"
    app.browse_output()  # dialog cancelled
    assert app.output_var.get() == "/picked/folder"
    assert calls[0]["initialdir"] == "downloads"
    assert calls[1]["initialdir"] == "/picked/folder"


def test_controls_can_be_locked_and_unlocked(app):
    app.set_controls_enabled(False)
    assert widget_state(app.url_entry) == "disabled"
    assert widget_state(app.add_btn) == "disabled"
    assert widget_state(app.start_btn) == "disabled"
    app.set_controls_enabled(True)
    assert widget_state(app.add_btn) == "normal"
    assert widget_state(app.start_btn) == "normal"
    assert widget_state(app.episodes_entry) == "disabled"  # "All episodes" is still chosen


def test_controls_ignore_widgets_without_state(app):
    class StatelessWidget:
        def config(self, **kwargs):
            raise tk.TclError("unknown option -state")

    class PlainWidget:
        def __init__(self):
            self.options = {}

        def config(self, **kwargs):
            self.options.update(kwargs)

    plain = PlainWidget()
    # Widgets that lack ttk states, or -state altogether, must not stop the rest.
    app.form_widgets.insert(0, StatelessWidget())
    app.form_widgets.insert(0, plain)
    app.set_controls_enabled(False)
    assert widget_state(app.url_entry) == "disabled"
    assert plain.options == {"state": "disabled"}
    app.set_controls_enabled(True)
    assert widget_state(app.url_entry) == "normal"


def test_spinboxes_accept_only_whole_numbers(app):
    app.workers_spin.delete(0, "end")
    app.workers_spin.insert(0, "x")
    assert app.workers_spin.get() == ""
    app.workers_spin.insert(0, "2")
    assert app.workers_spin.get() == "2"


def test_half_typed_numbers_fall_back_to_defaults(app):
    fill_form(app)
    app.workers_spin.delete(0, "end")
    config = app.config_from_form()
    assert config["workers"] == min(4, app.max_workers)


def test_start_with_invalid_form_shows_inline_error(app, dialogs, monkeypatch):
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, download_all=False, episodes="")
    assert app.start_current() == "break"
    assert dialogs == []
    assert app.episodes_error.cget("text") == "Enter an episode selection or enable Download ALL episodes."
    assert app.root.focus_get() == app.episodes_entry
    assert app.job_state["running"] is False


def test_download_runs_and_reports(app, dialogs, monkeypatch, fake_site, tmp_path, settings_path):
    fake = install_downloads(monkeypatch, FakeDownloads())
    bells = []
    monkeypatch.setattr(app.root, "bell", lambda: bells.append(True))
    fill_form(app, name="My Show")
    app.retries_var.set(2)
    app.start_current()
    assert app.job_state["running"] is True
    assert widget_state(app.start_btn) == "disabled"
    assert widget_state(app.cancel_btn) == "normal"
    assert widget_state(app.pause_btn) == "normal"
    assert app.job_label.cget("text") == "My Show"

    pump_until(app, lambda: status_text(app) == "Completed: 2 episode(s) saved.")

    expected_dir = os.path.join("downloads", "My_Show")
    assert (tmp_path / expected_dir).is_dir()
    assert sorted(call[1] for call in fake.calls) == [1, 2]
    first = fake.calls[0]
    assert first[0] == "My_Show"
    assert first[3] == expected_dir
    assert first[5] == 2
    assert dialogs == []  # success is shown in the window, not in a pop-up
    assert bells == [True]
    assert episode_rows(app) == [("Episode 01", "Done"), ("Episode 02", "Done")]
    assert app.summary_label.cget("text") == "2 of 2 episodes finished"
    assert app.job_label.cget("text") == "My Show: completed"
    assert float(app.progress.cget("value")) == 2
    assert app.job_state["running"] is False
    assert widget_state(app.open_btn) == "normal"
    assert widget_state(app.start_btn) == "normal"
    assert json.loads(settings_path.read_text(encoding="utf-8"))["retries"] == 2


def test_open_folder_button_opens_the_drama_folder(app, monkeypatch, fake_site, tmp_path):
    install_downloads(monkeypatch, FakeDownloads())
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", lambda uri: opened.append(uri) or True)
    fill_form(app, name="Show")
    app.start_current()
    pump_until(app, lambda: widget_state(app.open_btn) == "normal")
    app.open_btn.invoke()
    assert opened == [(tmp_path / "downloads" / "Show").resolve().as_uri()]


def test_open_folder_failure_is_reported(app, monkeypatch):
    app.job_state["drama_dir"] = None
    app.open_output_folder()
    assert status_text(app) == "Couldn't open the folder."


def test_download_only_requested_episodes(app, monkeypatch, fake_site):
    fake_site["value"] = [(number, f"https://example.com/show/ep-{number}") for number in range(1, 6)]
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, download_all=False, episodes="2,4-5")
    app.start_current()
    pump_until(app, lambda: status_text(app).startswith("Completed"))
    assert sorted(call[1] for call in fake.calls) == [2, 4, 5]
    assert [row[0] for row in episode_rows(app)] == ["Episode 02", "Episode 04", "Episode 05"]


def test_download_with_some_failures_warns(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads(results={2: False}))
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: status_text(app) == "Completed with errors")
    assert dialogs[0][:2] == ("showwarning", "Download Incomplete")
    assert "1 succeeded and 1 failed" in dialogs[0][2]
    assert episode_rows(app) == [("Episode 01", "Done"), ("Episode 02", "Failed")]
    assert app.summary_label.cget("text") == "2 of 2 episodes finished, 1 failed"


def test_episode_that_raises_counts_as_failed(app, dialogs, monkeypatch, fake_site, caplog):
    def explode(args):
        if args[1] == 2:
            raise RuntimeError("ffmpeg crashed")
        return True

    install_downloads(monkeypatch, explode)
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: status_text(app) == "Completed with errors")
    assert any("Episode 2 failed" in record.getMessage() for record in caplog.records)
    assert episode_rows(app) == [("Episode 01", "Done"), ("Episode 02", "Failed")]


def test_download_with_no_matches_reports_error(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, download_all=False, episodes="9")
    app.start_current()
    pump_until(app, lambda: status_text(app) == "Failed")
    assert dialogs == [("showerror", "Download Error", "No matching episodes were found.")]
    assert app.summary_label.cget("text") == "No matching episodes were found."
    assert str(app.progress.cget("mode")) == "determinate"


def test_scraper_error_is_reported(app, dialogs, monkeypatch):
    def broken(url, control=None):
        raise RuntimeError("site changed")

    monkeypatch.setattr(gui, "find_episode_links", broken)
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: status_text(app) == "Failed")
    assert dialogs == [("showerror", "Download Error", "site changed")]
    assert app.job_state["running"] is False


def test_asks_for_episode_count_when_none_found(app, monkeypatch, fake_site):
    fake_site["value"] = []
    prompts = []

    def askinteger(title, prompt, **kwargs):
        prompts.append((title, kwargs.get("minvalue")))
        return 3

    monkeypatch.setattr(gui, "simpledialog", SimpleNamespace(askinteger=askinteger))
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, url="https://example.com/show/")
    app.start_current()
    pump_until(app, lambda: status_text(app).startswith("Completed"))
    assert prompts == [("Total Episodes", 1)]
    assert sorted(call[2] for call in fake.calls) == [
        "https://example.com/show-episode-1/",
        "https://example.com/show-episode-2/",
        "https://example.com/show-episode-3/",
    ]


def test_dismissing_episode_count_cancels(app, monkeypatch, fake_site):
    fake_site["value"] = []
    monkeypatch.setattr(gui, "simpledialog", SimpleNamespace(askinteger=lambda *a, **k: None))
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: status_text(app) == "Canceled; completed files kept")
    assert fake.calls == []


def test_cancel_button_stops_download(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    fill_form(app)
    app.workers_var.set(1)
    app.start_current()
    pump_until(app, fake.started.is_set)
    pump_until(app, lambda: ("Episode 01", "Downloading") in episode_rows(app))

    app.cancel_btn.invoke()

    assert status_text(app) == "Canceled; completed files kept"
    assert fake.calls[0][-1].cancelled.is_set()
    assert app.job_state["running"] is False
    assert dialogs == []
    assert episode_rows(app) == [("Episode 01", "Canceled"), ("Episode 02", "Canceled")]
    assert widget_state(app.cancel_btn) == "disabled"
    assert widget_state(app.start_btn) == "normal"


def test_escape_cancels_and_does_nothing_when_idle(app, monkeypatch, fake_site):
    assert app.request_cancel() == "break"  # nothing running
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    fill_form(app)
    app.start_current()
    pump_until(app, fake.started.is_set)
    app.root.event_generate("<Escape>")
    app.root.update()
    assert status_text(app) == "Canceled; completed files kept"
    app.request_cancel()  # second cancel is ignored
    assert status_text(app) == "Canceled; completed files kept"


def test_pause_holds_new_episodes_until_resumed(app, monkeypatch, fake_site):
    fake_site["value"] = [(number, f"https://example.com/show/ep-{number}") for number in range(1, 4)]
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.workers_var.set(1)
    app.toggle_pause()  # paused before the first episode starts
    assert app.pause_btn.cget("text") == "Resume"
    assert status_text(app).startswith("Paused.")
    app.start_current()
    pump_until(app, lambda: len(episode_rows(app)) == 3)
    deadline = time.monotonic() + 0.3
    while time.monotonic() < deadline:
        app.root.update()
        time.sleep(0.01)
    assert fake.calls == []
    assert all(status == "Waiting" for _name, status in episode_rows(app))

    app.pause_btn.invoke()
    assert app.pause_btn.cget("text") == "Pause"
    assert status_text(app) == "Resumed."
    pump_until(app, lambda: status_text(app).startswith("Completed"))
    assert sorted(call[1] for call in fake.calls) == [1, 2, 3]


def test_cancel_while_paused_releases_waiting_episodes(app, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.start_current()
    app.toggle_pause()
    pump_until(app, lambda: len(episode_rows(app)) == 2)
    app.request_cancel()
    pump_until(app, worker_threads_finished)
    assert fake.calls == []
    assert app.resume_gate.is_set()
    assert app.pause_btn.cget("text") == "Pause"


def test_delayed_start_can_be_cancelled(app, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.schedule_var.set(1)
    app.start_current()

    pump_until(app, lambda: app.summary_label.cget("text").startswith("Scheduled to start in 1 minute(s), at "))
    app.root.protocol("WM_DELETE_WINDOW")  # the close button asks first; see test_close_*
    app.cancel_btn.invoke()
    pump_until(app, lambda: status_text(app) == "Canceled; completed files kept")
    # The worker wakes from its delay and reports the cancel too; that second report is ignored.
    pump_until(app, worker_threads_finished)
    app.root.update()
    assert status_text(app) == "Canceled; completed files kept"
    assert fake.calls == []


def test_delayed_start_runs_after_the_wait(app, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads())
    waits = []

    class QuickControl(gui.DownloadControl):
        def __init__(self):
            super().__init__()
            real_wait = self.cancelled.wait

            def wait(timeout=None):
                waits.append(timeout)
                return real_wait(0)

            self.cancelled.wait = wait

    monkeypatch.setattr(gui, "DownloadControl", QuickControl)
    fill_form(app)
    app.schedule_var.set(2)
    app.start_current()
    pump_until(app, lambda: status_text(app).startswith("Completed"))
    assert waits[0] == 120
    assert len(fake.calls) == 2


def worker_threads_finished():
    return all(not thread.is_alive() for thread in STARTED_THREADS)


def test_second_download_waits_for_first(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    fill_form(app)
    app.start_current()
    pump_until(app, fake.started.is_set)
    app.download_series(app.config_from_form())
    assert ("showinfo", "Download Running", "Wait for the current download to finish first.") in dialogs
    app.cancel_btn.invoke()


def test_run_queue_processes_each_drama(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads())

    def find_links(url, control=None):
        if url.endswith("/bad"):
            raise RuntimeError("bad page")
        return [(1, url + "/ep-1")]

    monkeypatch.setattr(gui, "find_episode_links", find_links)
    for url in ("https://example.com/good", "https://example.com/bad"):
        fill_form(app, url=url)
        app.add_to_queue()

    app.start_all()
    assert widget_state(app.remove_btn) == "disabled"
    pump_until(app, lambda: status_text(app).startswith("Queue finished."))

    assert status_text(app) == "Queue finished. 1 drama(s) completed; 1 failed."
    assert ("showwarning", "Queue Complete", "1 drama(s) completed; 1 failed.") in dialogs
    assert not any(call[0] == "showerror" for call in dialogs)  # queue errors don't stop the run
    assert queue_statuses(app) == ["Done", "Failed"]
    assert app.queue_tree.item(app.queue_tree.get_children()[0], "tags") == ("success",)
    assert app.job_state["queue_active"] is False
    assert widget_state(app.start_all_btn) == "normal"


def test_partly_done_queue_item(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads(results={2: False}))
    fill_form(app)
    app.add_to_queue()
    app.start_all()
    pump_until(app, lambda: status_text(app).startswith("Queue finished."))
    assert queue_statuses(app) == ["Partly done"]


def test_successful_queue_shows_no_popup(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads())
    queue_three(app)
    app.start_all()
    pump_until(app, lambda: status_text(app).startswith("Queue finished."))
    assert queue_statuses(app) == ["Done", "Done", "Done"]
    assert dialogs == []


def test_start_selected_requires_a_selection(app, dialogs):
    queue_three(app)
    app.start_selected()
    assert dialogs == [("showinfo", "Drama Queue", "Select at least one drama to start.")]


def test_start_selected_runs_only_selected(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads())
    fake_site["value"] = [(1, "https://example.com/x/ep-1")]
    queue_three(app)
    select_queue(app, 1)
    app.start_selected()
    assert queue_statuses(app) == ["Pending", "Downloading", "Pending"]
    pump_until(app, lambda: status_text(app).startswith("Queue finished."))
    assert [call[0] for call in fake.calls] == ["B"]
    assert queue_statuses(app) == ["Pending", "Done", "Pending"]


def test_invalid_queued_drama_is_marked_invalid(app, dialogs, monkeypatch):
    install_downloads(monkeypatch, FakeDownloads())
    app.drama_queue.append({"url": "not-a-url"})
    app.queue_tree.insert("", "end", values=("not-a-url", "All", "Pending"))
    app.run_queue([0])
    assert queue_statuses(app) == ["Invalid"]
    assert ("showwarning", "Queue Complete", "0 drama(s) completed; 1 failed.") in dialogs


def test_cancelling_queue_stops_remaining_dramas(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    queue_three(app)
    app.start_all()
    assert queue_statuses(app) == ["Downloading", "Waiting", "Waiting"]
    pump_until(app, fake.started.is_set)
    app.cancel_btn.invoke()
    app.root.update()
    assert app.job_state["queue_active"] is False
    assert queue_statuses(app) == ["Canceled", "Pending", "Pending"]
    assert {call[0] for call in fake.calls} == {"A"}
    assert not any(call[1] == "Queue Complete" for call in dialogs)
    assert widget_state(app.start_all_btn) == "normal"


def test_queue_can_grow_but_not_be_reordered_while_running(app, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    queue_three(app)
    app.start_all()
    pump_until(app, fake.started.is_set)
    select_queue(app, 2)
    assert app.move_queue(-1) == "break"
    assert app.remove_from_queue() == "break"
    assert queue_names(app) == ["A", "B", "C"]
    fill_form(app, url="https://example.com/d", name="D")
    app.add_to_queue()
    assert queue_names(app) == ["A", "B", "C", "D"]
    app.cancel_btn.invoke()


def test_run_queue_refuses_while_running(app, dialogs):
    app.job_state["queue_active"] = True
    app.run_queue([0])
    assert dialogs == [("showinfo", "Download Running", "Wait for the current download to finish first.")]


def test_run_queue_with_no_valid_indices_does_nothing(app, dialogs):
    app.run_queue([5])
    assert dialogs == []
    assert app.job_state["queue_active"] is False


def test_invalid_direct_download_reports_error(app, dialogs, monkeypatch):
    install_downloads(monkeypatch, FakeDownloads())
    app.download_series({"url": "nope"})
    assert dialogs == [("showerror", "Invalid Download", "Enter a valid http:// or https:// drama URL.")]
    assert app.job_state["running"] is False


def test_scraper_error_after_cancel_counts_as_cancelled(app, dialogs, monkeypatch):
    def fails_after_cancel(url, control=None):
        control.cancelled.wait(10)
        raise RuntimeError("browser closed")

    monkeypatch.setattr(gui, "find_episode_links", fails_after_cancel)
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.start_current()
    assert app.summary_label.cget("text") == "Looking for episodes…"
    assert str(app.progress.cget("mode")) == "indeterminate"
    app.cancel_btn.invoke()
    pump_until(app, worker_threads_finished)
    app.root.update()
    assert status_text(app) == "Canceled; completed files kept"
    assert dialogs == []
    assert str(app.progress.cget("mode")) == "determinate"


def test_keyboard_shortcuts(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads())
    modifier = "Control"
    fill_form(app, name="Keys")
    app.root.focus_force()
    app.url_entry.focus_set()
    app.url_entry.event_generate(f"<{modifier}-Shift-Return>")
    app.root.update()
    assert queue_names(app) == ["Keys"]

    app.name_entry.focus_set()
    app.name_entry.event_generate(f"<{modifier}-l>")
    app.root.update()
    assert app.root.focus_get() == app.url_entry

    app.url_entry.event_generate("<F1>")
    app.root.update()
    assert dialogs[-1][:2] == ("showinfo", "Keyboard Shortcuts")
    assert "Ctrl+Enter\tDownload now" in dialogs[-1][2]

    app.url_entry.event_generate(f"<{modifier}-Return>")
    pump_until(app, lambda: status_text(app).startswith("Completed"))


def test_menus_list_commands_with_shortcuts(app, dialogs, monkeypatch):
    labels = [app.file_menu.entrycget(index, "label") for index in range(app.file_menu.index("end") + 1)
              if app.file_menu.type(index) == "command"]
    assert labels == ["Download now", "Add to queue", "Choose save folder…", "Quit"]
    assert app.file_menu.entrycget(0, "accelerator") == "Ctrl+Enter"
    views = [app.view_menu.entrycget(index, "label") for index in range(3)]
    assert views == ["Match system", "Light", "Dark"]
    app.help_menu.invoke(1)
    assert dialogs[-1][:2] == ("showinfo", "About NovaStream")
    assert gui.__version__ in dialogs[-1][2]


def test_switching_theme_restyles_and_saves(app, settings_path):
    app.theme_var.set("dark")
    app.view_menu.invoke(2)
    assert gui.ttk.Style(app.root).theme_use() == "sun-valley-dark"
    assert app.theme_state == {
        "mode": "dark",
        "appearance": "dark",
        "palette": gui.PALETTES["dark"],
    }
    assert str(app.queue_tree.tag_configure("error", "foreground")) == gui.PALETTES["dark"]["error"]
    assert json.loads(settings_path.read_text(encoding="utf-8"))["theme"] == "dark"


def test_system_mode_follows_os_appearance(app, monkeypatch):
    appearance = {"value": "light"}
    monkeypatch.setattr(gui, "system_appearance", lambda: appearance["value"])
    monkeypatch.setattr(theme, "system_appearance", lambda: appearance["value"])
    app.follow_system_theme()
    assert app.theme_state["appearance"] == "light"
    appearance["value"] = "dark"
    app.follow_system_theme()
    assert app.theme_state["appearance"] == "dark"
    assert gui.ttk.Style(app.root).theme_use() == "sun-valley-dark"


def test_fixed_theme_ignores_os_appearance(app, monkeypatch):
    app.set_theme("light")
    monkeypatch.setattr(gui, "system_appearance", lambda: "dark")
    app.follow_system_theme()
    assert app.theme_state["appearance"] == "light"


def test_saved_settings_are_restored(make_app, settings_path, tmp_path):
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"theme": "dark", "output": str(tmp_path / "vids"), "workers": 1, "retries": 7,
                    "geometry": "1000x800+10+10"}),
        encoding="utf-8",
    )
    app = make_app()
    assert app.output_var.get() == str(tmp_path / "vids")
    assert app.workers_var.get() == 1
    assert app.retries_var.get() == 7
    assert app.theme_var.get() == "dark"
    assert gui.ttk.Style(app.root).theme_use() == "sun-valley-dark"


def test_close_saves_settings(make_app, settings_path):
    app = make_app()
    app.output_var.set("/somewhere")
    app.workers_var.set(1)
    app.on_close()
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["output"] == "/somewhere"
    assert saved["workers"] == 1
    assert saved["theme"] == "system"
    assert "x" in saved["geometry"]


def test_close_while_running_asks_first(make_app, dialogs, monkeypatch, fake_site, settings_path):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    app = make_app()
    fill_form(app)
    app.start_current()
    pump_until(app, fake.started.is_set)

    dialogs.answers["askyesno"] = False
    assert app.on_close() == "break"
    assert dialogs[-1][:2] == ("askyesno", "Quit NovaStream?")
    assert app.job_state["running"] is True

    dialogs.answers["askyesno"] = True
    app.on_close()
    assert fake.calls[0][-1].cancelled.is_set()
    assert settings_path.exists()


def test_failing_ui_update_is_logged_and_loop_keeps_running(app, caplog):
    ran = []

    def broken():
        raise RuntimeError("bad update")

    app.post_ui(broken)
    app.post_ui(lambda: ran.append(True))
    pump_until(app, lambda: ran)
    assert any("GUI update failed" in record.getMessage() for record in caplog.records)

    app.post_ui(lambda: ran.append("again"))
    pump_until(app, lambda: "again" in ran)


def test_missing_icon_falls_back_to_text_only_header(make_app, monkeypatch, caplog):
    def no_image(*args, **kwargs):
        raise tk.TclError("couldn't open icon")

    monkeypatch.setattr(gui.tk, "PhotoImage", no_image)
    app = make_app()
    messages = [record.getMessage() for record in caplog.records]
    assert any("Failed to load logo image" in message for message in messages)
    assert any("Failed to set window icon" in message for message in messages)
    header = app.root.grid_slaves(row=0, column=0)[0]
    assert [child.cget("text") for child in header.winfo_children()] == [
        "NovaStream",
        "Download HLS series episodes to your computer",
    ]


def test_main_builds_window_and_runs_loop(monkeypatch):
    events = []

    class FakeRoot:
        def mainloop(self):
            events.append("mainloop")

    root = FakeRoot()
    monkeypatch.setattr(gui, "enable_hidpi", lambda: events.append("hidpi"))
    monkeypatch.setattr(gui.tk, "Tk", lambda className: events.append(className) or root)
    monkeypatch.setattr(gui, "build_app", lambda given: events.append(("build", given)))
    gui.main()
    assert events == ["hidpi", "NovaStream", ("build", root), "mainloop"]
