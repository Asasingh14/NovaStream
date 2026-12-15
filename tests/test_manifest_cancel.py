"""Tests for get_manifest_urls' cancellation and error handling."""

import pytest

import src.manifest as manifestmod
from src.downloader import DownloadControl


class Request:
    def __init__(self, url, response=True, content_type=""):
        self.url = url
        self.response = type("Response", (), {"headers": {"content-type": content_type}}) if response else None


class Driver:
    def __init__(self, requests=(), on_get=None, timeout_error=None):
        self.requests = list(requests)
        self.on_get = on_get
        self.timeout_error = timeout_error
        self.visited = []

    def set_page_load_timeout(self, seconds):
        if self.timeout_error:
            raise self.timeout_error

    def get(self, url):
        self.visited.append(url)
        if self.on_get:
            self.on_get()

    def execute_script(self, script):
        pass


@pytest.fixture
def closed(monkeypatch):
    closed_drivers = []
    monkeypatch.setattr(manifestmod, "close_driver", closed_drivers.append)
    return closed_drivers


def use_driver(monkeypatch, driver):
    monkeypatch.setattr(manifestmod, "get_driver", lambda: driver)


def test_cancel_while_starting_browser(monkeypatch, closed):
    control = DownloadControl()
    driver = Driver()

    def start_and_cancel():
        control.cancelled.set()
        return driver

    monkeypatch.setattr(manifestmod, "get_driver", start_and_cancel)
    control.register_driver = lambda d: None
    assert manifestmod.get_manifest_urls("http://x", control=control) == set()
    assert driver.visited == []
    assert closed == []  # cancel owns closing the browser


def test_timeout_setting_error_is_ignored(monkeypatch, closed):
    driver = Driver(requests=[Request("http://x/a.m3u8")], timeout_error=RuntimeError("unsupported"))
    use_driver(monkeypatch, driver)
    assert manifestmod.get_manifest_urls("http://x", wait=0) == {"http://x/a.m3u8"}
    assert closed == [driver]


def test_timeout_setting_error_while_cancelled(monkeypatch, closed):
    control = DownloadControl()
    control.register_driver = lambda d: None
    driver = Driver()
    use_driver(monkeypatch, driver)

    def failing_timeout(seconds):
        control.cancelled.set()
        raise RuntimeError("browser closed")

    driver.set_page_load_timeout = failing_timeout
    assert manifestmod.get_manifest_urls("http://x", control=control) == set()
    assert driver.visited == []


def test_cancel_during_page_load(monkeypatch, closed):
    control = DownloadControl()
    control.register_driver = lambda d: None
    driver = Driver(on_get=control.cancelled.set, requests=[Request("http://x/a.m3u8")])
    use_driver(monkeypatch, driver)
    assert manifestmod.get_manifest_urls("http://x", control=control) == set()


def test_cancel_while_waiting_for_manifest(monkeypatch, closed):
    control = DownloadControl()
    control.register_driver = lambda d: None
    driver = Driver()
    use_driver(monkeypatch, driver)
    monkeypatch.setattr(manifestmod.time, "sleep", lambda seconds: control.cancelled.set())
    assert manifestmod.get_manifest_urls("http://x", wait=30, control=control) == set()


def test_request_without_response_is_matched_by_url(monkeypatch, closed):
    driver = Driver(requests=[Request("http://x/b.M3U8", response=False), Request("http://x/c.ts", response=False)])
    use_driver(monkeypatch, driver)
    assert manifestmod.get_manifest_urls("http://x", wait=0) == {"http://x/b.M3U8"}


def test_browser_error_is_raised_and_browser_closed(monkeypatch, closed):
    def crash():
        raise RuntimeError("page crashed")

    driver = Driver(on_get=crash)
    use_driver(monkeypatch, driver)
    with pytest.raises(RuntimeError, match="page crashed"):
        manifestmod.get_manifest_urls("http://x")
    assert closed == [driver]


def test_browser_error_after_cancel_returns_empty(monkeypatch, closed):
    control = DownloadControl()
    unregistered = []
    control.register_driver = lambda d: None
    control.unregister_driver = unregistered.append

    def crash():
        control.cancelled.set()
        raise RuntimeError("browser closed")

    driver = Driver(on_get=crash)
    use_driver(monkeypatch, driver)
    assert manifestmod.get_manifest_urls("http://x", control=control) == set()
    assert unregistered == [driver]
    assert closed == []
