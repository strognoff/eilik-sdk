import json
import threading

import pytest

from eilik.mission_control import MissionControlClient

NOW = 1_800_000_000


class FakeTransport:
    def __init__(self, result=True, raises=False):
        self.result, self.raises, self.calls = result, raises, []
        self.guard = threading.Lock()

    def display_text(self, payload):
        with self.guard:
            self.calls.append(dict(payload))
        if self.raises:
            raise TimeoutError("private transport detail")
        return self.result


def snapshot(*events, generated=NOW, collected=NOW):
    return {"version": 1, "generated_at": generated,
            "bots": [{"id": name, "health": "healthy", "status": "healthy", "collected_at": collected}
                     for name in ("nova", "quinn", "rod", "jarvis")],
            "events": list(events)}


def event(id="evt-1", bot="nova", transition="blocked", status=None, at=NOW):
    return {"bot_id": bot, "transition": transition, "event_id": id,
            "occurred_at": at, "status": status or transition}


def client(tmp_path, transport=None, now=NOW):
    t = transport or FakeTransport()
    return MissionControlClient(t, tmp_path / "private" / "state.json", clock=lambda: now), t


def test_first_full_snapshot_baselines_all_existing_events_silently(tmp_path):
    c, t = client(tmp_path)
    assert c.process(snapshot(event("old"), event("older", transition="recovered")), london_hour=15) == "baseline"
    assert not t.calls
    assert c.process(snapshot(event("old")), london_hour=15) == "quiet"


def test_new_event_uses_only_fixed_phrase_not_raw_fields(tmp_path):
    c, t = client(tmp_path)
    c.process(snapshot(), london_hour=15)
    assert c.process(snapshot(event()), london_hour=15) == "displayed"
    assert t.calls[0] == {"text": "Nova: Needs attention", "hold_seconds": 5, "auto_idle": True}


def test_raw_status_is_rejected_not_interpolated(tmp_path):
    c, t = client(tmp_path)
    c.process(snapshot(), london_hour=15)
    data = snapshot(event(status="SECRET post title @someone"))
    assert c.process(data, london_hour=15) == "invalid_snapshot"
    assert not t.calls


@pytest.mark.parametrize("bad", [
    None, {}, {"version": 2},
    snapshot(generated=NOW - 181), snapshot(collected=NOW - 181),
    {**snapshot(), "bots": snapshot()["bots"][:-1]},
    {**snapshot(), "bots": snapshot()["bots"] + [snapshot()["bots"][0]]},
    snapshot(event("x", transition="Published")),
    snapshot(event("x", status="raw label")),
    snapshot({"bot_id": "nova", "transition": "blocked", "event_id": "bad!", "occurred_at": NOW, "status": "blocked"}),
])
def test_invalid_or_mixed_snapshots_fail_closed(tmp_path, bad):
    c, t = client(tmp_path)
    assert c.process(bad, london_hour=15) == "invalid_snapshot"
    assert not t.calls
    assert not c.state_path.exists()


def test_stale_event_ignored_and_quiet_hour_reserved(tmp_path):
    c, t = client(tmp_path)
    c.process(snapshot(), london_hour=15)
    assert c.process(snapshot(event("old", at=NOW - 601)), london_hour=15) == "stale"
    assert c.process(snapshot(event("night")), london_hour=22) == "quiet_hours"
    assert c.process(snapshot(event("night")), london_hour=15) == "quiet"
    assert not t.calls


@pytest.mark.parametrize("transport", [FakeTransport(False), FakeTransport(raises=True)])
def test_false_or_ambiguous_exception_is_reserved_and_never_retried(tmp_path, transport):
    c, t = client(tmp_path, transport)
    c.process(snapshot(), london_hour=15)
    assert c.process(snapshot(event()), london_hour=15) == "unavailable"
    c.transport = FakeTransport(True)
    assert c.process(snapshot(event()), london_hour=15) == "quiet"
    assert len(t.calls) == 1


def test_rate_limit_is_reserved_before_request(tmp_path):
    c, t = client(tmp_path)
    c.process(snapshot(), london_hour=15)
    assert c.process(snapshot(event()), london_hour=15) == "displayed"
    assert c.process(snapshot(event("evt-2", bot="quinn")), london_hour=15) == "rate_limited"
    assert len(t.calls) == 1


def test_malformed_state_rejected_not_reset(tmp_path):
    c, t = client(tmp_path)
    c.state_path.parent.mkdir(mode=0o700)
    c.state_path.write_text("{broken")
    with pytest.raises(ValueError, match="refusing to reset"):
        c.process(snapshot(), london_hour=15)
    assert not t.calls


def test_concurrent_clients_only_issue_one_physical_request(tmp_path):
    c, t = client(tmp_path)
    c.process(snapshot(), london_hour=15)
    clients = [MissionControlClient(t, c.state_path, clock=lambda: NOW) for _ in range(2)]
    results = []
    threads = [threading.Thread(target=lambda x=x: results.append(x.process(snapshot(event()), london_hour=15))) for x in clients]
    for th in threads: th.start()
    for th in threads: th.join()
    assert sorted(results) == ["displayed", "quiet"]
    assert len(t.calls) == 1


def test_private_permissions_and_no_publication_mode(tmp_path):
    c, t = client(tmp_path)
    c.process(snapshot(), london_hour=15)
    assert c.process(snapshot(event(transition="recovered")), london_hour=15) == "displayed"
    assert t.calls[0]["text"] == "Nova: Recovered"
    assert c.state_path.stat().st_mode & 0o777 == 0o600
    assert c.state_path.parent.stat().st_mode & 0o777 == 0o700
    state = json.loads(c.state_path.read_text())
    assert "SECRET" not in c.state_path.read_text()
    assert state["baseline"] is True

def test_raw_bot_field_rejected(tmp_path):
    c,t=client(tmp_path);s=snapshot();s["bots"][0]["status"]="PRIVATE RAW"
    assert c.process(s,london_hour=15)=="invalid_snapshot"
    assert not t.calls
