"""Tests for the GUI's form, queue and episode-planning logic (no window needed)."""

import json
import os
from threading import Event
from types import SimpleNamespace

import pytest

from src import gui


def make_config(**overrides):
    config = {
        "url": "https://example.com/show",
        "name": "",
        "output": "downloads",
        "download_all": True,
        "episode_list": "",
        "workers": 4,
        "retries": 3,
        "delay": 0,
    }
    config.update(overrides)
    return config


def test_queue_file_path_posix(monkeypatch, tmp_path):
    monkeypatch.setattr(gui.os, "name", "posix")
    monkeypatch.setattr(gui.os.path, "expanduser", lambda _path: str(tmp_path))
    assert gui._queue_file_path() == os.path.join(str(tmp_path), ".novastream", "drama_queue.json")


def test_queue_file_path_windows_uses_appdata(monkeypatch):
    monkeypatch.setattr(gui.os, "name", "nt")
    monkeypatch.setenv("APPDATA", "C:/Users/me/AppData/Roaming")
    assert gui._queue_file_path() == os.path.join(
        "C:/Users/me/AppData/Roaming", "NovaStream", "drama_queue.json"
    )


@pytest.mark.parametrize("cpus, expected", [(1, 1), (0, 1), (8, 8), (64, 16)])
def test_max_worker_count_is_between_1_and_16(cpus, expected):
    assert gui.max_worker_count(cpus) == expected


def test_max_worker_count_defaults_to_cpu_count(monkeypatch):
    monkeypatch.setattr(gui.mp, "cpu_count", lambda: 6)
    assert gui.max_worker_count() == 6


def test_build_config_strips_and_clamps_values():
    config = gui.build_config(
        "  https://example.com/show  ",
        "  My Show ",
        "   ",
        1,
        " 1,3-5 ",
        99,
        -2,
        -10,
        max_workers=8,
    )
    assert config == {
        "url": "https://example.com/show",
        "name": "My Show",
        "output": "downloads",
        "download_all": True,
        "episode_list": "1,3-5",
        "workers": 8,
        "retries": 0,
        "delay": 0,
    }


def test_build_config_keeps_at_least_one_worker():
    config = gui.build_config("https://x", "", "out", False, "1", 0, 2, 5, max_workers=4)
    assert config["workers"] == 1
    assert config["output"] == "out"
    assert config["download_all"] is False
    assert config["delay"] == 5


@pytest.mark.parametrize(
    "overrides, error",
    [
        ({"url": ""}, "Enter a valid http:// or https:// drama URL."),
        ({"url": "ftp://example.com"}, "Enter a valid http:// or https:// drama URL."),
        ({"url": "example.com/show"}, "Enter a valid http:// or https:// drama URL."),
        (
            {"download_all": False, "episode_list": ""},
            "Enter an episode selection or enable Download ALL episodes.",
        ),
        ({"download_all": False, "episode_list": "one-two"}, "Episode selection must look like 1,3-5."),
        ({"download_all": False, "episode_list": "1-"}, "Episode selection must look like 1,3-5."),
    ],
)
def test_validate_config_rejects_bad_input(overrides, error):
    assert gui.validate_config(make_config(**overrides)) == error


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"url": "HTTP://EXAMPLE.COM/show"},
        {"download_all": False, "episode_list": "1,3-5"},
        {"download_all": True, "episode_list": "garbage is ignored when downloading all"},
    ],
)
def test_validate_config_accepts_good_input(overrides):
    assert gui.validate_config(make_config(**overrides)) is None


def test_queue_label_prefers_name():
    assert gui.queue_label({"url": "https://x", "name": "Show"}) == "Show"
    assert gui.queue_label({"url": "https://x", "name": ""}) == "https://x"
    assert gui.queue_label({"url": "https://x"}) == "https://x"


def test_form_values_fills_defaults_and_clamps():
    values = gui.form_values({"url": "https://x", "workers": "40", "retries": -1, "delay": "15"}, 8)
    assert values == {
        "url": "https://x",
        "name": "",
        "output": "downloads",
        "download_all": True,
        "episode_list": "",
        "workers": 8,
        "retries": 0,
        "delay": 15,
    }


def test_write_then_read_queue_round_trip(tmp_path):
    queue_file = tmp_path / "nested" / "dir" / "queue.json"
    entries = [make_config(name="A"), make_config(url="https://example.com/b")]
    gui.write_queue(str(queue_file), entries)
    assert json.loads(queue_file.read_text(encoding="utf-8")) == entries
    assert gui.read_queue(str(queue_file), str(tmp_path / "legacy.json")) == entries


def test_read_queue_falls_back_to_legacy_file(tmp_path):
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps([make_config(name="Old")]), encoding="utf-8")
    loaded = gui.read_queue(str(tmp_path / "missing.json"), str(legacy))
    assert [entry["name"] for entry in loaded] == ["Old"]


def test_read_queue_missing_files_gives_empty_queue(tmp_path):
    assert gui.read_queue(str(tmp_path / "a.json"), str(tmp_path / "b.json")) == []


def test_read_queue_skips_entries_without_url(tmp_path):
    queue_file = tmp_path / "queue.json"
    queue_file.write_text(
        json.dumps([{"name": "no url"}, "not a dict", {"url": ""}, {"url": "https://ok"}]),
        encoding="utf-8",
    )
    assert gui.read_queue(str(queue_file), str(tmp_path / "legacy.json")) == [{"url": "https://ok"}]


@pytest.mark.parametrize("content", ["{not json", json.dumps({"url": "https://x"}), json.dumps(5)])
def test_read_queue_ignores_corrupt_files(tmp_path, caplog, content):
    queue_file = tmp_path / "queue.json"
    queue_file.write_text(content, encoding="utf-8")
    assert gui.read_queue(str(queue_file), str(tmp_path / "legacy.json")) == []
    assert any("drama queue" in record.getMessage() for record in caplog.records)


def test_write_queue_raises_when_folder_cannot_be_made(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(OSError):
        gui.write_queue(str(blocker / "queue.json"), [])


def test_drama_location_uses_sanitized_name():
    name, folder = gui.drama_location(make_config(name="My: Show?", output="out"))
    assert name == "My_Show"
    assert folder == os.path.join("out", "My_Show")


def test_drama_location_derives_name_from_url():
    name, folder = gui.drama_location(make_config(url="https://example.com/the-show/", output=""))
    assert name == "the_show"
    assert folder == os.path.join("downloads", "the_show")


def test_drama_location_blocks_path_traversal():
    name, folder = gui.drama_location(make_config(name="../../etc", output="out"))
    assert ".." not in name
    assert os.path.dirname(folder) == "out"


def fail_if_called(*_args, **_kwargs):
    raise AssertionError("should not be called")  # pragma: no cover


def test_plan_episodes_single_episode_url_skips_scraping():
    config = make_config(url="https://example.com/show-episode-7/")
    assert gui.plan_episodes(config, fail_if_called, fail_if_called) == [(7, config["url"])]


def test_plan_episodes_download_all_sorts_found_links():
    found = [(3, "u3"), (1, "u1"), (2, "u2")]
    episodes = gui.plan_episodes(make_config(), lambda url, control=None: found, fail_if_called)
    assert episodes == [(1, "u1"), (2, "u2"), (3, "u3")]


def test_plan_episodes_filters_to_requested_selection():
    found = [(number, f"u{number}") for number in range(1, 8)]
    config = make_config(download_all=False, episode_list="2,5-6")
    episodes = gui.plan_episodes(config, lambda url, control=None: found, fail_if_called)
    assert episodes == [(2, "u2"), (5, "u5"), (6, "u6")]


def test_plan_episodes_asks_for_total_when_nothing_found():
    episodes = gui.plan_episodes(make_config(url="https://example.com/show/"), lambda url, control=None: [], lambda: 3)
    assert episodes == [
        (1, "https://example.com/show-episode-1/"),
        (2, "https://example.com/show-episode-2/"),
        (3, "https://example.com/show-episode-3/"),
    ]


@pytest.mark.parametrize("answer", [None, 0])
def test_plan_episodes_dismissed_prompt_means_cancelled(answer):
    assert gui.plan_episodes(make_config(), lambda url, control=None: [], lambda: answer) is None


def test_plan_episodes_builds_urls_from_selection_when_nothing_found():
    config = make_config(download_all=False, episode_list="4,2")
    episodes = gui.plan_episodes(config, lambda url, control=None: [], fail_if_called)
    assert episodes == [
        (2, "https://example.com/show-episode-2/"),
        (4, "https://example.com/show-episode-4/"),
    ]


def test_plan_episodes_returns_empty_when_selection_matches_nothing():
    config = make_config(download_all=False, episode_list="9")
    assert gui.plan_episodes(config, lambda url, control=None: [(1, "u1")], fail_if_called) == []


def test_plan_episodes_returns_none_when_cancelled_while_scraping():
    control = SimpleNamespace(cancelled=Event())

    def find_links(url, control=None):
        control.cancelled.set()
        return [(1, "u1")]

    assert gui.plan_episodes(make_config(), find_links, fail_if_called, control) is None


def test_plan_episodes_passes_control_to_scraper():
    control = SimpleNamespace(cancelled=Event())
    seen = {}

    def find_links(url, control=None):
        seen["control"] = control
        return [(1, "u1")]

    gui.plan_episodes(make_config(), find_links, fail_if_called, control)
    assert seen["control"] is control


def test_describe_outcome_cancelled_has_no_dialog():
    assert gui.describe_outcome(1, 0, cancelled=True) == ("Canceled; completed files kept", None)


def test_describe_outcome_error():
    assert gui.describe_outcome(error_message="boom") == ("Failed", ("showerror", "Download Error", "boom"))


def test_describe_outcome_partial_failure_warns():
    status, dialog = gui.describe_outcome(2, 1, drama_dir="out/Show")
    assert status == "Completed with errors"
    assert dialog == (
        "showwarning",
        "Download Incomplete",
        "2 succeeded and 1 failed. Files saved in:\nout/Show",
    )


def test_describe_outcome_all_failed():
    status, dialog = gui.describe_outcome(0, 3)
    assert status == "Failed"
    assert dialog[0] == "showerror"
    assert "3 failed" in dialog[2]


def test_describe_outcome_success_announces_unless_queued():
    status, dialog = gui.describe_outcome(4, 0, drama_dir="out/Show")
    assert status == "Completed"
    assert dialog == ("showinfo", "Done", "✅ Done! 4 succeeded, 0 failed. Files saved in:\nout/Show")
    assert gui.describe_outcome(4, 0, announce_success=False) == ("Completed", None)


def test_queue_summary():
    assert gui.queue_summary(2, 1) == "2 drama(s) completed; 1 failed."
