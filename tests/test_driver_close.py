"""Tests for get_driver's guard rails and close_driver's shutdown fallbacks."""

import subprocess
import threading

import pytest

import src.driver as drivermod


def test_get_driver_requires_pkg_resources(monkeypatch):
    monkeypatch.setattr(drivermod, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="setuptools<81"):
        drivermod.get_driver()


def test_get_driver_uses_new_process_group_on_windows(monkeypatch):
    captured = {}

    class Service:
        def __init__(self, path, popen_kw=None):
            captured["path"] = path
            captured["popen_kw"] = popen_kw

    # Patch (and so import) the Selenium modules before pretending to be on
    # Windows, since importing them reads real paths.
    monkeypatch.setattr("selenium.webdriver.chrome.service.Service", Service)
    monkeypatch.setattr("webdriver_manager.chrome.ChromeDriverManager.install", lambda self: "/fake/chromedriver")
    monkeypatch.setattr("seleniumwire.webdriver.Chrome", lambda service=None, options=None: ("driver", service))
    monkeypatch.setattr(drivermod.os, "name", "nt")
    monkeypatch.setattr(drivermod.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)

    result = drivermod.get_driver()

    assert result[0] == "driver"
    assert captured == {"path": "/fake/chromedriver", "popen_kw": {"creation_flags": 512}}


class QuitDriver:
    def __init__(self, error=None, hang=False):
        self.error = error
        self.hang = hang
        self.release = threading.Event()
        self.quit_called = False

    def quit(self):
        self.quit_called = True
        if self.hang:
            self.release.wait(5)
        if self.error:
            raise self.error


def test_close_driver_quits_normally():
    driver = QuitDriver()
    drivermod.close_driver(driver, timeout=1)
    assert driver.quit_called


def test_close_driver_swallows_quit_errors(caplog):
    caplog.set_level("DEBUG")
    driver = QuitDriver(error=RuntimeError("already gone"))
    drivermod.close_driver(driver, timeout=1)
    assert any("already closed" in record.getMessage() for record in caplog.records)


def test_close_driver_timeout_without_process_logs_warning(caplog):
    driver = QuitDriver(hang=True)
    drivermod.close_driver(driver, timeout=0.05)
    driver.release.set()
    assert any("no driver process" in record.getMessage() for record in caplog.records)


class FakeProcess:
    def __init__(self, wait_error=None, pid=4321):
        self.pid = pid
        self.wait_error = wait_error
        self.events = []

    def terminate(self):
        self.events.append("terminate")

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if self.wait_error:
            raise self.wait_error

    def kill(self):
        self.events.append("kill")


def hung_driver(process):
    driver = QuitDriver(hang=True)
    driver.service = type("Service", (), {"process": process})()
    return driver


def test_close_driver_terminates_hung_process():
    process = FakeProcess()
    driver = hung_driver(process)
    drivermod.close_driver(driver, timeout=0.05)
    driver.release.set()
    assert process.events == ["terminate", ("wait", 1)]


def test_close_driver_kills_process_group_when_terminate_hangs(monkeypatch):
    process = FakeProcess(wait_error=subprocess.TimeoutExpired("chromedriver", 1))
    killed = []
    monkeypatch.setattr(drivermod.os, "name", "posix")
    monkeypatch.setattr(drivermod.os, "getpgid", lambda pid: pid + 1, raising=False)
    monkeypatch.setattr(drivermod.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)), raising=False)
    driver = hung_driver(process)
    drivermod.close_driver(driver, timeout=0.05)
    driver.release.set()
    assert killed == [(4322, drivermod.signal.SIGKILL)]
    assert "kill" not in process.events


def test_close_driver_falls_back_to_kill_when_group_lookup_fails(monkeypatch):
    process = FakeProcess(wait_error=subprocess.TimeoutExpired("chromedriver", 1))
    monkeypatch.setattr(drivermod.os, "name", "posix")

    def no_group(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(drivermod.os, "getpgid", no_group, raising=False)
    driver = hung_driver(process)
    drivermod.close_driver(driver, timeout=0.05)
    driver.release.set()
    assert process.events[-1] == "kill"


def test_close_driver_uses_taskkill_on_windows(monkeypatch):
    process = FakeProcess(wait_error=subprocess.TimeoutExpired("chromedriver", 1), pid=99)
    runs = []
    monkeypatch.setattr(drivermod.os, "name", "nt")
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(drivermod.subprocess, "run", lambda args, **kwargs: runs.append((args, kwargs)))
    driver = hung_driver(process)
    drivermod.close_driver(driver, timeout=0.05)
    driver.release.set()
    assert len(runs) == 1
    args, kwargs = runs[0]
    assert args[0].endswith("taskkill.exe")
    assert args[1:] == ["/F", "/T", "/PID", "99"]
    assert kwargs["check"] is False
    assert "shell" not in kwargs


def test_close_driver_ignores_process_that_already_exited():
    process = FakeProcess(wait_error=ProcessLookupError(4321))
    driver = hung_driver(process)
    drivermod.close_driver(driver, timeout=0.05)
    driver.release.set()
    assert process.events == ["terminate", ("wait", 1)]
