"""Tests for cancellation, process handling and the less common download paths."""

import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import src.downloader as dlmod
from src.downloader import DownloadControl, download_episode


class FakeProc:
    def __init__(self, pid=1234, running=True, wait_error=None):
        self.pid = pid
        self.running = running
        self.wait_error = wait_error
        self.events = []

    def poll(self):
        return None if self.running else 0

    def send_signal(self, sig):
        self.events.append(("signal", sig))

    def terminate(self):
        self.events.append("terminate")

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if self.wait_error:
            error, self.wait_error = self.wait_error, None
            raise error

    def kill(self):
        self.events.append("kill")


@pytest.fixture
def posix(monkeypatch):
    killed = []
    monkeypatch.setattr(dlmod.os, "name", "posix")
    monkeypatch.setattr(dlmod.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(dlmod.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)), raising=False)
    return killed


def test_terminate_skips_finished_process(posix):
    proc = FakeProc(running=False)
    dlmod._terminate_process(proc)
    assert proc.events == []
    assert posix == []


def test_terminate_signals_process_group(posix):
    proc = FakeProc()
    dlmod._terminate_process(proc)
    assert posix == [(1234, signal.SIGTERM)]
    assert proc.events == [("wait", 3)]


def test_terminate_escalates_to_sigkill(posix):
    proc = FakeProc(wait_error=subprocess.TimeoutExpired("ffmpeg", 3))
    dlmod._terminate_process(proc)
    assert posix == [(1234, signal.SIGTERM), (1234, signal.SIGKILL)]


def test_terminate_falls_back_when_group_is_gone(monkeypatch):
    monkeypatch.setattr(dlmod.os, "name", "posix")

    def gone(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(dlmod.os, "getpgid", gone, raising=False)
    proc = FakeProc(wait_error=subprocess.TimeoutExpired("ffmpeg", 3))
    dlmod._terminate_process(proc)
    assert proc.events == ["terminate", ("wait", 3), "kill"]


def test_terminate_gives_up_quietly_when_kill_fails(monkeypatch):
    monkeypatch.setattr(dlmod.os, "name", "posix")

    def gone(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(dlmod.os, "getpgid", gone, raising=False)

    class Stubborn(FakeProc):
        def kill(self):
            self.events.append("kill")
            raise ProcessLookupError(self.pid)

    proc = Stubborn(wait_error=subprocess.TimeoutExpired("ffmpeg", 3))
    dlmod._terminate_process(proc)
    assert proc.events == ["terminate", ("wait", 3), "kill"]


def test_terminate_on_windows_sends_ctrl_break(monkeypatch):
    monkeypatch.setattr(dlmod.os, "name", "nt")
    monkeypatch.setattr(dlmod.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    proc = FakeProc(wait_error=subprocess.TimeoutExpired("ffmpeg", 3))
    dlmod._terminate_process(proc)
    assert proc.events == [("signal", 1), ("wait", 3), "kill"]


def test_terminate_tolerates_process_without_wait(posix):
    class NoWait:
        pid = 55

        def poll(self):
            return None

    dlmod._terminate_process(NoWait())
    assert posix == [(55, signal.SIGTERM)]


def test_terminate_tolerates_objects_without_process_api():
    dlmod._terminate_process(object())


def test_terminate_really_stops_a_child_process():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        dlmod._terminate_process(proc)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:  # pragma: no cover - only if the test failed
            proc.kill()


def test_run_ffmpeg_returns_code_and_stderr_and_unregisters():
    control = DownloadControl()
    code, stderr = dlmod._run_ffmpeg(
        [sys.executable, "-c", "import sys; sys.stderr.write('bad input'); sys.exit(3)"],
        control,
    )
    assert code == 3
    assert stderr == b"bad input"
    assert dlmod.FFMPEG_PROCS == []
    assert control._processes == set()


def test_control_cancel_stops_registered_process_and_driver(monkeypatch):
    closed = threading.Event()
    monkeypatch.setattr(dlmod, "close_driver", lambda driver: closed.set())
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    control = DownloadControl()
    try:
        control.register(proc)
        control.register_driver("driver")
        control.cancel()
        assert control.cancelled.is_set()
        proc.wait(timeout=10)
        assert closed.wait(5)
    finally:
        if proc.poll() is None:  # pragma: no cover - only if the test failed
            proc.kill()
        control.unregister(proc)


def test_registering_after_cancel_stops_immediately(monkeypatch):
    stopped = []
    monkeypatch.setattr(dlmod, "_terminate_process", lambda proc: stopped.append(("proc", proc)))
    monkeypatch.setattr(dlmod, "_close_driver", lambda driver: stopped.append(("driver", driver)))
    control = DownloadControl()
    control.cancelled.set()
    control.register("p")
    control.register_driver("d")
    assert stopped == [("proc", "p"), ("driver", "d")]
    control.unregister_driver("d")
    control.unregister("p")
    assert control._drivers == set() and control._processes == set()


def test_unregister_unknown_process_is_harmless():
    dlmod._unregister_process(object())


def test_remove_partial_logs_other_errors(monkeypatch, caplog):
    def denied(path):
        raise PermissionError(path)

    monkeypatch.setattr(dlmod.os, "remove", denied)
    dlmod._remove_partial("x.part.mp4")
    assert any("Could not remove partial download" in record.getMessage() for record in caplog.records)


def test_safe_download_episode_turns_errors_into_failure(monkeypatch):
    def boom(_args):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(dlmod, "download_episode", boom)
    assert dlmod._safe_download_episode(("Show", 1, "u", "out")) is False


def test_download_episode_rejects_wrong_argument_count():
    with pytest.raises(ValueError):
        download_episode(("only", "three", "args"))


@pytest.fixture
def no_page(monkeypatch):
    monkeypatch.setattr(
        dlmod.requests,
        "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(dlmod.requests.RequestException("offline")),
    )


def test_download_episode_uses_page_title_in_filename(tmp_path, monkeypatch):
    class Page:
        text = "<html><title>The: Pilot?</title></html>"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(dlmod.requests, "get", lambda *args, **kwargs: Page())
    monkeypatch.setattr(dlmod, "get_manifest_urls", lambda url: {"http://x/master.m3u8", "http://x/a.m3u8"})
    commands = []

    def fake_run(cmd, control=None):
        commands.append(cmd)
        Path(cmd[-1]).write_bytes(b"media")
        return 0, b""

    monkeypatch.setattr(dlmod, "_run_ffmpeg", fake_run)
    assert download_episode(("My_Show", 3, "http://x/ep-3", str(tmp_path))) is True
    assert (tmp_path / "My Show - Episode 03 - The Pilot.mp4").read_bytes() == b"media"
    assert commands[0][3] == "http://x/master.m3u8"


def test_download_episode_stops_when_cancelled_after_page_fetch(tmp_path, no_page, monkeypatch):
    monkeypatch.setattr(dlmod, "get_manifest_urls", lambda *a, **k: pytest.fail("should not look up manifest"))
    control = DownloadControl()
    control.cancelled.set()
    assert download_episode(("Show", 1, "http://x", str(tmp_path), 0, 0, control)) is False


def test_manifest_error_while_cancelled_is_quiet(tmp_path, no_page, monkeypatch, capsys):
    control = DownloadControl()

    def failing(url, control=None):
        control.cancelled.set()
        raise RuntimeError("driver closed")

    monkeypatch.setattr(dlmod, "get_manifest_urls", failing)
    assert download_episode(("Show", 1, "http://x", str(tmp_path), 0, 0, control)) is False
    assert "Manifest retrieval error" not in capsys.readouterr().out


def test_manifest_error_reports_first_line(tmp_path, no_page, monkeypatch, capsys):
    class SeleniumError(Exception):
        msg = "timeout loading page\nstack trace line"

    def failing(url):
        raise SeleniumError()

    monkeypatch.setattr(dlmod, "get_manifest_urls", failing)
    assert download_episode(("Show", 1, "http://x", str(tmp_path))) is False
    out = capsys.readouterr().out
    assert "Manifest retrieval error: timeout loading page" in out
    assert "stack trace line" not in out


def test_no_manifest_while_cancelled_is_quiet(tmp_path, no_page, monkeypatch, capsys):
    control = DownloadControl()

    def nothing(url, control=None):
        control.cancelled.set()
        return set()

    monkeypatch.setattr(dlmod, "get_manifest_urls", nothing)
    assert download_episode(("Show", 1, "http://x", str(tmp_path), 0, 0, control)) is False
    assert "No manifest found" not in capsys.readouterr().out


def test_cancel_before_ffmpeg_starts(tmp_path, no_page, monkeypatch):
    control = DownloadControl()

    def manifests(url, control=None):
        control.cancelled.set()
        return {"http://x/m.m3u8"}

    monkeypatch.setattr(dlmod, "get_manifest_urls", manifests)
    monkeypatch.setattr(dlmod, "_run_ffmpeg", lambda *a, **k: pytest.fail("ffmpeg should not run"))
    assert download_episode(("Show", 1, "http://x", str(tmp_path), 0, 0, control)) is False


def test_missing_ffmpeg_is_reported(tmp_path, no_page, monkeypatch, capsys):
    monkeypatch.setattr(dlmod, "get_manifest_urls", lambda url: {"http://x/m.m3u8"})

    def missing(cmd, control=None):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(dlmod, "_run_ffmpeg", missing)
    assert download_episode(("Show", 1, "http://x", str(tmp_path))) is False
    assert "ffmpeg was not found" in capsys.readouterr().out


def test_success_without_output_file_fails(tmp_path, no_page, monkeypatch, capsys):
    monkeypatch.setattr(dlmod, "get_manifest_urls", lambda url: {"http://x/m.m3u8"})
    monkeypatch.setattr(dlmod, "_run_ffmpeg", lambda cmd, control=None: (0, b""))
    assert download_episode(("Show", 1, "http://x", str(tmp_path))) is False
    assert "created no output file" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_retry_without_output_keeps_retrying_then_fails(tmp_path, no_page, monkeypatch, capsys):
    monkeypatch.setattr(dlmod, "get_manifest_urls", lambda url: {"http://x/m.m3u8"})
    results = iter([(1, b"first error"), (0, b""), (1, b"last error")])
    monkeypatch.setattr(dlmod, "_run_ffmpeg", lambda cmd, control=None: next(results))
    assert download_episode(("Show", 1, "http://x", str(tmp_path), 0, 2)) is False
    assert "Download failed after 2 retries. Last error: last error" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_cancel_between_retries(tmp_path, no_page, monkeypatch):
    control = DownloadControl()
    monkeypatch.setattr(dlmod, "get_manifest_urls", lambda url, control=None: {"http://x/m.m3u8"})
    calls = []

    def fail_then_cancel(cmd, control_arg=None):
        calls.append(cmd)
        control.cancelled.set()
        return 1, b"error"

    monkeypatch.setattr(dlmod, "_run_ffmpeg", fail_then_cancel)
    assert download_episode(("Show", 1, "http://x", str(tmp_path), 0, 3, control)) is False
    assert len(calls) == 1


class DummyTk:
    def withdraw(self):
        pass

    def destroy(self):
        pass


@pytest.fixture
def quiet_run(monkeypatch):
    errors = []
    monkeypatch.setattr(dlmod, "banner", lambda: None)
    monkeypatch.setattr(dlmod.tk, "Tk", DummyTk)
    monkeypatch.setattr(dlmod.messagebox, "showerror", lambda title, msg: errors.append(msg))
    monkeypatch.setattr(dlmod, "find_episode_links", lambda url: [(1, "u1"), (2, "u2")])
    return errors


def test_run_download_rejects_bad_selection(tmp_path, quiet_run):
    result = dlmod.run_download("http://example.com/", None, str(tmp_path), False, "x-y", 1)
    assert result is None
    assert quiet_run == ["Episode selection must look like 1,3-5."]


def test_run_download_reports_when_selection_matches_nothing(tmp_path, quiet_run):
    result = dlmod.run_download("http://example.com/", None, str(tmp_path), False, "7", 1)
    assert result is None
    assert quiet_run == ["No matching episodes were found."]


def test_run_download_counts_failures(tmp_path, quiet_run, monkeypatch):
    class Pool:
        def __init__(self, workers):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def imap_unordered(self, func, args_list):
            return [args[1] == 1 for args in args_list]

    monkeypatch.setattr(dlmod.mp, "Pool", Pool)
    monkeypatch.setattr(dlmod, "tqdm", lambda it, total=None, desc=None: it)
    monkeypatch.setattr(dlmod.messagebox, "showinfo", lambda title, msg: None)
    summary = dlmod.run_download("http://example.com/", "Show", str(tmp_path), True, "", 2)
    assert (summary.total, summary.succeeded, summary.failed) == (2, 1, 1)
    assert summary.successful is False
