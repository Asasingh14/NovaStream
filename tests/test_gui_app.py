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

from src import gui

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


@pytest.fixture
def dialogs(monkeypatch):
    calls = []

    def recorder(kind):
        def record(title, message=None, **_kwargs):
            calls.append((kind, title, message))

        return record

    monkeypatch.setattr(
        gui,
        "messagebox",
        SimpleNamespace(
            showinfo=recorder("showinfo"),
            showerror=recorder("showerror"),
            showwarning=recorder("showwarning"),
        ),
    )
    return calls


@pytest.fixture
def queue_path(tmp_path, monkeypatch):
    path = tmp_path / "config" / "drama_queue.json"
    monkeypatch.setattr(gui, "_queue_file_path", lambda: str(path))
    monkeypatch.chdir(tmp_path)
    return path


def skip_or_fail(reason):  # pragma: no cover - only runs when the GUI tests cannot
    # CI sets NOVASTREAM_REQUIRE_GUI_TESTS so these tests can't be skipped there unnoticed.
    if os.environ.get("NOVASTREAM_REQUIRE_GUI_TESTS"):
        pytest.fail(f"GUI tests are required but cannot run: {reason}")
    pytest.skip(reason)


@pytest.fixture
def make_app(queue_path, dialogs):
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
    return str(widget.cget("state"))


def listbox_items(app):
    return list(app.queue_listbox.get(0, tk.END))


def fill_form(app, url="https://example.com/show", name="", download_all=True, episodes=""):
    app.url_var.set(url)
    app.name_var.set(name)
    app.all_var.set(download_all)
    app.episodes_var.set(episodes)


def progress_window(app):
    for child in app.root.winfo_children():
        if isinstance(child, tk.Toplevel):
            return child
    return None


def find_button(container, text):
    for child in container.winfo_children():
        if child.winfo_class() == "TButton" and child.cget("text") == text:
            return child
    raise AssertionError(f"no {text!r} button")  # pragma: no cover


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


def test_window_starts_ready_with_controls_disabled(app):
    assert app.root.title() == "NovaStream"
    assert app.status_bar.cget("text") == "Ready"
    assert widget_state(app.start_btn) == "disabled"
    assert widget_state(app.start_selected_btn) == "disabled"
    assert widget_state(app.start_all_btn) == "disabled"
    assert widget_state(app.episodes_entry) == "disabled"
    assert app.output_var.get() == "downloads"
    assert 1 <= app.workers_var.get() <= app.max_workers


def test_form_controls_follow_input(app):
    app.url_var.set("https://example.com/show")
    assert widget_state(app.start_btn) == "normal"

    app.all_var.set(False)
    assert widget_state(app.episodes_entry) == "normal"
    assert widget_state(app.start_btn) == "disabled"

    app.episodes_var.set("1-3")
    assert widget_state(app.start_btn) == "normal"
    assert widget_state(app.all_check) == "disabled"

    app.episodes_var.set("")
    assert widget_state(app.all_check) == "normal"


def test_add_to_queue_rejects_invalid_form(app, dialogs, queue_path):
    fill_form(app, url="not a url")
    app.add_to_queue()
    assert dialogs == [("showerror", "Invalid Download", "Enter a valid http:// or https:// drama URL.")]
    assert app.drama_queue == []
    assert not queue_path.exists()


def test_add_to_queue_saves_and_enables_queue_buttons(app, queue_path):
    fill_form(app, name="First")
    app.add_to_queue()
    fill_form(app, url="https://example.com/second", download_all=False, episodes="1,3")
    app.add_to_queue()

    assert listbox_items(app) == ["First", "https://example.com/second"]
    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    assert [entry["url"] for entry in saved] == ["https://example.com/show", "https://example.com/second"]
    assert saved[1]["episode_list"] == "1,3"
    assert widget_state(app.start_all_btn) == "normal"
    assert widget_state(app.start_selected_btn) == "normal"


def test_saved_queue_is_loaded_on_start(make_app, queue_path):
    queue_path.parent.mkdir(parents=True)
    queue_path.write_text(
        json.dumps([{"url": "https://example.com/a", "name": "A"}, {"name": "no url"}]),
        encoding="utf-8",
    )
    app = make_app()
    assert listbox_items(app) == ["A"]
    assert widget_state(app.start_all_btn) == "normal"


def test_legacy_queue_file_is_loaded(make_app, tmp_path):
    legacy = tmp_path / "data" / "drama_queue.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps([{"url": "https://example.com/old"}]), encoding="utf-8")
    app = make_app()
    assert listbox_items(app) == ["https://example.com/old"]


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
    app.queue_listbox.selection_set(0)
    app.queue_listbox.selection_set(2)
    app.remove_from_queue()
    assert listbox_items(app) == ["B"]
    assert [entry["name"] for entry in json.loads(queue_path.read_text(encoding="utf-8"))] == ["B"]


def test_remove_with_nothing_selected_changes_nothing(app):
    queue_three(app)
    app.remove_from_queue()
    assert listbox_items(app) == ["A", "B", "C"]


def test_move_entries_up_and_down(app, queue_path):
    queue_three(app)
    app.queue_listbox.selection_set(2)
    app.move_queue(-1)
    assert listbox_items(app) == ["A", "C", "B"]
    assert app.queue_listbox.curselection() == (1,)
    assert [entry["name"] for entry in app.drama_queue] == ["A", "C", "B"]
    assert [entry["name"] for entry in json.loads(queue_path.read_text(encoding="utf-8"))] == ["A", "C", "B"]

    app.queue_listbox.selection_clear(0, tk.END)
    app.queue_listbox.selection_set(0)
    app.move_queue(1)
    assert listbox_items(app) == ["C", "A", "B"]


def test_move_ignores_edges_and_multiple_selection(app):
    queue_three(app)
    app.queue_listbox.selection_set(0)
    app.move_queue(-1)
    app.queue_listbox.selection_set(1)
    app.move_queue(1)
    assert listbox_items(app) == ["A", "B", "C"]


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
    app.queue_listbox.insert(tk.END, "Z")
    app.load_selected_config()  # nothing selected: no change
    assert app.url_var.get() == ""

    app.queue_listbox.selection_set(0)
    app.load_selected_config()
    assert app.url_var.get() == "https://example.com/z"
    assert app.name_var.get() == "Z"
    assert app.output_var.get() == "elsewhere"
    assert app.all_var.get() is False
    assert app.episodes_var.get() == "2-4"
    assert app.workers_var.get() == 1
    assert app.retries_var.get() == 5
    assert app.schedule_var.get() == 7


def test_browse_output_uses_chosen_folder(app, monkeypatch):
    answers = iter(["/picked/folder", ""])
    monkeypatch.setattr(gui, "filedialog", SimpleNamespace(askdirectory=lambda: next(answers)))
    app.browse_output()
    assert app.output_var.get() == "/picked/folder"
    app.browse_output()  # dialog cancelled
    assert app.output_var.get() == "/picked/folder"


def test_controls_can_be_disabled_and_enabled(app):
    app.url_var.set("https://example.com/show")
    app.set_controls_enabled(False)
    assert widget_state(app.url_entry) == "disabled"
    assert widget_state(app.add_btn) == "disabled"
    assert str(app.menubar.entrycget("File", "state")) == "disabled"
    app.set_controls_enabled(True)
    assert widget_state(app.add_btn) == "normal"
    assert widget_state(app.start_btn) == "normal"
    assert str(app.menubar.entrycget("Help", "state")) == "normal"


def test_start_with_invalid_form_shows_error(app, dialogs, monkeypatch):
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, download_all=False, episodes="")
    app.start_current()
    assert dialogs == [
        ("showerror", "Invalid Download", "Enter an episode selection or enable Download ALL episodes.")
    ]
    assert app.job_state["running"] is False


def test_download_runs_and_reports(app, dialogs, monkeypatch, fake_site, tmp_path):
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, name="My Show")
    app.retries_var.set(2)
    app.start_current()
    assert app.job_state["running"] is True
    assert progress_window(app) is not None

    pump_until(app, lambda: app.status_bar.cget("text") == "Completed")

    expected_dir = os.path.join("downloads", "My_Show")
    assert (tmp_path / expected_dir).is_dir()
    assert sorted(call[1] for call in fake.calls) == [1, 2]
    first = fake.calls[0]
    assert first[0] == "My_Show"
    assert first[3] == expected_dir
    assert first[5] == 2
    assert dialogs == [
        ("showinfo", "Done", f"✅ Done! 2 succeeded, 0 failed. Files saved in:\n{expected_dir}")
    ]
    assert app.job_state["running"] is False
    assert progress_window(app) is None
    assert widget_state(app.add_btn) == "normal"


def test_download_only_requested_episodes(app, monkeypatch, fake_site):
    fake_site["value"] = [(number, f"https://example.com/show/ep-{number}") for number in range(1, 6)]
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, download_all=False, episodes="2,4-5")
    app.start_current()
    pump_until(app, lambda: app.status_bar.cget("text") == "Completed")
    assert sorted(call[1] for call in fake.calls) == [2, 4, 5]


def test_download_with_some_failures_warns(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads(results={2: False}))
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: app.status_bar.cget("text") == "Completed with errors")
    assert dialogs[0][:2] == ("showwarning", "Download Incomplete")
    assert "1 succeeded and 1 failed" in dialogs[0][2]


def test_download_with_no_matches_reports_error(app, dialogs, monkeypatch, fake_site):
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app, download_all=False, episodes="9")
    app.start_current()
    pump_until(app, lambda: app.status_bar.cget("text") == "Failed")
    assert dialogs == [("showerror", "Download Error", "No matching episodes were found.")]


def test_scraper_error_is_reported(app, dialogs, monkeypatch):
    def broken(url, control=None):
        raise RuntimeError("site changed")

    monkeypatch.setattr(gui, "find_episode_links", broken)
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: app.status_bar.cget("text") == "Failed")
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
    pump_until(app, lambda: app.status_bar.cget("text") == "Completed")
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
    pump_until(app, lambda: app.status_bar.cget("text") == "Canceled; completed files kept")
    assert fake.calls == []


def test_cancel_button_stops_download(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    fill_form(app)
    app.start_current()
    pump_until(app, fake.started.is_set)

    find_button(progress_window(app), "Cancel").invoke()

    assert app.status_bar.cget("text") == "Canceled; completed files kept"
    assert fake.calls[0][-1].cancelled.is_set()
    assert app.job_state["running"] is False
    assert dialogs == []
    assert widget_state(app.add_btn) == "normal"


def test_delayed_start_can_be_cancelled(app, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.schedule_var.set(1)
    app.start_current()

    def scheduled_label():
        window = progress_window(app)
        if window is None:
            return False
        texts = [child.cget("text") for child in window.winfo_children() if child.winfo_class() == "TLabel"]
        return "Scheduled to start in 1 minute(s)" in texts

    pump_until(app, scheduled_label)
    window = progress_window(app)
    window.protocol("WM_DELETE_WINDOW")  # the close button runs the same cancel action
    find_button(window, "Cancel").invoke()
    pump_until(app, lambda: app.status_bar.cget("text") == "Canceled; completed files kept")
    # The worker wakes from its delay and reports the cancel too; that second report is ignored.
    pump_until(app, worker_threads_finished)
    app.root.update()
    assert app.status_bar.cget("text") == "Canceled; completed files kept"
    assert fake.calls == []


def worker_threads_finished():
    return all(not thread.is_alive() for thread in STARTED_THREADS)


def test_second_download_waits_for_first(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    fill_form(app)
    app.start_current()
    pump_until(app, fake.started.is_set)
    app.download_series(app.config_from_form())
    assert ("showinfo", "Download Running", "Wait for the current download to finish first.") in dialogs
    find_button(progress_window(app), "Cancel").invoke()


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
    pump_until(app, lambda: any(call[1] == "Queue Complete" for call in dialogs))

    assert ("showinfo", "Queue Complete", "1 drama(s) completed; 1 failed.") in dialogs
    assert str(app.queue_listbox.itemcget(0, "fg")) == "green"
    assert str(app.queue_listbox.itemcget(1, "fg")) == "red"
    assert app.job_state["queue_active"] is False
    assert widget_state(app.start_all_btn) == "normal"


def test_start_selected_requires_a_selection(app, dialogs):
    queue_three(app)
    app.start_selected()
    assert dialogs == [("showinfo", "Drama Queue", "Select at least one drama to start.")]


def test_start_selected_runs_only_selected(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads())
    fake_site["value"] = [(1, "https://example.com/x/ep-1")]
    queue_three(app)
    app.queue_listbox.selection_set(1)
    app.start_selected()
    pump_until(app, lambda: any(call[1] == "Queue Complete" for call in dialogs))
    assert [call[0] for call in fake.calls] == ["B"]
    assert str(app.queue_listbox.itemcget(1, "fg")) == "green"
    assert str(app.queue_listbox.itemcget(0, "fg")) in ("", "black")


def test_invalid_queued_drama_is_marked_failed(app, dialogs, monkeypatch):
    install_downloads(monkeypatch, FakeDownloads())
    app.drama_queue.append({"url": "not-a-url"})
    app.queue_listbox.insert(tk.END, "not-a-url")
    app.run_queue([0])
    assert ("showerror", "Invalid Download", "Enter a valid http:// or https:// drama URL.") in dialogs
    assert str(app.queue_listbox.itemcget(0, "fg")) == "red"
    assert ("showinfo", "Queue Complete", "0 drama(s) completed; 1 failed.") in dialogs


def test_cancelling_queue_stops_remaining_dramas(app, dialogs, monkeypatch, fake_site):
    fake = install_downloads(monkeypatch, FakeDownloads(block=True))
    queue_three(app)
    app.start_all()
    pump_until(app, fake.started.is_set)
    find_button(progress_window(app), "Cancel").invoke()
    app.root.update()
    assert app.job_state["queue_active"] is False
    assert str(app.queue_listbox.itemcget(0, "fg")) == "orange"
    assert {call[0] for call in fake.calls} == {"A"}
    assert not any(call[1] == "Queue Complete" for call in dialogs)


def test_run_queue_refuses_while_running(app, dialogs):
    app.job_state["queue_active"] = True
    app.run_queue([0])
    assert dialogs == [("showinfo", "Download Running", "Wait for the current download to finish first.")]


def test_run_queue_with_no_valid_indices_does_nothing(app, dialogs):
    app.run_queue([5])
    assert dialogs == []
    assert app.job_state["queue_active"] is False


def test_main_builds_window_and_runs_loop(monkeypatch):
    events = []

    class FakeRoot:
        def mainloop(self):
            events.append("mainloop")

    root = FakeRoot()
    monkeypatch.setattr(gui.tk, "Tk", lambda: root)
    monkeypatch.setattr(gui, "build_app", lambda given: events.append(("build", given)))
    gui.main()
    assert events == [("build", root), "mainloop"]


def test_missing_icon_falls_back_to_text_logo(make_app, monkeypatch, caplog):
    def no_image(*args, **kwargs):
        raise tk.TclError("couldn't open icon")

    monkeypatch.setattr(gui.tk, "PhotoImage", no_image)
    app = make_app()
    messages = [record.getMessage() for record in caplog.records]
    assert any("Failed to set window icon" in message for message in messages)
    assert any("Failed to load logo image" in message for message in messages)
    header = app.root.grid_slaves(row=0, column=0)[0]
    assert [child.cget("text") for child in header.winfo_children()] == ["NovaStream"]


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


def test_controls_ignore_widgets_without_state(app):
    class StatelessWidget:
        def config(self, **kwargs):
            raise tk.TclError("unknown option -state")

    # A widget that rejects -state must not stop the rest from being disabled.
    app.form_widgets.insert(0, StatelessWidget())
    app.set_controls_enabled(False)
    assert widget_state(app.url_entry) == "disabled"
    app.set_controls_enabled(True)
    assert widget_state(app.url_entry) == "normal"


def test_invalid_direct_download_reports_error(app, dialogs, monkeypatch):
    install_downloads(monkeypatch, FakeDownloads())
    app.download_series({"url": "nope"})
    assert dialogs == [("showerror", "Invalid Download", "Enter a valid http:// or https:// drama URL.")]
    assert app.job_state["running"] is False
    assert progress_window(app) is None


def test_scraper_error_after_cancel_counts_as_cancelled(app, dialogs, monkeypatch):
    def fails_after_cancel(url, control=None):
        control.cancelled.wait(10)
        raise RuntimeError("browser closed")

    monkeypatch.setattr(gui, "find_episode_links", fails_after_cancel)
    install_downloads(monkeypatch, FakeDownloads())
    fill_form(app)
    app.start_current()
    pump_until(app, lambda: progress_window(app) is not None)
    find_button(progress_window(app), "Cancel").invoke()
    pump_until(app, worker_threads_finished)
    app.root.update()
    assert app.status_bar.cget("text") == "Canceled; completed files kept"
    assert dialogs == []
