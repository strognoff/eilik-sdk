"""Offline, fail-closed Mission Control policy. No device or network polling."""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Callable, Mapping, Protocol

BOT_LABELS = {"nova": "Nova", "quinn": "Quinn", "rod": "Rod", "jarvis": "Jarvis"}
BOT_HEALTH = frozenset({"healthy", "degraded", "blocked", "unknown"})
EVENT_TYPES = frozenset({"blocked", "recovered"})
MAX_SNAPSHOT_AGE_S = 180
MAX_EVENT_AGE_S = 600
MIN_INTERVAL_S = 600
DISPLAY_HOLD_S = 5
QUIET_START_HOUR = 21
QUIET_END_HOUR = 8
MAX_SEEN = 512
DEDUPE_TTL_S = 86400


class Transport(Protocol):
    def display_text(self, payload: Mapping[str, object]) -> bool: ...


def _epoch(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_snapshot(snapshot: object, now: float) -> bool:
    if not isinstance(snapshot, dict) or type(snapshot.get("version")) is not int or snapshot.get("version") != 1 or set(snapshot)!={"version","generated_at","bots","events"}:
        return False
    generated = snapshot.get("generated_at")
    if not _epoch(generated) or generated > now+5 or now - generated > MAX_SNAPSHOT_AGE_S:
        return False
    bots = snapshot.get("bots")
    if not isinstance(bots, list) or len(bots) != len(BOT_LABELS):
        return False
    ids = set()
    for bot in bots:
        if not isinstance(bot, dict) or set(bot)!={"id","health","status","collected_at"}:
            return False
        if (not isinstance(bot["id"], str) or bot["id"] not in BOT_LABELS or bot["id"] in ids or
            not isinstance(bot["health"], str) or bot["health"] not in BOT_HEALTH):
            return False
        if bot["status"]!=bot["health"] or not _epoch(bot["collected_at"]):
            return False
        if bot["collected_at"] > now+5 or now - bot["collected_at"] > MAX_SNAPSHOT_AGE_S:
            return False
        ids.add(bot["id"])
    if ids != set(BOT_LABELS):
        return False
    events = snapshot.get("events")
    if not isinstance(events, list) or len(events)>32:
        return False
    for event in events:
        if not isinstance(event, dict):
            return False
        if set(event)!={"bot_id", "transition", "event_id", "occurred_at", "status"}:
            return False
        if (not isinstance(event["bot_id"], str) or event["bot_id"] not in BOT_LABELS or
            not isinstance(event["transition"], str) or event["transition"] not in EVENT_TYPES):
            return False
        if not isinstance(event["event_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", event["event_id"]):
            return False
        if not _epoch(event["occurred_at"]) or event["occurred_at"] > now+5:
            return False
        if not isinstance(event["status"], str) or event["status"] != event["transition"]:
            return False
    return True


def _key(event: Mapping[str, object]) -> str:
    raw = f"{event['bot_id']}|{event['transition']}|{event['event_id']}".encode()
    return hashlib.sha256(raw).hexdigest()


class MissionControlClient:
    """Consume trusted snapshot event IDs at-most-once, including ambiguous sends."""

    def __init__(self, transport: Transport, state_path: str | Path, *, clock: Callable[[], float] = time.time):
        self.transport = transport
        self.state_path = Path(state_path)
        self.clock = clock

    def _read_state(self) -> dict:
        try:
            if self.state_path.is_symlink(): raise ValueError("unsafe state symlink")
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "seen": [], "last_sent_at": None, "baseline": False}
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError("mission-control state unreadable; refusing to reset") from exc
        if (not isinstance(state, dict) or state.get("version") != 1 or
            not isinstance(state.get("seen"), list) or len(state["seen"]) > MAX_SEEN or
            any(not isinstance(x, dict) or not isinstance(x.get("key"), str) or
                not re.fullmatch(r"[0-9a-f]{64}", x["key"]) or not _epoch(x.get("expires_at")) for x in state["seen"]) or
            not isinstance(state.get("baseline"), bool) or
            (state.get("last_sent_at") is not None and not _epoch(state["last_sent_at"]))):
            raise ValueError("mission-control state malformed; refusing to reset")
        return state

    def _write_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state_path.parent.is_symlink() or self.state_path.parent.stat().st_mode & 0o077: raise ValueError("unsafe state directory")
        fd, tmp = tempfile.mkstemp(prefix=".mission-control-", dir=self.state_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.state_path)
            os.chmod(self.state_path, 0o600)
            dfd = os.open(self.state_path.parent, os.O_DIRECTORY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        finally:
            try: os.unlink(tmp)
            except FileNotFoundError: pass

    def process(self, snapshot: object, *, london_hour: int) -> str:
        now = self.clock()
        if not _valid_snapshot(snapshot, now):
            return "invalid_snapshot"
        assert isinstance(snapshot, dict)
        if not 0 <= london_hour <= 23:
            return "invalid_snapshot"
        self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state_path.parent.is_symlink() or self.state_path.parent.stat().st_mode & 0o077: raise ValueError("unsafe state directory")
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            state = self._read_state()
            events = snapshot["events"]
            ids = [_key(e) for e in events]
            if not state["baseline"]:
                state["seen"] = [{"key": key, "expires_at": now + DEDUPE_TTL_S} for key in dict.fromkeys(ids)][-MAX_SEEN:]
                state["baseline"] = True
                self._write_state(state)
                return "baseline"
            # Expiry is bounded and only applies after the event's ten-minute eligibility window.
            state["seen"] = [item for item in state["seen"] if item["expires_at"] > now]
            existing = {item["key"] for item in state["seen"]}
            candidates = [e for e, key in zip(events, ids) if key not in existing and now - e["occurred_at"] <= MAX_EVENT_AGE_S]
            if not candidates:
                merged = {item["key"]: item for item in state["seen"]}
                for key in ids:
                    merged.setdefault(key, {"key": key, "expires_at": now + DEDUPE_TTL_S})
                state["seen"] = list(merged.values())[-MAX_SEEN:]
                self._write_state(state)
                return "stale" if any(k not in existing for k in ids) else "quiet"
            event = min(candidates, key=lambda e: e["occurred_at"])
            event_key = _key(event)
            # Reserve before transport: false, timeout, and exception all consume this event.
            state["seen"] = state["seen"] + [{"key": event_key, "expires_at": now + DEDUPE_TTL_S}]
            state["seen"] = state["seen"][-MAX_SEEN:]
            if london_hour >= QUIET_START_HOUR or london_hour < QUIET_END_HOUR:
                self._write_state(state)
                return "quiet_hours"
            last = state["last_sent_at"]
            if last is not None and now - last < MIN_INTERVAL_S:
                self._write_state(state)
                return "rate_limited"
            state["last_sent_at"] = now
            self._write_state(state)
            phrase = {"blocked": "Needs attention", "recovered": "Recovered"}[event["transition"]]
            payload = {"text": f"{BOT_LABELS[event['bot_id']]}: {phrase}", "hold_seconds": DISPLAY_HOLD_S, "auto_idle": True}
            try:
                result = self.transport.display_text(payload)
            except Exception:
                return "unavailable"
            return "displayed" if result is True else "unavailable"
        finally:
            os.close(lock_fd)
