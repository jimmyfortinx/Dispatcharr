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

# The response can still be lost or the player can seek locally. These are
# estimates, never acknowledgements. Serialize concurrent GETs across workers
# and keep the high-water mark even while a viewer is replaying old segments.
_RECORD = """
local key = KEYS[1]
if redis.call('HGET', key, 'hls_token') ~= ARGV[1] then return end
local seq, now = tonumber(ARGV[2]), tonumber(ARGV[3])
local prev = tonumber(redis.call('HGET', key, 'hls_high'))
if ARGV[5] == '0' or (prev and seq < prev) then
    local had_run = redis.call('HEXISTS', key, 'hls_run')
    redis.call('HDEL', key, 'hls_until', 'hls_run', 'hls_edge')
    return had_run
end
if prev and seq == prev then return end
local raw = redis.call('GET', KEYS[2])
local state = raw and cjson.decode(raw)
local list = state and state.window
local edge = list and list[#list]
local item = edge and list[#list - (edge.seq - seq)]
local until_at = tonumber(redis.call('HGET', key, 'hls_until')) or 0
local count = tonumber(redis.call('HGET', key, 'hls_run')) or 0
if not prev or seq ~= prev + 1 or until_at <= now then
    count, until_at = 0, now
end
redis.call('HSET', key, 'hls_high', seq)
if not item or item.seq ~= seq or not item.dur or item.dur <= 0 or not state.ts then
    redis.call('HDEL', key, 'hls_until', 'hls_run', 'hls_edge')
    return
end
redis.call('HSET', key, 'hls_run', count + 1,
    'hls_until', math.min(until_at + item.dur, state.ts + tonumber(ARGV[4])),
    'hls_edge', edge.seq - seq)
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
            args=[token, seq, time.time(), HLS_STALE_PLAYLIST_SECONDS, int(available)],
        )
        if reset == 1:
            logger.info(
                "HLS reserve reset after nonsequential or expired request for channel %s",
                channel_id,
            )
    except (RedisError, OSError, TypeError, ValueError):
        # A missing sample creates a gap and resets the next run.
        logger.debug("Could not record HLS segment for channel %s", channel_id)


def minimum_reserve(redis, channel_id):
    """Require recent, contiguous HLS evidence from every active viewer."""
    if redis is None:
        return None
    try:
        clients = redis.smembers(RedisKeys.clients(channel_id))
        if not clients:
            return None
        pipe = redis.pipeline(transaction=False)
        for cid in clients:
            if isinstance(cid, bytes):
                cid = cid.decode()
            pipe.hmget(
                RedisKeys.client_metadata(channel_id, cid),
                "output_format",
                "last_active",
                "hls_run",
                "hls_edge",
                "hls_until",
            )
        rows = pipe.execute()
        now = time.time()
        estimates = []
        for fmt, active, count, behind, until in rows:
            if (
                fmt not in ("hls", b"hls")
                or not count
                or int(count) < 3
                or int(behind) > 2
                or not 0 <= now - float(active) <= 12
            ):
                return None
            seconds = float(until) - now
            if not math.isfinite(seconds) or seconds > HLS_STALE_PLAYLIST_SECONDS:
                return None
            estimates.append(max(0, seconds))
        return min(estimates) if estimates and len(estimates) == len(clients) else None
    except (RedisError, OSError, TypeError, ValueError):
        logger.debug("HLS reserve unavailable for channel %s", channel_id)
        return None
