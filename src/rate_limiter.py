"""
Rate limiter for Instagram MCP tools.

Why this exists: Instagram's anti-abuse system flags accounts on action
velocity (DMs, likes, follows). Even legitimate agent use can trigger
"action blocks" or permanent bans. This module enforces hard caps well
below Instagram's documented thresholds plus jitter to mimic human pacing.

State persists across server restarts to ~/.instagram-mcp-rate-limits.json
so a relaunch does not reset the daily budget. Reserving a slot is serialised
by ~/.instagram-mcp-rate-limits.json.lock across both threads and processes,
since the HTTP transport lets several callers share one server.

Per-category defaults (conservative; Instagram's real limits are higher):

  category       per_minute  per_5_minutes  per_10_minutes  per_hour  per_day  jitter
  dm_send             2            -               -            20       80    1.5-4.0s
  like                6            -               -            30      200    0.5-2.0s
  search             30            -               -           200     1000    0.0-0.5s
  lookup             30            -               -           300     2000    0.0-0.5s
  modify             10            -               -           100      500    0.0-0.5s
  login               4            -               -            10       20    0.0-0.5s
  feed_publish        -            -               1             -        4    1.0-3.0s
  story_publish       -            1               -             -       10    1.0-3.0s

Override any cap via env var, e.g.:
  IG_RATE_LIMIT_DM_SEND_PER_DAY=40
  IG_RATE_LIMIT_LIKE_PER_HOUR=15
  IG_RATE_LIMIT_FEED_PUBLISH_PER_10_MINUTES=1
  IG_RATE_LIMIT_STORY_PUBLISH_PER_5_MINUTES=1

Only the windows a category lists are enforced for it, and only those can be
overridden.

If the state file cannot be written, calls are blocked rather than run
uncounted: the in-memory mirror only knows what this process spent, so any
other process on the same file would reserve from stale counts. Set
IG_RATE_LIMIT_MEMORY_FALLBACK=1 to keep serving from memory instead — safe
only when a single process owns the file.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import random
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple

try:  # POSIX only; the in-process lock still applies without it.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_STATE_PATH = Path.home() / ".instagram-mcp-rate-limits.json"
_LOCK_PATH = _STATE_PATH.with_name(_STATE_PATH.name + ".lock")
_THREAD_LOCK = threading.Lock()

# Mirror of the state, and whether the file is currently writable. Together they
# keep the caps enforced when the volume is not writable, instead of failing open.
_MEMORY_STATE: Dict[str, List[float]] = {}
_PERSISTENCE_OK = True

# What to do when the state cannot be written. The mirror only covers this
# process, so if anything else shares _STATE_PATH — a second container on the
# same volume, auth.py beside the server — every process enforces its own copy
# of the cap and the account sees N times the intended budget. Blocking is the
# safe default: this module exists to keep the account from being flagged, and
# an unwritable state file also means sign-in cannot persist, so the deployment
# needs fixing either way. Operators who know they run exactly one process can
# trade that back for availability.
_MEMORY_FALLBACK_VAR = "IG_RATE_LIMIT_MEMORY_FALLBACK"

DEFAULTS: Dict[str, Dict[str, Any]] = {
    "dm_send": {"per_minute": 2,  "per_hour": 20,  "per_day": 80,   "jitter": (1.5, 4.0)},
    "like":    {"per_minute": 6,  "per_hour": 30,  "per_day": 200,  "jitter": (0.5, 2.0)},
    "search":  {"per_minute": 30, "per_hour": 200, "per_day": 1000, "jitter": (0.0, 0.5)},
    "lookup":  {"per_minute": 30, "per_hour": 300, "per_day": 2000, "jitter": (0.0, 0.5)},
    "modify":  {"per_minute": 10, "per_hour": 100, "per_day": 500,  "jitter": (0.0, 0.5)},
    # Sign-in is the most ban-prone action, so the hour/day caps stay tight. The
    # per-minute cap has to leave room for a person mistyping a 2FA code, though:
    # codes expire in ~30s, so anything stricter would expire the replacement
    # code while the caller waits and make the flow impossible to complete.
    "login":   {"per_minute": 4,  "per_hour": 10,  "per_day": 20,   "jitter": (0.0, 0.5)},
    # Publishing to the feed is the action most likely to trip a checkpoint, so
    # it is paced like a person posting by hand, not like a burst of DMs.
    "feed_publish": {"per_10_minutes": 1, "per_day": 4, "jitter": (1.0, 3.0)},
    # Stories are lighter-weight posts than the feed, so they get a budget of
    # their own: a few more a day, still never back to back.
    "story_publish": {"per_5_minutes": 1, "per_day": 10, "jitter": (1.0, 3.0)},
}

# Window name -> length in seconds, shortest first so a blocked call reports the
# window that frees up soonest when several are full. per_day must stay the
# longest: state older than it is pruned.
WINDOWS: Dict[str, int] = {
    "per_minute": 60,
    "per_5_minutes": 300,
    "per_10_minutes": 600,
    "per_hour": 3600,
    "per_day": 86400,
}


def _env_override(category: str, key: str, default: int) -> int:
    var = f"IG_RATE_LIMIT_{category.upper()}_{key.upper()}"
    raw = os.environ.get(var)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value <= 0:
            return default
        return value
    except ValueError:
        return default


def _memory_fallback_allowed() -> bool:
    """Whether an unpersisted reservation may still run. Read per call so the
    setting can be flipped without a restart."""
    return os.environ.get(_MEMORY_FALLBACK_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def _get_limits(category: str) -> Dict[str, Any]:
    d = DEFAULTS[category]
    limits: Dict[str, Any] = {
        window: _env_override(category, window, d[window]) for window in WINDOWS if window in d
    }
    limits["jitter"] = d["jitter"]
    return limits


def _caps(limits: Dict[str, Any]) -> Dict[str, int]:
    return {k: v for k, v in limits.items() if k in WINDOWS}


@contextmanager
def _state_lock() -> Iterator[None]:
    """Serialise the read-modify-write of the state file.

    Two layers, because there are two ways to race. FastMCP dispatches sync
    tools onto a thread pool, so one process can be inside here twice at once;
    and several processes can share one state file (a mounted volume, or
    auth.py running alongside the server). Unserialised, two callers read the
    same counts, both append, and the second write erases the first
    reservation — under-counting the very budget this module exists to enforce.

    A dedicated lock file is used rather than the state file itself, because
    _save_state replaces the state file's inode and would drop the lock with it.
    """
    with _THREAD_LOCK:
        if fcntl is None:
            yield
            return
        try:
            fd = os.open(_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not open the rate-limit lock file (%s); falling back to the "
                "in-process lock, which does not serialise other processes.", exc
            )
            yield
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:
                # Some filesystems (certain NFS mounts) refuse locks. Degrade to
                # the in-process lock rather than failing the caller's tool call:
                # one process still serialises correctly, which is the common case.
                logger.warning(
                    "Could not take the rate-limit file lock (%s); serialising within "
                    "this process only.", exc
                )
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                os.close(fd)


def _load_state() -> Dict[str, List[float]]:
    if not _PERSISTENCE_OK:
        # The file is unwritable, so it is stale by definition. Reading it would
        # hand back budget that was already spent, letting every call past the
        # cap — the module would look like it was working while enforcing
        # nothing. The in-memory copy is authoritative until writes recover.
        return {k: list(v) for k, v in _MEMORY_STATE.items()}
    if not _STATE_PATH.exists():
        return {}
    try:
        data = json.loads(_STATE_PATH.read_text())
        return {k: [float(t) for t in v] for k, v in data.items() if isinstance(v, list)}
    except Exception as exc:
        logger.warning("Could not load rate-limit state, starting fresh: %s", exc)
        return {}


def _remember(state: Dict[str, List[float]]) -> None:
    """Point the in-memory mirror at `state`, so _load_state can fall back to it."""
    _MEMORY_STATE.clear()
    _MEMORY_STATE.update({k: list(v) for k, v in state.items()})


def _save_state(state: Dict[str, List[float]]) -> bool:
    """Persist the reservation. Returns whether it reached disk.

    Write-then-rename: a crash partway through a plain write would leave
    unparseable JSON, and _load_state treats that as "start fresh" — silently
    handing back a full day's budget. os.replace is atomic on POSIX.

    The in-memory mirror is kept current either way, so the caps still hold
    within this process. Callers must act on the return value, though: the
    mirror says nothing about what other processes sharing _STATE_PATH have
    already spent.
    """
    global _PERSISTENCE_OK
    _remember(state)

    tmp = _STATE_PATH.with_name(f"{_STATE_PATH.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(state))
        os.replace(tmp, _STATE_PATH)
        _PERSISTENCE_OK = True
        return True
    except Exception as exc:
        if _PERSISTENCE_OK:  # log the transition once, not on every call
            logger.error(
                "Cannot persist rate-limit state to %s (%s) — fix write access to that "
                "path. Rate-limited calls are blocked until it recovers; set %s=1 to "
                "keep serving from the in-memory counts instead (only safe when this "
                "is the sole process using that file).",
                _STATE_PATH, exc, _MEMORY_FALLBACK_VAR,
            )
        _PERSISTENCE_OK = False
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def _prune(timestamps: List[float], now: float, window_s: int) -> List[float]:
    cutoff = now - window_s
    return [t for t in timestamps if t >= cutoff]


def _fmt_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def _check_budget(
    category: str,
    limits: Dict[str, Any],
    state: Dict[str, List[float]],
) -> Tuple[bool, str, int, Dict[str, int]]:
    """Returns (ok, reason_if_blocked, retry_after_seconds, current_counts)."""
    now = time.time()
    pruned_day = _prune(state.get(category, []), now, WINDOWS["per_day"])
    state[category] = pruned_day

    windows = [(name, s) for name, s in WINDOWS.items() if name in limits]
    counts: Dict[str, int] = {}
    for window_name, window_s in windows:
        in_window = _prune(pruned_day, now, window_s)
        counts[window_name] = len(in_window)

    for window_name, window_s in windows:
        in_window = _prune(pruned_day, now, window_s)
        limit = limits[window_name]
        if len(in_window) >= limit:
            oldest = min(in_window)
            retry_after = int((oldest + window_s) - now) + 1
            label = window_name.replace("per_", "").replace("_", " ")
            return (
                False,
                f"{category} hit {limit}/{label} cap (currently {len(in_window)}). Retry in {_fmt_duration(retry_after)}.",
                retry_after,
                counts,
            )
    return (True, "", 0, counts)


def rate_limited(category: str) -> Callable[[Callable[..., Dict[str, Any]]], Callable[..., Dict[str, Any]]]:
    """Decorator: enforce per-category limits and apply jitter before the call.

    Returns a structured error dict to the MCP client when blocked instead of
    raising, so the agent can surface "try again in 4h 12m" to the user
    instead of failing opaquely.
    """
    if category not in DEFAULTS:
        raise ValueError(f"Unknown rate-limit category: {category}")

    def decorator(func: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            limits = _get_limits(category)
            # Checking the budget and consuming a slot has to be one atomic
            # step, or two callers both pass a check that only had room for one.
            unpersisted = False
            with _state_lock():
                state = _load_state()
                ok, reason, retry_after, current = _check_budget(category, limits, state)
                if ok:
                    reserved_at = time.time()
                    state.setdefault(category, []).append(reserved_at)
                    if not _save_state(state) and not _memory_fallback_allowed():
                        # The slot was never durably taken, and the call is about
                        # to be refused, so give it back — otherwise a broken
                        # volume burns the whole day's budget on calls that never
                        # ran. The next call retries the write and recovers on
                        # its own once the path is writable again.
                        state[category].remove(reserved_at)
                        _remember(state)
                        ok = False
                        unpersisted = True
            if unpersisted:
                logger.warning("Blocked %s: rate-limit state is not persistable", func.__name__)
                return {
                    "success": False,
                    "rate_limited": True,
                    "category": category,
                    "message": (
                        f"Blocked: the rate-limit counters at {_STATE_PATH} could not be "
                        "saved, so this call cannot be counted against the cap. Any other "
                        "process sharing that file would reserve from stale counts and "
                        "push the account past its budget. Restore write access to that "
                        f"path, or set {_MEMORY_FALLBACK_VAR}=1 to enforce the caps in "
                        "memory only — safe when this is the only process using it, but "
                        "the budget then resets on restart."
                    ),
                    "retry_after_seconds": 0,
                    "limits": _caps(limits),
                    "current": current,
                }
            if not ok:
                logger.warning("Rate limit blocked %s: %s", func.__name__, reason)
                retry_at = datetime.fromtimestamp(time.time() + retry_after, timezone.utc)
                retry_at_iso = retry_at.isoformat(timespec="seconds")
                return {
                    "success": False,
                    "rate_limited": True,
                    "category": category,
                    "message": (
                        "Rate limit hit to protect this Instagram account from being "
                        f"flagged for automation: {reason} Next allowed at {retry_at_iso}."
                    ),
                    "retry_after_seconds": retry_after,
                    "retry_at": retry_at_iso,
                    "limits": _caps(limits),
                    "current": current,
                }
            # Jitter sleeps outside the lock: a 4-second dm_send pause held
            # under it would serialise every other tool in the server.
            lo, hi = limits["jitter"]
            if hi > 0:
                time.sleep(random.uniform(lo, hi))
            return func(*args, **kwargs)
        return wrapper
    return decorator
