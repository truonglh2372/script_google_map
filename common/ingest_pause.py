#!/usr/bin/env python3
"""Server-driven pause of every crawler write (script_google_map#33, web an_uong_quanh_day#1651).

While the server's `ingest_paused` switch is on, each write (POST/PUT/PATCH/DELETE to /v1/admin/* and /v1/ingest/*) answers

    503  Retry-After: 300  {"error": "ingest_paused", "retry_after": 300}

and the heartbeat answer carries `"paused": true` (+ `"retry_after"`). The crawler then sleeps Retry-After seconds
(default 300, cap 900) and retries THE SAME item: the item is never marked failed, never counted as an error, never
dropped. Other 5xx keep their old handling. A local `STOP_ALL` file still stops the crawler (the fallback for the old
way of pausing) and also ends a pause wait.

The pause is kept in a small state file (`<session dir>/ingest_pause.json`, {"until": <epoch s>}) so the heartbeat of
alt.py and the writes of every safe_run.py / aqd_api process it starts agree. Entering and leaving a pause are logged
once per process, not per request.
"""
import json, os, threading, time

DEFAULT_RETRY_AFTER = 300
MAX_RETRY_AFTER = 900
SLICE_S = 10  # a pause wait wakes this often to look for STOP_ALL


class PauseStopped(RuntimeError):
    """STOP_ALL appeared while waiting for the server to un-pause."""


def _clamp(value):
    """1..900 whole seconds, or None when `value` is not a positive number."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0:
        return None
    return max(1, int(min(value, MAX_RETRY_AFTER)))


def retry_after(headers, body):
    """Seconds to wait: the Retry-After header, else body["retry_after"], else 300; at most 900."""
    header = (headers or {}).get("Retry-After")
    for candidate in (header, (body or {}).get("retry_after") if isinstance(body, dict) else None):
        seconds = _clamp(candidate)
        if seconds:
            return seconds
    return DEFAULT_RETRY_AFTER


def is_paused_response(status, body):
    return status == 503 and isinstance(body, dict) and body.get("error") == "ingest_paused"


class Pause:
    def __init__(self, path, sleep=time.sleep, now=time.time, stop_check=None, log=None):
        self.path, self.sleep, self.now, self.stop_check = path, sleep, now, stop_check
        self.log = log or (lambda msg: print(msg, flush=True))
        self._announced = False
        self._lock = threading.Lock()

    def _until(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return float(json.load(f).get("until") or 0)
        except (OSError, ValueError, AttributeError):
            return 0.0

    def _store(self, until):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"until": until}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def active(self):
        return self._until() > self.now()

    def enter(self, seconds=DEFAULT_RETRY_AFTER):
        """Pause writes for `seconds` (cap 900) from now."""
        seconds = _clamp(seconds) or DEFAULT_RETRY_AFTER
        with self._lock:
            self._store(max(self._until(), self.now() + seconds))
            if not self._announced:
                self._announced = True
                self.log(f"[ingest] server paused writes (ingest_paused); waiting {seconds}s, then retrying the same item")

    def clear(self):
        """The server said it is no longer paused (heartbeat answer)."""
        with self._lock:
            if self._until() > 0:
                self._store(0)

    def wait(self):
        """Block while paused; returns at once when not paused. Raises PauseStopped on STOP_ALL."""
        while True:
            remaining = self._until() - self.now()
            if remaining <= 0:
                break
            if self.stop_check and self.stop_check():
                raise PauseStopped("STOP_ALL while the server has paused writes")
            self.sleep(min(remaining, SLICE_S))
        with self._lock:
            if self._announced:
                self._announced = False
                self.log("[ingest] server resumed writes; continuing")


def default_pause(log=None):
    """The process-wide pause of this install: <AQD_SESSION_DIR or <AQD_ROOT>/.aqd_session>/ingest_pause.json, and a
    <AQD_ROOT>/STOP_ALL file ends a wait."""
    root = os.environ.get("AQD_ROOT", "C:/aqd").replace("\\", "/")
    session = os.environ.get("AQD_SESSION_DIR", root + "/.aqd_session")
    return Pause(os.path.join(session, "ingest_pause.json"), stop_check=lambda: os.path.exists(root + "/STOP_ALL"), log=log)
