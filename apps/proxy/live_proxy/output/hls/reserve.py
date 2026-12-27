"""Conservative playback estimates from successful HLS segment requests."""

import logging
import math
import time

from redis.exceptions import RedisError

from ...redis_keys import RedisKeys
from .session import _script

logger = logging.getLogger(__name__)

# The playlist endpoint also enforces this freshness limit. Leave room for
# failover before the next playlist poll would see a stale descriptor.
HLS_STALE_PLAYLIST_SECONDS = 45
NEAR_LIVE_SEGMENTS = 2
MIN_RUN = 3
ACTIVITY_SECONDS = 12
# A burst can publish several segments while an established viewer keeps
# fetching in order. Bound the exception by media time, not segment count.
MAX_CATCHUP_LAG_SECONDS = 30

# The response can still be lost or the player can seek locally. These are
# estimates, never acknowledgements. Serialize concurrent GETs across workers
# and keep the high-water mark even while a viewer is replaying old segments.
_RECORD = """
local key = KEYS[1]
if redis.call('HGET', key, 'hls_token') ~= ARGV[1] then return end
local seq, now = tonumber(ARGV[2]), tonumber(ARGV[3])
local prev = tonumber(redis.call('HGET', key, 'hls_high'))
redis.call('HSET', key, 'hls_requested', seq)
if ARGV[5] == '0' or (prev and seq < prev) then
    local had_run = redis.call('HEXISTS', key, 'hls_run')
    redis.call('HSET', key, 'hls_restart', ARGV[5] == '0' and 'missing' or 'backward')
    redis.call('HDEL', key, 'hls_until', 'hls_run', 'hls_edge', 'hls_near_at', 'hls_lag_s')
    return had_run
end
if prev and seq == prev then
    redis.call('HINCRBY', key, 'hls_duplicates', 1)
    return
end
local raw = redis.call('GET', KEYS[2])
local state = raw and cjson.decode(raw)
local list = state and state.window
local edge = list and list[#list]
local behind = edge and edge.seq - seq
local item = edge and list[#list - behind]
local until_at = tonumber(redis.call('HGET', key, 'hls_until')) or 0
local count = tonumber(redis.call('HGET', key, 'hls_run')) or 0
if not prev or seq ~= prev + 1 or until_at <= now then
    if not prev then
        redis.call('HSET', key, 'hls_restart', 'initial')
    elseif seq ~= prev + 1 then
        redis.call('HSET', key, 'hls_restart', 'gap')
    elseif count > 0 then
        redis.call('HSET', key, 'hls_restart', 'expired')
    end
    count, until_at = 0, now
    redis.call('HDEL', key, 'hls_near_at')
end
redis.call('HSET', key, 'hls_high', seq)
-- Unrequested segments measure lag only. Never credit them as downloaded.
local lag = 0
if item then
    for i = #list - behind, #list do
        local entry = list[i]
        if entry.seq ~= edge.seq - (#list - i) or type(entry.dur) ~= 'number' or entry.dur <= 0 then
            item = nil
            break
        end
        if i > #list - behind then lag = lag + entry.dur end
    end
end
if not item or not state.ts then
    redis.call('HSET', key, 'hls_restart', 'invalid_playlist')
    redis.call('HDEL', key, 'hls_until', 'hls_run', 'hls_edge', 'hls_near_at', 'hls_lag_s')
    return
end
if behind <= tonumber(ARGV[6]) and count + 1 >= tonumber(ARGV[7]) then
    redis.call('HSET', key, 'hls_near_at', now)
end
local last = tonumber(redis.call('HGET', key, 'hls_new_at'))
redis.call('HSET', key, 'hls_run', count + 1,
    'hls_new_at', now, 'hls_interval', last and now - last or '',
    'hls_duration', item.dur,
    'hls_until', math.min(until_at + item.dur, state.ts + tonumber(ARGV[4])),
    'hls_edge', behind, 'hls_lag_s', lag)
if prev and seq > prev + 1 then return 1 end
"""


def record_segment(redis, channel_id, client_id, fmt, token, seq, *, available=True):
    """A missing segment invalidates the estimate without earning any credit."""
    try:
        reset = _script(redis, "hls_reserve", _RECORD)(
            keys=[
                RedisKeys.client_metadata(channel_id, client_id),
                RedisKeys.output_playlist(channel_id, fmt),
            ],
            args=[token, seq, time.time(), HLS_STALE_PLAYLIST_SECONDS, int(available),
                  NEAR_LIVE_SEGMENTS, MIN_RUN],
        )
        if reset == 1:
            logger.info(
                "HLS reserve reset after nonsequential or expired request for channel %s",
                channel_id,
            )
    except (RedisError, OSError, TypeError, ValueError):
        # A missing sample creates a gap and resets the next run.
        logger.debug("Could not record HLS segment for channel %s", channel_id)


_RESERVE_FIELDS = (
    "output_format", "last_active", "hls_run", "hls_edge", "hls_until",
    "hls_new_at", "hls_near_at", "hls_lag_s",
)
_DIAGNOSTIC_FIELDS = (
    "hls_requested", "hls_high", "hls_restart", "hls_duplicates",
    "hls_interval", "hls_duration",
)


def _viewer_reserve(row, now):
    fmt, active, count, behind, until, new_at, near_at, lag = row[:len(_RESERVE_FIELDS)]
    if not fmt:
        return None, "missing_metadata"
    if fmt not in ("hls", b"hls"):
        return None, "non_hls"
    if not count or int(count) < MIN_RUN:
        return None, "short_run"
    if not 0 <= now - float(active) <= ACTIVITY_SECONDS:
        return None, "stale_activity"
    seconds = float(until) - now
    if not math.isfinite(seconds) or seconds > HLS_STALE_PLAYLIST_SECONDS:
        return None, "invalid_reserve"
    if int(behind) > NEAR_LIVE_SEGMENTS:
        if not near_at or not lag or not 0 < float(lag) <= MAX_CATCHUP_LAG_SECONDS:
            return None, "behind_live"
        # Playlist polls and duplicate GETs cannot renew either clock.
        age = now - float(near_at)
        if not 0 <= age < HLS_STALE_PLAYLIST_SECONDS:
            return None, "behind_live"
        if not 0 <= now - float(new_at) <= ACTIVITY_SECONDS:
            return None, "stale_segment"
        return max(0, min(seconds, HLS_STALE_PLAYLIST_SECONDS - age)), "catchup"
    return max(0, seconds), "ok"


def _viewer_diagnostics(row, now):
    # Only numeric fields and known restart reasons can reach the log. Missing
    # diagnostic fields on existing sessions must not affect the estimate.
    (
        _, active, count, behind, until, new_at, near_at, lag,
        requested, high, restart, duplicates, interval, duration,
    ) = row
    if isinstance(restart, bytes):
        restart = restart.decode("ascii", errors="replace")
    if restart not in ("initial", "gap", "expired", "missing", "backward", "invalid_playlist"):
        restart = "-"

    def number(value, convert):
        try:
            return convert(value)
        except (ValueError, TypeError, OverflowError):
            return "-"

    def age(value):
        return round(now - float(value), 3)

    # hls_edge is frozen when a new segment earns credit. Playlist polls
    # and duplicate requests can arrive after the live edge has advanced.
    high = number(high, int)
    behind = number(behind, int)
    return {
        "requested": number(requested, int),
        "high": high,
        "published_at_request": high + behind if "-" not in (high, behind) else "-",
        "behind_at_request": behind,
        "lag_s": number(lag, float),
        "near_age_s": number(near_at, age),
        "run": number(count, int),
        "restart": restart,
        "duplicates": number(duplicates or 0, int),
        "active_age_s": number(active, age),
        "segment_age_s": number(new_at, age),
        "interval_s": number(interval, lambda v: round(float(v), 3)),
        "duration_s": number(duration, float),
        "raw_s": number(until, lambda v: round(float(v) - now, 3)),
    }


def minimum_reserve(redis, channel_id, *, diagnostics=None):
    """Report only the first blocking viewer or the one with the least reserve."""
    fields = _RESERVE_FIELDS
    if diagnostics is not None:
        fields += _DIAGNOSTIC_FIELDS
        diagnostics.update(viewers="-", reason="redis_unavailable")
    if redis is None:
        return None
    try:
        clients = redis.smembers(RedisKeys.clients(channel_id))
        if diagnostics is not None:
            diagnostics.update(viewers=len(clients), reason="no_viewers")
        if not clients:
            return None
        pipe = redis.pipeline(transaction=False)
        for cid in clients:
            if isinstance(cid, bytes):
                cid = cid.decode()
            pipe.hmget(RedisKeys.client_metadata(channel_id, cid), *fields)
        rows = pipe.execute()
        now = time.time()
        if len(rows) != len(clients):
            if diagnostics is not None:
                diagnostics.update(reason="incomplete_read")
            return None
        minimum = None
        for row in rows:
            try:
                seconds, viewer_reason = _viewer_reserve(row, now)
            except (TypeError, ValueError):
                seconds, viewer_reason = None, "invalid_metadata"
            if seconds is None or minimum is None or seconds < minimum:
                minimum, limiting_row, reason = seconds, row, viewer_reason
            if seconds is None:
                break
        if diagnostics is not None:
            diagnostics.update(reason=reason, **_viewer_diagnostics(limiting_row, now))
        return minimum
    except (RedisError, OSError, TypeError, ValueError):
        if diagnostics is not None:
            diagnostics.update(reason="read_error")
        logger.debug("HLS reserve unavailable for channel %s", channel_id)
        return None
