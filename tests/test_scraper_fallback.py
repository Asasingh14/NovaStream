"""Tests for the scraper's link filtering and its Selenium fallback with cancellation."""

from threading import Event

from src import scraper
from src.downloader import DownloadControl
from src.scraper import find_episode_links


class Page:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def serve(monkeypatch, html):
    monkeypatch.setattr(scraper.requests, "get", lambda *args, **kwargs: Page(html))


class SlowDriver:
    """Driver whose page only shows episode links after a few reads."""

    def __init__(self, sources):
        self.sources = list(sources)
        self.visited = []
        self.closed = False

    def get(self, url):
        self.visited.append(url)

    @property
    def page_source(self):
        if len(self.sources) > 1:
            return self.sources.pop(0)
        return self.sources[0]

    def quit(self):
        self.closed = True


def test_static_parse_ignores_other_links_and_dedupes(monkeypatch):
    serve(
        monkeypatch,
        '<a href="/about">About</a><a href="/s/ep-2">2</a><a href="/s/ep-1">1</a>'
        '<a href="/s/episode-2?mirror=1">2 again</a><a>no href</a>',
    )
    assert find_episode_links("https://site.test/s/") == [
        (1, "https://site.test/s/ep-1"),
        (2, "https://site.test/s/episode-2?mirror=1"),
    ]


def test_fallback_waits_for_links_to_render(monkeypatch):
    serve(monkeypatch, "<p>loading</p>")
    driver = SlowDriver(["<div></div>", "<div></div>", '<a href="/x">x</a><a href="ep-4">4</a>'])
    monkeypatch.setattr(scraper, "get_driver", lambda: driver)
    monkeypatch.setattr(scraper.time, "sleep", lambda seconds: None)
    assert find_episode_links("https://site.test/show/") == [(4, "https://site.test/show/ep-4")]
    assert driver.visited == ["https://site.test/show/"]
    assert driver.closed


def test_fallback_gives_up_after_deadline(monkeypatch):
    serve(monkeypatch, "")
    driver = SlowDriver(["<div>nothing here</div>"])
    clock = iter([0, 1, 2, 6, 7])
    monkeypatch.setattr(scraper, "get_driver", lambda: driver)
    monkeypatch.setattr(scraper.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(scraper.time, "sleep", lambda seconds: None)
    assert find_episode_links("https://site.test/") == []
    assert driver.closed


def test_cancel_after_static_fetch_skips_parsing(monkeypatch):
    control = DownloadControl()

    def get(*args, **kwargs):
        control.cancelled.set()
        return Page('<a href="ep-1">1</a>')

    monkeypatch.setattr(scraper.requests, "get", get)
    assert find_episode_links("https://site.test/", control=control) == []


def test_fallback_registers_driver_and_leaves_it_to_cancel(monkeypatch):
    serve(monkeypatch, "")
    control = DownloadControl()
    driver = SlowDriver(["<div></div>"])
    registered = []
    control.register_driver = lambda d: (registered.append(d), control.cancelled.set())
    control.unregister_driver = lambda d: registered.remove(d)
    monkeypatch.setattr(scraper, "get_driver", lambda: driver)
    assert find_episode_links("https://site.test/", control=control) == []
    assert driver.visited == []  # never navigated after cancel
    assert registered == []  # unregistered again
    assert driver.closed is False  # DownloadControl.cancel closes it instead


def test_cancel_while_waiting_for_render(monkeypatch):
    serve(monkeypatch, "")
    control = DownloadControl()
    driver = SlowDriver(["<div></div>"])
    monkeypatch.setattr(scraper, "get_driver", lambda: driver)
    monkeypatch.setattr(scraper.time, "sleep", lambda seconds: control.cancelled.set())
    assert find_episode_links("https://site.test/", control=control) == []
    assert driver.visited == ["https://site.test/"]


def test_errors_after_cancel_are_not_logged(monkeypatch, caplog):
    serve(monkeypatch, "")
    control = type("Control", (), {})()
    control.cancelled = Event()
    control.register_driver = lambda d: None
    control.unregister_driver = lambda d: None

    class Broken:
        def get(self, url):
            control.cancelled.set()
            raise RuntimeError("browser closed")

        def quit(self):
            raise AssertionError("cancel path should not close the driver here")  # pragma: no cover

    monkeypatch.setattr(scraper, "get_driver", lambda: Broken())
    assert find_episode_links("https://site.test/", control=control) == []
    assert not any("Selenium fallback" in record.getMessage() for record in caplog.records)


def test_fallback_failure_is_logged(monkeypatch, caplog):
    serve(monkeypatch, "")

    def no_browser():
        raise RuntimeError("chrome missing")

    monkeypatch.setattr(scraper, "get_driver", no_browser)
    assert find_episode_links("https://site.test/") == []
    assert any("chrome missing" in record.getMessage() for record in caplog.records)
