"""Relay profile: one upstream connection per viewer, passed through as received.

Dispatcharr opens the provider connection itself, so the bytes leave through
its network (and its VPN), then hands them to the player unchanged. There is no
shared buffer, no pacing and no keepalive: the player sees the provider's own
burst and does its own buffering, like in Redirect mode.

Dispatcharr still watches the bytes on the way:

- no byte from upstream for ``RELAY_NO_DATA_SECONDS``: dead
- bytes arrive but the MPEG-TS clock (PCR) stops for ``RELAY_CLOCK_FROZEN_SECONDS``: dead
- media time grows slower than wall time over ``RELAY_SLOW_WINDOW_SECONDS``: logged only

A dead stream closes the player's connection. The player reconnects by itself,
and the dead stream is tried last for ``RELAY_DEAD_STREAM_TTL`` seconds, so the
reconnect lands on the channel's next stream when there is one.

When the provider ends the connection itself (end of body or a reset), the
player's connection stays open: Dispatcharr reopens the same stream with a fresh
link, or the next one, within ``RELAY_RECONNECT_BUDGET_SECONDS``. Players often
give up after a few ends of stream in a row, so they must not see these. A stream
that keeps closing after short sessions is marked dead and the next one is used.
"""

import inspect
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ReadTimeoutError

from apps.m3u.connection_pool import release_profile_slot, reserve_profile_slot
from apps.m3u.models import M3UAccount

from .config_helper import ConfigHelper
from .utils import get_logger

logger = get_logger()

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
PCR_HZ = 90000
PCR_WRAP = 1 << 33
# A forward PCR jump larger than this is a discontinuity, not playback.
PCR_MAX_STEP_SECONDS = 10

CLIENT_KEY_PREFIX = "relay:client:"
CLIENT_KEY_TTL = 30
HEARTBEAT_SECONDS = 2.0
STOP_KEY_TTL = 60

DEAD_NO_DATA = "no_data"
DEAD_CLOCK_FROZEN = "clock_frozen"

HLS_CONTENT_TYPES = ("mpegurl",)


def client_key(client_id):
    return f"{CLIENT_KEY_PREFIX}{client_id}"


def stop_key(client_id):
    return f"relay:stop:{client_id}"


def dead_stream_key(stream_id):
    return f"relay:dead_stream:{stream_id}"


def request_stop(redis_client, client_id):
    """Ask a relay connection to end (user stream limits, Stats page)."""
    redis_client.set(stop_key(client_id), "1", ex=STOP_KEY_TTL)


def is_relay_client(redis_client, client_id):
    return bool(client_id) and bool(redis_client.exists(client_key(client_id)))


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


_STATS_FIELDS = (
    "channel_id", "stream_id", "m3u_profile_id", "connected_at",
    "ip_address", "user_agent", "user_id", "bytes",
)


def _relay_clients(redis_client):
    """(client_id, fields) for every registered relay viewer."""
    for key in redis_client.scan_iter(match=f"{CLIENT_KEY_PREFIX}*", count=1000):
        key = _text(key)
        fields = redis_client.hmget(key, *_STATS_FIELDS)
        yield key[len(CLIENT_KEY_PREFIX):], dict(zip(_STATS_FIELDS, map(_text, fields)))


def stop_channel_clients(redis_client, channel_id):
    """Ask every relay viewer of a channel to end. Returns how many were asked."""
    asked = 0
    for client_id, fields in _relay_clients(redis_client):
        if fields["channel_id"] == str(channel_id):
            request_stop(redis_client, client_id)
            asked += 1
    return asked


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_relay_profile_id = None


def relay_profile_id():
    global _relay_profile_id
    if _relay_profile_id is None:
        from core.models import RELAY_PROFILE_NAME, StreamProfile

        _relay_profile_id = (
            StreamProfile.objects.filter(locked=True, name=RELAY_PROFILE_NAME)
            .values_list("id", flat=True)
            .first()
        )
    return _relay_profile_id


def relay_channel_stats(redis_client, now: Callable[[], float] = time.time):
    """Stats page entries for relay viewers, one per channel, live-proxy shaped."""
    groups = {}
    for client_id, fields in _relay_clients(redis_client):
        channel_id = fields["channel_id"]
        if not channel_id:
            continue
        groups.setdefault(channel_id, []).append((client_id, fields))

    try:
        profile_id = relay_profile_id()
    except Exception as e:
        logger.debug(f"Relay profile lookup failed: {e}")
        profile_id = None

    current = now()
    entries = []
    for channel_id, members in groups.items():
        clients = []
        for client_id, fields in members:
            client = {
                "client_id": client_id,
                "user_agent": fields["user_agent"] or None,
                "output_format": "mpegts",
                "output_profile_id": None,
                "relay": True,
            }
            if fields["ip_address"]:
                client["ip_address"] = fields["ip_address"]
            connected_at = _to_float(fields["connected_at"])
            if connected_at:
                client["connected_at"] = connected_at
            if fields["user_id"]:
                client["user_id"] = fields["user_id"]
            clients.append((client, fields))
        clients.sort(key=lambda item: item[0].get("connected_at") or 0)

        started_at = clients[0][0].get("connected_at")
        newest = clients[-1][1]
        uptime = current - started_at if started_at else 0
        total_bytes = sum(_to_int(fields["bytes"]) or 0 for _, fields in clients)
        entry = {
            "channel_id": channel_id,
            "state": "active",
            "url": "",
            "stream_profile": str(profile_id) if profile_id else "",
            "owner": None,
            "buffer_index": 0,
            "client_count": len(clients),
            "uptime": uptime,
            "started_at": started_at,
            "total_bytes": total_bytes,
            "clients": [client for client, _ in clients],
            "relay": True,
        }
        for key, value in (
            ("stream_id", newest["stream_id"]),
            ("m3u_profile_id", newest["m3u_profile_id"]),
        ):
            value = _to_int(value)
            if value is not None:
                entry[key] = value
        if uptime > 0:
            kbps = total_bytes * 8 / uptime / 1000
            entry["avg_bitrate_kbps"] = kbps
            entry["avg_bitrate"] = (
                f"{kbps / 1000:.2f} Mbps" if kbps > 1000 else f"{kbps:.2f} Kbps"
            )
        entries.append(entry)
    return entries


def merge_relay_stats(live_channels, relay_entries):
    """Add relay entries to the live list; a channel in both gets one card."""
    by_id = {entry.get("channel_id"): entry for entry in live_channels}
    for relay_entry in relay_entries:
        live = by_id.get(relay_entry["channel_id"])
        if live is None:
            live_channels.append(relay_entry)
            continue
        live["clients"] = list(live.get("clients") or []) + relay_entry["clients"]
        live["client_count"] = (live.get("client_count") or 0) + relay_entry["client_count"]
    return live_channels


# --- MPEG-TS clock -----------------------------------------------------------


def read_pcr(packet, offset=0):
    """33-bit PCR base of the TS packet at ``offset``, or None when it has none."""
    if packet[offset] != TS_SYNC_BYTE:
        return None
    if not (packet[offset + 3] & 0x20):  # no adaptation field
        return None
    if packet[offset + 4] < 7:  # adaptation field too short for a PCR
        return None
    if not (packet[offset + 5] & 0x10):  # PCR flag
        return None
    b = packet[offset + 6:offset + 11]
    return (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)


def find_ts_alignment(data):
    """Offset of the first packet whose next two packets also start with 0x47."""
    last = len(data) - 2 * TS_PACKET_SIZE
    for i in range(0, min(TS_PACKET_SIZE, max(0, last))):
        if (
            data[i] == TS_SYNC_BYTE
            and data[i + TS_PACKET_SIZE] == TS_SYNC_BYTE
            and data[i + 2 * TS_PACKET_SIZE] == TS_SYNC_BYTE
        ):
            return i
    return -1


def find_first_pcr(data):
    """First PCR in ``data``. Returns (is_ts, pcr); pcr is None when none is found."""
    start = find_ts_alignment(data)
    if start < 0:
        return False, None
    for offset in range(start, len(data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if data[offset] != TS_SYNC_BYTE:
            # Lost alignment inside the read: try again from here.
            rest = find_ts_alignment(data[offset:])
            if rest < 0:
                return True, None
            return True, find_first_pcr(data[offset + rest:])[1]
        pcr = read_pcr(data, offset)
        if pcr is not None:
            return True, pcr
    return True, None


class RelayHealthMonitor:
    """Watch a pass-through TS stream. Never changes the bytes.

    ``feed`` returns a dead reason, or None. It samples the clock at most every
    ``sample_interval`` seconds, so the cost stays a few packet reads a second.
    A slow stream is reported through ``slow_event`` (logged, not fatal).
    """

    def __init__(
        self,
        clock_frozen_seconds,
        slow_window_seconds,
        slow_ratio,
        sample_interval=0.5,
        now: Callable[[], float] = time.monotonic,
    ):
        self.clock_frozen_seconds = clock_frozen_seconds
        self.slow_window_seconds = slow_window_seconds
        self.slow_ratio = slow_ratio
        self.sample_interval = sample_interval
        self._now = now

        self.bytes = 0
        self.upstream_wait = 0.0
        self.client_wait = 0.0
        self.is_ts = None
        self.media_seconds = 0.0
        self.discontinuities = 0
        self.slow_event = None

        self._last_sample = None
        self._last_pcr = None
        self._last_advance = None
        self._samples_since_advance = 0
        self._window = deque()
        self._last_slow_report = None

    def feed(self, data, upstream_wait=0.0, client_wait=0.0):
        self.bytes += len(data)
        self.upstream_wait += upstream_wait
        self.client_wait += client_wait
        now = self._now()
        if self._last_sample is not None and now - self._last_sample < self.sample_interval:
            return None
        self._last_sample = now

        is_ts, pcr = find_first_pcr(data)
        if self.is_ts is None and len(data) >= 3 * TS_PACKET_SIZE:
            self.is_ts = is_ts
        if not self.is_ts:
            return None

        if pcr is None:
            # TS bytes without any clock (for example only null packets).
            return self._check_frozen(now)

        if self._last_pcr is None:
            self._reset_clock(pcr, now)
            return None

        step = (pcr - self._last_pcr) % PCR_WRAP
        if step == 0:
            return self._check_frozen(now)
        if step > PCR_MAX_STEP_SECONDS * PCR_HZ:
            # Backward (wrapped) or very large jump: a new timeline.
            self.discontinuities += 1
            self._reset_clock(pcr, now)
            return None

        self.media_seconds += step / PCR_HZ
        self._last_pcr = pcr
        self._last_advance = now
        self._samples_since_advance = 0
        self._track_speed(now)
        return None

    def new_upstream(self):
        """Forget the clock: the next bytes come from a new provider connection."""
        self._last_sample = None
        self._last_pcr = None
        self._last_advance = None
        self._samples_since_advance = 0
        self._window.clear()

    def _reset_clock(self, pcr, now):
        self._last_pcr = pcr
        self._last_advance = now
        self._samples_since_advance = 0
        self._window.clear()
        self._window.append((now, self.media_seconds, self.upstream_wait, self.client_wait))

    def _check_frozen(self, now):
        if self._last_advance is None:
            # Never saw a clock: start counting from the first TS bytes.
            self._last_advance = now
            return None
        self._samples_since_advance += 1
        # A player that pauses reading makes few samples: need several.
        if (
            now - self._last_advance >= self.clock_frozen_seconds
            and self._samples_since_advance >= 3
        ):
            return DEAD_CLOCK_FROZEN
        return None

    def _track_speed(self, now):
        self._window.append((now, self.media_seconds, self.upstream_wait, self.client_wait))
        while len(self._window) > 2 and now - self._window[1][0] >= self.slow_window_seconds:
            self._window.popleft()
        start, media, upstream, client = self._window[0]
        wall = now - start
        if wall < self.slow_window_seconds:
            return
        ratio = (self.media_seconds - media) / wall
        if ratio >= self.slow_ratio:
            return
        if (
            self._last_slow_report is not None
            and now - self._last_slow_report < self.slow_window_seconds
        ):
            return
        self._last_slow_report = now
        self.slow_event = {
            "ratio": ratio,
            "window": wall,
            "upstream_wait": self.upstream_wait - upstream,
            "client_wait": self.client_wait - client,
        }


# --- stream selection ----------------------------------------------------------


@dataclass
class RelayUpstream:
    stream_id: int
    profile_id: int
    url: str
    response: requests.Response
    session: requests.Session
    content_type: str


class RelayFallbackToProxy(Exception):
    """The upstream is not a plain byte stream (HLS): use the regular proxy."""


class RelayUnavailable(Exception):
    def __init__(self, message, capacity=False):
        super().__init__(message)
        self.capacity = capacity


def _active_profiles(m3u_account, allowed_m3u_profiles):
    if allowed_m3u_profiles is not None:
        return list(allowed_m3u_profiles.get(m3u_account.id, []))
    profiles = list(m3u_account.profiles.filter(is_active=True))
    default = [p for p in profiles if p.is_default]
    if not default:
        return []
    return default + [p for p in profiles if not p.is_default]


def ordered_candidates(channel, redis_client, allowed_m3u_profiles=None,
                       prefer_stream_id=None):
    """Channel streams in order, the ones marked dead moved to the end.

    ``prefer_stream_id`` goes first when it is not marked dead.
    """
    alive, dead = [], []
    streams = channel.streams.select_related("m3u_account").order_by("channelstream__order")
    for stream in streams:
        account = stream.m3u_account
        if not account or not account.is_active:
            continue
        profiles = _active_profiles(account, allowed_m3u_profiles)
        if not profiles:
            continue
        target = dead if redis_client.exists(dead_stream_key(stream.id)) else alive
        target.append((stream, profiles))
    if prefer_stream_id is not None:
        alive.sort(key=lambda item: item[0].id != prefer_stream_id)
    return alive + dead


def _resolve_url(stream, profile):
    """(url, headers) for one stream through one M3U profile."""
    from .url_utils import (
        _resolve_live_stream_context,
        _resolve_live_stream_url,
        transform_url,
    )

    context = _resolve_live_stream_context(stream, allow_malformed_link=True)
    account = profile.m3u_account
    if account.account_type == M3UAccount.Types.STALKER:
        url = transform_url(context["url"], profile.search_pattern, profile.replace_pattern)
    else:
        url = _resolve_live_stream_url(stream, account, profile)
    if not url:
        raise ValueError("credential transform did not match")

    headers = dict(context.get("input_headers") or {})
    user_agent = context.get("user_agent") or account.get_user_agent_string()
    if user_agent:
        headers["User-Agent"] = user_agent
    return url, headers


def _is_hls(url, content_type):
    path = urlsplit(url).path.lower()
    return path.endswith(".m3u8") or any(t in content_type for t in HLS_CONTENT_TYPES)


def _open_upstream(url, headers):
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=0, pool_connections=1, pool_maxsize=1)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    try:
        response = session.get(
            url,
            headers=headers,
            stream=True,
            timeout=(
                ConfigHelper.get("RELAY_CONNECT_TIMEOUT", 5),
                ConfigHelper.get("RELAY_NO_DATA_SECONDS", 10),
            ),
        )
    except Exception:
        session.close()
        raise
    return session, response


def mark_dead(redis_client, stream_id, reason, client_id):
    ttl = ConfigHelper.get("RELAY_DEAD_STREAM_TTL", 120)
    try:
        redis_client.set(dead_stream_key(stream_id), reason, ex=ttl)
    except Exception as e:
        logger.debug(f"[{client_id}] Could not mark stream {stream_id} dead: {e}")


def open_relay_upstream(channel, client_id, redis_client, allowed_m3u_profiles=None,
                        now: Callable[[], float] = time.monotonic,
                        prefer_stream_id=None, reconnect=False):
    """Reserve a provider slot and open the first stream that answers 200.

    Raises RelayUnavailable when nothing opens, RelayFallbackToProxy when the
    first working stream is HLS. The returned upstream owns one profile slot.

    ``reconnect`` is for a player that is already receiving bytes: it uses the
    reconnect budget and skips HLS streams, which cannot be passed through.
    """
    if reconnect:
        budget = ConfigHelper.get("RELAY_RECONNECT_BUDGET_SECONDS", 15)
    else:
        budget = ConfigHelper.get("RELAY_START_BUDGET_SECONDS", 20)
    started = now()
    capacity_full = False
    last_error = None

    candidates = ordered_candidates(
        channel, redis_client, allowed_m3u_profiles, prefer_stream_id=prefer_stream_id
    )
    for stream, profiles in candidates:
        if now() - started >= budget:
            logger.warning(f"[{client_id}] Relay start budget spent for channel {channel.uuid}")
            break
        profile = None
        for candidate in profiles:
            reserved, _count, _reason = reserve_profile_slot(candidate, redis_client)
            if reserved:
                profile = candidate
                break
            capacity_full = True
        if profile is None:
            continue

        session = None
        try:
            url, headers = _resolve_url(stream, profile)
            session, response = _open_upstream(url, headers)
            if response.status_code != 200:
                status = response.status_code
                response.close()
                session.close()
                raise RuntimeError(f"HTTP {status}")
            content_type = (response.headers.get("Content-Type") or "").lower()
            if _is_hls(response.url or url, content_type):
                response.close()
                session.close()
                release_profile_slot(profile.id, redis_client)
                if reconnect:
                    logger.info(f"[{client_id}] Relay: stream {stream.id} is HLS, skipped")
                    continue
                logger.info(
                    f"[{client_id}] Relay: stream {stream.id} is HLS, using the regular proxy"
                )
                raise RelayFallbackToProxy()
        except RelayFallbackToProxy:
            raise
        except Exception as e:
            release_profile_slot(profile.id, redis_client)
            last_error = f"stream {stream.id}: {type(e).__name__}"
            logger.warning(
                f"[{client_id}] Relay could not open stream {stream.id} "
                f"(profile {profile.id}): {e}; trying the next stream"
            )
            mark_dead(redis_client, stream.id, "open_failed", client_id)
            continue

        logger.info(
            f"[{client_id}] Relay opened stream {stream.id} (profile {profile.id}) "
            f"for channel {channel.uuid}"
        )
        return RelayUpstream(
            stream_id=stream.id,
            profile_id=profile.id,
            url=url,
            response=response,
            session=session,
            content_type=content_type,
        )

    if capacity_full and last_error is None:
        raise RelayUnavailable(
            "All active M3U profiles have reached maximum connection limits", capacity=True
        )
    raise RelayUnavailable("No stream could be opened for this channel")


# --- pass-through -------------------------------------------------------------


def is_read_timeout(error):
    """True when ``iter_content`` gave up waiting for bytes (not a reset)."""
    if isinstance(error, requests.exceptions.Timeout):
        return True
    return any(isinstance(arg, ReadTimeoutError) for arg in getattr(error, "args", ()))


def _register(redis_client, client_id, channel_id, upstream, user, client_ip, user_agent):
    key = client_key(client_id)
    mapping = {
        "channel_id": str(channel_id),
        "stream_id": str(upstream.stream_id),
        "m3u_profile_id": str(upstream.profile_id),
        "connected_at": str(time.time()),
        "ip_address": client_ip or "",
        "user_agent": user_agent or "",
        "user_id": str(user.id) if user is not None and getattr(user, "id", None) else "",
    }
    pipe = redis_client.pipeline()
    pipe.hset(key, mapping=mapping)
    pipe.expire(key, CLIENT_KEY_TTL)
    pipe.execute()


def _update_registration(redis_client, client_id, upstream):
    try:
        redis_client.hset(
            client_key(client_id),
            mapping={
                "stream_id": str(upstream.stream_id),
                "m3u_profile_id": str(upstream.profile_id),
            },
        )
    except Exception as e:
        logger.debug(f"[{client_id}] Relay could not update registration: {e}")


def _chunks(upstream):
    return upstream.response.iter_content(
        chunk_size=ConfigHelper.get("RELAY_READ_SIZE", 64 * 1024)
    )


def relay_generator(upstream, client_id, channel_id, redis_client, user=None,
                    client_ip=None, user_agent=None, reopen=None,
                    now: Callable[[], float] = time.monotonic):
    """Yield upstream bytes unchanged until the player leaves or the stream dies.

    ``reopen(prefer_stream_id)`` opens a new upstream after the provider ended
    the connection; without it, that end also ends the player's connection.
    """
    monitor = RelayHealthMonitor(
        clock_frozen_seconds=ConfigHelper.get("RELAY_CLOCK_FROZEN_SECONDS", 15),
        slow_window_seconds=ConfigHelper.get("RELAY_SLOW_WINDOW_SECONDS", 30),
        slow_ratio=ConfigHelper.get("RELAY_SLOW_RATIO", 0.9),
        now=now,
    )
    short_session_seconds = ConfigHelper.get("RELAY_SHORT_SESSION_SECONDS", 10)
    max_short_sessions = ConfigHelper.get("RELAY_MAX_SHORT_SESSIONS", 3)
    started = now()
    end_reason = "client_closed"
    dead_reason = None
    reconnects = 0
    short_sessions = 0
    try:
        _register(redis_client, client_id, channel_id, upstream, user, client_ip, user_agent)
        last_heartbeat = now()
        session_started = now()
        chunks = _chunks(upstream)
        while True:
            t0 = now()
            upstream_end = None
            try:
                chunk = next(chunks)
            except StopIteration:
                upstream_end = "upstream_closed"
            except requests.exceptions.RequestException as e:
                if is_read_timeout(e):
                    # The read timeout is RELAY_NO_DATA_SECONDS.
                    dead_reason = DEAD_NO_DATA
                    end_reason = DEAD_NO_DATA
                    break
                upstream_end = f"upstream_error ({type(e).__name__})"

            if upstream_end:
                # The provider ended this connection: reopen, keep the player.
                end_reason = upstream_end
                if reopen is None:
                    break
                session_length = t0 - session_started
                if session_length < short_session_seconds:
                    short_sessions += 1
                else:
                    short_sessions = 0
                previous = upstream
                prefer = previous.stream_id
                if short_sessions >= max_short_sessions:
                    logger.warning(
                        f"[{client_id}] Relay stream {previous.stream_id} closed "
                        f"{short_sessions} times in under {short_session_seconds}s; "
                        f"moving to the next stream"
                    )
                    mark_dead(redis_client, previous.stream_id, "keeps_closing", client_id)
                    short_sessions = 0
                    prefer = None
                upstream = None
                close_upstream(previous, client_id, redis_client, forget_client=False)
                try:
                    upstream = reopen(prefer)
                except (RelayUnavailable, RelayFallbackToProxy) as e:
                    end_reason = f"{upstream_end}, reconnect failed"
                    logger.warning(
                        f"[{client_id}] Relay could not reconnect on channel {channel_id} "
                        f"after {upstream_end}: {e}"
                    )
                    break
                reconnects += 1
                logger.info(
                    f"[{client_id}] Relay reconnected on channel {channel_id} after "
                    f"{upstream_end} ({session_length:.0f}s): stream {previous.stream_id} -> "
                    f"{upstream.stream_id} (reconnect {reconnects})"
                )
                _update_registration(redis_client, client_id, upstream)
                monitor.new_upstream()
                session_started = now()
                chunks = _chunks(upstream)
                continue

            t1 = now()
            if not chunk:
                continue
            dead_reason = monitor.feed(chunk, upstream_wait=t1 - t0)
            if monitor.slow_event:
                event, monitor.slow_event = monitor.slow_event, None
                logger.warning(
                    f"[{client_id}] Relay stream {upstream.stream_id} slower than real time: "
                    f"{event['ratio']:.2f} media s per s over {event['window']:.0f}s "
                    f"(waiting on upstream {event['upstream_wait']:.1f}s, "
                    f"on player {event['client_wait']:.1f}s)"
                )
            if dead_reason:
                end_reason = dead_reason
                break

            t_yield = now()
            yield chunk
            t2 = now()
            # Time the server spent handing the bytes to the player.
            monitor.client_wait += t2 - t_yield

            if t2 - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = t2
                try:
                    if redis_client.exists(stop_key(client_id)):
                        redis_client.delete(stop_key(client_id))
                        end_reason = "stopped"
                        break
                    pipe = redis_client.pipeline()
                    pipe.hset(client_key(client_id), mapping={"bytes": str(monitor.bytes)})
                    pipe.expire(client_key(client_id), CLIENT_KEY_TTL)
                    pipe.execute()
                except Exception as e:
                    logger.debug(f"[{client_id}] Relay heartbeat failed: {e}")
    except GeneratorExit:
        end_reason = "client_closed"
        raise
    finally:
        duration = now() - started
        if dead_reason and upstream is not None:
            mark_dead(redis_client, upstream.stream_id, dead_reason, client_id)
            logger.warning(
                f"[{client_id}] Relay stream {upstream.stream_id} looks dead ({end_reason}) "
                f"after {duration:.0f}s on channel {channel_id}; closing so the player "
                f"reconnects (stream tried last for "
                f"{ConfigHelper.get('RELAY_DEAD_STREAM_TTL', 120)}s)"
            )
        logger.info(
            f"[{client_id}] Relay ended on channel {channel_id}: {end_reason}, "
            f"{duration:.0f}s, {monitor.bytes / 1_000_000:.1f} MB, "
            f"media {monitor.media_seconds:.0f}s, discontinuities {monitor.discontinuities}, "
            f"reconnects {reconnects}, waiting on upstream {monitor.upstream_wait:.1f}s, "
            f"on player {monitor.client_wait:.1f}s"
        )
        if upstream is not None:
            close_upstream(upstream, client_id, redis_client)
        else:
            try:
                redis_client.delete(client_key(client_id))
            except Exception:
                pass


def close_upstream(upstream, client_id, redis_client, forget_client=True):
    """Close the provider connection and give its slot back.

    ``forget_client=False`` keeps the viewer registered (reconnect in progress).
    """
    for closer in (upstream.response.close, upstream.session.close):
        try:
            closer()
        except Exception:
            pass
    try:
        release_profile_slot(upstream.profile_id, redis_client)
    except Exception as e:
        logger.warning(f"[{client_id}] Relay could not release profile slot: {e}")
    if not forget_client:
        return
    try:
        redis_client.delete(client_key(client_id))
    except Exception:
        pass


class RelayStream:
    """Streaming body for the response.

    The server calls ``close`` when the response ends. A generator that never
    started does not run its ``finally``, so the slot is released here instead.
    """

    def __init__(self, upstream, client_id, channel_id, redis_client, **kwargs):
        self._upstream = upstream
        self._client_id = client_id
        self._redis = redis_client
        self._gen = relay_generator(upstream, client_id, channel_id, redis_client, **kwargs)

    def __iter__(self):
        return self._gen

    def close(self):
        never_started = inspect.getgeneratorstate(self._gen) == inspect.GEN_CREATED
        self._gen.close()
        if never_started:
            logger.info(f"[{self._client_id}] Relay closed before the first byte")
            close_upstream(self._upstream, self._client_id, self._redis)


def relay_content_type(upstream):
    content_type = upstream.content_type
    if content_type.startswith("video/"):
        return content_type.split(";")[0].strip()
    return "video/mp2t"
