import json

from reblox.places import logfile as L
from reblox.places import stamp as S

from test_places_log import J1, J2, join, report

WHOLE = {"bytes_wanted": 1000, "bytes_read": 1000, "stopped_early": False}


def test_stamp_fields():
    s = S.from_events(L.parse([join(1, J1, 99), report(3, 99, 555)]), client_version="0.7", coverage=WHOLE)
    assert set(s) == {"format", "client_version", "place_id", "universe_id", "job_id", "place_version",
                      "arrived_by", "complete", "mixed", "coverage"}
    assert s["format"] == 1 and s["client_version"] == "0.7" and s["arrived_by"] == "join"
    assert s["place_id"] == {"value": 99, "source": "log"}
    assert s["universe_id"] == {"value": 555, "source": "log"}
    assert s["job_id"] == {"value": J1, "source": "log"}
    assert s["place_version"]["value"] is None and s["place_version"]["unread"]
    assert s["complete"] is True and s["mixed"] is False
    assert S.from_events(L.parse([join(1, J1, 99)]), confirmed=("place_id",))["place_id"]["source"] == "log+memory"


def test_missing_universe_is_unread_not_copied():
    s = S.from_events(L.parse([join(1, J1, 99), report(3, 99, 555), join(50, J2, 100)]))
    assert s["universe_id"]["value"] is None and s["universe_id"]["unread"]
    none = S.from_events([])
    assert none["place_id"]["value"] is None and none["arrived_by"] is None and none["complete"] is False


def test_complete_needs_the_bytes():
    ev = L.parse([join(1, J1, 99)])
    for cov in (None, {**WHOLE, "stopped_early": True}, {**WHOLE, "bytes_read": 600},
                {**WHOLE, "bytes_wanted": 0, "bytes_read": 0}):
        assert S.from_events(ev, coverage=cov)["complete"] is False


def test_write_read_and_sidecar_only(tmp_path, monkeypatch):
    snap = str(tmp_path / "a.readump")
    assert S.read_beside(snap) is None
    logs = tmp_path / "Roblox" / "logs"
    logs.mkdir(parents=True)
    (logs / "0.7_20261223T010000Z_Player_AAAAA_last.log").write_text(join(1, J1, 99) + "\n")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert S.read_beside(snap) is None                        # never today's log
    s = S.from_events(L.parse([join(1, J2, 100)]))
    S.write(S.beside(snap), s)
    assert S.beside(snap) == snap + ".world.json"
    assert S.read_beside(snap) == s
    (tmp_path / "a.readump.world.json").write_text(json.dumps({"format": 2}))
    assert S.read_beside(snap) is None
