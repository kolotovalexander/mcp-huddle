"""Bounded, local advice for repeated unchanged room status reads.

Inspired by pi-warden's advisory-only call-waste detector; no upstream code,
model judge, message classification, or wake suppression is used here.
"""

from collections import OrderedDict
import hashlib
import json
import threading
import time


class PollAdvice:
    """One advisory per rapid unchanged run, scoped to a server's room.

    Multiple callers share the count; it is not evidence about any one agent.
    Only a digest, count and monotonic timestamp are retained, never bodies.
    """

    def __init__(self, max_rooms: int = 256, interval: float = 15.0):
        if max_rooms < 1 or interval <= 0:
            raise ValueError("positive capacity and interval required")
        self.max_rooms = max_rooms
        self.interval = interval
        self._rooms = OrderedDict()
        self._lock = threading.Lock()

    def observe(self, room_id: str, snapshot: dict, *, at: float | None = None):
        now = time.monotonic() if at is None else at
        # Heartbeats alone renew these timestamps without progress. Keep all
        # other fields, including failure receipts, questions and task detail.
        relevant = dict(snapshot)
        relevant.pop("poll_advice", None)
        relevant["agents"] = {
            name: {key: value for key, value in agent.items()
                   if key not in {"updated_at", "expires_at"}}
            for name, agent in snapshot.get("agents", {}).items()
        }
        digest = hashlib.sha256(json.dumps(
            relevant, sort_keys=True, separators=(",", ":"),
        ).encode()).digest()
        with self._lock:
            # Expire idle rooms as well as enforcing the hard capacity.
            while self._rooms:
                oldest, (_, last_at, _) = next(iter(self._rooms.items()))
                if now - last_at < self.interval:
                    break
                del self._rooms[oldest]
            previous = self._rooms.pop(room_id, None)
            count = 1
            if previous and previous[0] == digest and 0 <= now - previous[1] < self.interval:
                count = min(previous[2] + 1, 4)
            self._rooms[room_id] = (digest, now, count)
            while len(self._rooms) > self.max_rooms:
                self._rooms.popitem(last=False)
        if count != 3 or not snapshot.get("wait_recommended"):
            return None
        return {
            "scope": "server_room",
            "unchanged_reads": count,
            "minimum_interval_seconds": self.interval,
            "message": (
                "This server has returned the same room state three times in rapid "
                "succession (possibly to different callers). Await your registered "
                "notification if available; otherwise wait at least 15 seconds before "
                "checking again. Review new messages and blockers when state changes."
            ),
        }
