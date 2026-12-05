import json

import pytest

from solstead.pause import PauseError, RecordingPause, parse


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


def test_timed_pause_runs_out_and_is_reported_once(tmp_path):
    clock = Clock()
    pause = RecordingPause(tmp_path / "pause.json", clock)
    assert not pause.paused and pause.status()["paused"] is False
    status = pause.pause(30)
    assert pause.paused and status["remaining_seconds"] == 1800
    assert status["until_unix"] == int(clock.now) + 1800
    clock.now += 1799
    assert pause.paused and not pause.expired()
    clock.now += 1
    assert not pause.paused
    assert pause.expired() and not pause.expired()
    assert not (tmp_path / "pause.json").exists()


def test_pause_survives_a_restart(tmp_path):
    clock = Clock()
    RecordingPause(tmp_path / "pause.json", clock).pause(60)
    clock.now += 600
    again = RecordingPause(tmp_path / "pause.json", clock)
    assert again.paused and again.status()["remaining_seconds"] == 3000


def test_pause_until_resumed(tmp_path):
    clock = Clock()
    pause = RecordingPause(tmp_path / "pause.json", clock)
    status = pause.pause(None)
    assert status["until_unix"] is None and status["remaining_seconds"] is None
    clock.now += 365 * 86400
    assert pause.paused and not pause.expired()
    assert RecordingPause(tmp_path / "pause.json", clock).paused
    assert pause.resume() and not pause.paused and not pause.resume()
    assert not (tmp_path / "pause.json").exists()


def test_a_new_pause_replaces_the_old_one(tmp_path):
    clock = Clock()
    pause = RecordingPause(tmp_path / "pause.json", clock)
    pause.pause(None)
    assert pause.pause(5)["remaining_seconds"] == 300


def test_unreadable_file_means_recording(tmp_path):
    (tmp_path / "pause.json").write_text("{not json")
    assert not RecordingPause(tmp_path / "pause.json").paused
    (tmp_path / "pause.json").write_text(json.dumps({"paused": True, "until_unix": "soon"}))
    assert not RecordingPause(tmp_path / "pause.json").paused


@pytest.mark.parametrize("minutes", [0, -5, 1.5, "30", True, 30 * 24 * 60 + 1])
def test_bad_lengths_are_refused(tmp_path, minutes):
    with pytest.raises(PauseError):
        RecordingPause(tmp_path / "pause.json").pause(minutes)


def test_parse_needs_minutes():
    assert parse({"minutes": 5}) == 5 and parse({"minutes": None}) is None
    with pytest.raises(PauseError):
        parse({})
