"""
Utilities for handling stream URLs and transformations.
"""

import time
from dataclasses import dataclass, field

import gevent
import regex
from typing import Callable, Optional, Tuple, List
from uuid import UUID
from django.db import close_old_connections
from django.shortcuts import get_object_or_404
from apps.channels.models import Channel, Stream
from apps.m3u.models import M3UAccount, M3UAccountProfile
from apps.m3u.connection_pool import (
    get_profile_connection_count,
    pool_has_capacity_for_profile,
    profile_available_for_channel_switch,
)
from apps.m3u.stalker import StalkerClient, StalkerError
from core.models import passes_stream_through
from core.utils import ACCEPT_HLS, ACCEPT_MPEGTS, is_uuid
from .utils import detect_stream_type, expand_random_user_agent, get_logger
import requests

logger = get_logger()


def _resolve_live_stream_context(
    stream: Stream,
    stalker_client_cache: Optional[dict] = None,
    allow_malformed_link: bool = False,
    reconnect: bool = False,
    restart_deadline: float | None = None,
) -> dict:
    """Resolve a stream URL and any upstream request context needed to fetch it.

    ``allow_malformed_link`` returns a Stalker link with a malformed stream id
    instead of raising ``StalkerMalformedLinkError``. Failover leaves it off so
    the switch moves on to the next stream.

    ``stalker_client_cache`` is an optional dict, owned by the caller (e.g. one
    per channel connection lifecycle), used to reuse an already-authenticated
    StalkerClient across repeated calls for the same account/MAC instead of
    re-handshaking with the portal every time. Callers that don't pass one
    (previews, discovery) keep today's behavior of a fresh client per call.
    """
    m3u_account = stream.m3u_account
    if not m3u_account:
        return {
            'url': stream.url,
            'user_agent': None,
            'input_headers': None,
        }

    default_user_agent = m3u_account.get_user_agent_string()
    if m3u_account.account_type != M3UAccount.Types.STALKER:
        return {
            'url': stream.url,
            'user_agent': default_user_agent,
            'input_headers': None,
        }

    custom_properties = stream.custom_properties or {}
    account_properties = dict(m3u_account.custom_properties or {})
    portal_url = (
        custom_properties.get("portal_url")
        or stream.url
        or m3u_account.server_url
    )
    cmd = custom_properties.get("cmd")
    if not portal_url or not cmd:
        raise StalkerError("Stalker stream is missing portal metadata required for playback.")

    mac = account_properties.get("mac", "")
    cache_key = (m3u_account.id, mac)
    client = stalker_client_cache.get(cache_key) if stalker_client_cache is not None else None
    if client is None:
        client = StalkerClient(
            server_url=m3u_account.server_url,
            mac=mac,
            username=m3u_account.username or "",
            password=m3u_account.password or "",
            custom_properties=account_properties,
        )
        if stalker_client_cache is not None:
            stalker_client_cache[cache_key] = client
    if restart_deadline is not None:
        # Bound portal I/O only. Let the normal assignment failure path release
        # the slot and try the next provider outside the timeout.
        limit = min(RESTART_PORTAL_LIMIT_SECONDS, restart_deadline - time.monotonic())
        resolved_url = None
        if limit > 0:
            with gevent.Timeout(limit, False):
                resolved_url = client.resolve_playback_url(portal_url, custom_properties, reconnect=True)
        if not resolved_url:
            raise StalkerError("Stalker restart portal budget exhausted.")
    elif reconnect:
        resolved_url = client.resolve_playback_url(portal_url, custom_properties, reconnect=True)
    elif allow_malformed_link:
        resolved_url = client.resolve_playback_url(
            portal_url, custom_properties, allow_malformed=True
        )
    else:
        resolved_url = client.resolve_playback_url(portal_url, custom_properties)
    input_headers = client.build_media_headers(resolved_url)

    if (
        client.last_auth_mode
        and account_properties.get("stalker_auth_mode") != client.last_auth_mode
    ):
        account_properties["stalker_auth_mode"] = client.last_auth_mode

    if client.token and account_properties.get("token") != client.token:
        account_properties["token"] = client.token
    if m3u_account.custom_properties != account_properties:
        m3u_account.custom_properties = account_properties
        m3u_account.save(update_fields=["custom_properties"])

    return {
        'url': resolved_url,
        'user_agent': input_headers.get('User-Agent') or client.user_agent,
        'input_headers': input_headers,
    }


def _resolve_live_stream_url(
    stream: Stream,
    m3u_account: M3UAccount,
    m3u_profile: M3UAccountProfile,
) -> str:
    """
    Build the upstream URL for live playback.

    XC accounts use current transformed credentials plus provider stream_id so
    playback matches the account login (not a stale stream.url from an old sync).
    STD/M3U accounts keep using the URL stored on the stream row.

    Returns None when a configured profile transform fails or when STD URL
    rewrite does not match.
    """
    if (
        m3u_account.account_type == M3UAccount.Types.XC
        and stream.stream_id
    ):
        from apps.m3u.credentials import (
            build_xc_playback_url,
            get_transformed_credentials,
        )

        server_url, username, password = get_transformed_credentials(
            m3u_account, m3u_profile
        )
        if not (server_url and username and password):
            return None
        return build_xc_playback_url(
            server_url,
            username,
            password,
            content_path="live",
            stream_id=str(stream.stream_id),
            extension="ts",
        )

    return transform_url(
        stream.url or "",
        m3u_profile.search_pattern,
        m3u_profile.replace_pattern,
    )


def _build_runtime_stream_info(
    stream: Stream,
    profile: M3UAccountProfile,
    stream_profile,
    stalker_client_cache: Optional[dict] = None,
    stream_context: Optional[dict] = None,
    reconnect: bool = False,
) -> dict:
    """Build runtime playback info for a stream using provider-aware URL resolution."""
    m3u_account = stream.m3u_account
    if stream_context is None:
        stream_context = _resolve_live_stream_context(
            stream, stalker_client_cache=stalker_client_cache, reconnect=reconnect
        )
    if m3u_account and m3u_account.account_type == M3UAccount.Types.STALKER:
        stream_url = transform_url(
            stream_context['url'],
            profile.search_pattern,
            profile.replace_pattern,
        )
    else:
        stream_url = _resolve_live_stream_url(stream, m3u_account, profile)

    transcode = not passes_stream_through(stream_profile)
    profile_value = stream_profile.id

    return {
        'url': stream_url,
        'user_agent': stream_context.get('user_agent'),
        'input_headers': stream_context.get('input_headers'),
        'transcode': transcode,
        'stream_profile': profile_value,
        'stream_id': stream.id,
        'm3u_profile_id': profile.id,
    }


def resolve_live_stream_url(stream: Stream) -> str:
    """
    Resolve a playable upstream URL for a stream, taking provider-specific
    behavior into account.
    """
    return _resolve_live_stream_context(stream)['url']

def get_stream_object(id: str):
    stream_key, m3u_profile_id = parse_preview_worker_id(id)
    # Profile-scoped preview keys are never channel UUIDs.
    if m3u_profile_id is None:
        try:
            logger.info(f"Fetching channel ID {id}")
            return get_object_or_404(
                Channel.objects.select_related("override"), uuid=id
            )
        except Exception:
            pass
    logger.info(f"Fetching stream hash {stream_key}")
    return get_object_or_404(
        Stream.objects.select_related("m3u_account__user_agent"),
        stream_hash=stream_key,
    )


def parse_preview_worker_id(worker_id: str):
    """Split a stream preview worker id into `(stream_hash, m3u_profile_id)`.

    Preview workers use `{stream_hash}.p{m3u_profile_id}` (a dot, not a colon)
    so the id can sit inside `live:channel:{id}:…` Redis keys without breaking
    colon-based parsers. Non-composite ids return `(worker_id, None)`.
    """
    if not worker_id or not isinstance(worker_id, str):
        return worker_id, None
    head, sep, tail = worker_id.rpartition(".p")
    if not sep or not head or not tail.isdigit():
        return worker_id, None
    return head, int(tail)


def preview_worker_id(stream_hash: str, m3u_profile_id: int) -> str:
    """Build the Redis/proxy worker id for a profile-scoped stream preview."""
    return f"{stream_hash}.p{int(m3u_profile_id)}"


def last_client_releases_slot(channel_id, shutdown_delay) -> bool:
    """Whether this disconnect should free the provider slot immediately.

    A shutdown delay leaves the slot until coordinated stop, so a reconnect
    rejoins it. Stream previews always wait for that stop: the worker stays
    active until then, and a preview has no channel row that can reserve the
    slot again.
    """
    if not is_uuid(channel_id):
        return False
    return shutdown_delay <= 0


def release_worker_stream(worker_id: str) -> bool:
    """Release the M3U profile slot for a channel UUID or stream preview worker."""
    if is_uuid(worker_id):
        try:
            channel = Channel.objects.get(uuid=worker_id)
            return channel.release_stream()
        except Channel.DoesNotExist:
            pass
        except Exception as e:
            logger.debug(f"Channel release for worker {worker_id} failed: {e}")
            return False

    stream_key, m3u_profile_id = parse_preview_worker_id(worker_id)
    try:
        stream = Stream.objects.get(stream_hash=stream_key)
        return stream.release_stream(m3u_profile_id=m3u_profile_id)
    except Stream.DoesNotExist:
        return False
    except Exception as e:
        logger.debug(f"Stream release for worker {worker_id} failed: {e}")
        return False


def pick_stream_m3u_profile_id(stream, allowed_m3u_profiles=None):
    """Choose an M3U account profile id for a stream preview.

    allowed_m3u_profiles is the requesting user's allowlist (None means
    unrestricted). Returns None when no compatible profile has capacity.
    """
    from core.utils import RedisClient

    account = stream.m3u_account if stream else None
    if not account or not account.is_active:
        return None

    redis_client = RedisClient.get_client()

    if allowed_m3u_profiles is not None:
        candidates = [
            p for p in allowed_m3u_profiles.get(account.id, []) if p.is_active
        ]
    else:
        m3u_profiles = list(account.profiles.filter(is_active=True))
        default_profile = next((p for p in m3u_profiles if p.is_default), None)
        if not default_profile:
            return None
        candidates = [default_profile] + [p for p in m3u_profiles if not p.is_default]

    for profile in candidates:
        # Joining a preview that already holds this profile does not take
        # another slot, even when the profile is otherwise at capacity.
        scoped_key = f"stream_profile:{stream.id}:p{profile.id}"
        if redis_client.get(scoped_key) and stream._scoped_preview_assignment_is_reusable(
            redis_client, profile.id
        ):
            return profile.id
        if pool_has_capacity_for_profile(profile, redis_client):
            return profile.id
    return None


def pick_channel_preview_target(channel, allowed_m3u_profiles=None):
    """Pick `(Stream, m3u_profile_id)` for a Redirect-channel skip_redirect preview."""
    streams = channel.streams.select_related("m3u_account").order_by(
        "channelstream__order"
    )
    for stream in streams:
        profile_id = pick_stream_m3u_profile_id(stream, allowed_m3u_profiles)
        if profile_id is not None:
            return stream, profile_id
    return None, None


# How long a channel start may keep trying further streams after a URL
# resolution failure. The startup ownership lease is 30 s.
STREAM_FALLBACK_BUDGET_SECONDS = 15.0
# Leave half of the restart window available to a backup portal.
RESTART_PORTAL_LIMIT_SECONDS = STREAM_FALLBACK_BUDGET_SECONDS / 2

_URL_IN_TEXT = regex.compile(r"\b[a-z][a-z0-9+.-]*://\S+", regex.IGNORECASE)


def _redact_urls(text):
    """Remove URLs from an error message: they can carry tokens or credentials."""
    return _URL_IN_TEXT.sub("[url]", str(text))


_HTTP_STATUS_IN_TEXT = regex.compile(r"\b([1-5]\d\d) (?:Client|Server) Error\b")


def _client_error(exc):
    """Message for the client: no provider text, which can echo tokens."""
    status = None
    response = getattr(getattr(exc, "__cause__", None), "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
    if status is None:
        match = _HTTP_STATUS_IN_TEXT.search(str(exc))
        if match:
            status = match.group(1)
    if status:
        return f"Could not get the stream URL from the provider (HTTP {status})"
    return "Could not get the stream URL from the provider"


def _release_channel_slot(channel):
    """Release the channel's reserved slot; an error counts as not released."""
    try:
        return bool(channel.release_stream())
    except Exception as e:
        logger.error(f"Error releasing stream slot for channel {channel.uuid}: {e}")
        return False


@dataclass
class StreamStartState:
    """State shared by every generate_stream_url() attempt of one channel start.

    The view creates one per start and passes it to each retry, so a stream
    whose URL failed is not tried again, and a failed slot release ends the
    start instead of reserving more slots.
    """

    failed_stream_ids: List[int] = field(default_factory=list)
    last_resolution_error: Optional[str] = None
    # Set when a failed stream's slot could not be released, the fallback time
    # budget is spent, or startup ownership is lost: reserve nothing more.
    stop: bool = False
    # Set when, after a failed stream, the streams left are only full: the view
    # may wait for a free slot.
    capacity_wait: bool = False
    started: float = field(default_factory=lambda: time.monotonic())
    # Renews the startup ownership lease; returns False when it was lost.
    keep_alive: Optional[Callable[[], bool]] = None
    # Local to the owner starting this channel. Never serialize portal clients.
    stalker_client_cache: dict | None = field(default=None, repr=False)
    recovering: bool = False


def _resolve_channel_assignment(
    channel,
    channel_id,
    stream_id,
    profile_id,
    slot_reserved,
    allowed_m3u_profiles,
    override_stream_profile_id,
    stalker_client_cache=None,
    restart_deadline=None,
):
    """Resolve the playback URL of the stream that get_stream() assigned.

    Returns (generate_stream_url tuple, released). On failure the URL is None,
    the error is set, and a slot reserved for this assignment is released;
    ``released`` is False when that release did not succeed.
    """
    # get_stream() allocated a connection slot - ensure it's released on any error
    try:
        stream = Stream.objects.get(id=stream_id)
        m3u_profile = next(
            (
                profile
                for profiles in (allowed_m3u_profiles or {}).values()
                for profile in profiles
                if profile.id == profile_id
            ),
            None,
        )
        if m3u_profile is None:
            m3u_profile = M3UAccountProfile.objects.select_related(
                "m3u_account__user_agent"
            ).get(id=profile_id)

        m3u_account = m3u_profile.m3u_account

        # Get the appropriate user agent
        stream_context = _resolve_live_stream_context(
            stream, stalker_client_cache=stalker_client_cache,
            allow_malformed_link=restart_deadline is None, restart_deadline=restart_deadline,
        )
        stream_user_agent = stream_context.get('user_agent')
        if stream_user_agent is None:
            stream_user_agent = m3u_account.get_user_agent_string()

        if m3u_account.account_type == M3UAccount.Types.STALKER:
            stream_url = transform_url(
                stream_context['url'],
                m3u_profile.search_pattern,
                m3u_profile.replace_pattern,
            )
        else:
            stream_url = _resolve_live_stream_url(
                stream, m3u_account, m3u_profile
            )
        if not stream_url:
            error_reason = (
                "Failed to resolve stream URL for selected M3U profile "
                "(credential transform did not match)"
            )
            released = True
            if slot_reserved:
                released = _release_channel_slot(channel)
                if not released:
                    logger.warning(
                        "Failed to release stream for channel %s after "
                        "URL resolution failure",
                        channel_id,
                    )
            return (None, None, None, False, None, False, error_reason, None), released

        # Check if transcoding is needed. An override resolves the profile as
        # Proxy (transcode=False), regardless of the channel's saved profile --
        # StreamManager's own promote-to-ffmpeg logic takes it from there.
        if override_stream_profile_id is not None:
            transcode = False
            stream_profile_id = override_stream_profile_id
        else:
            stream_profile = channel.get_stream_profile()
            transcode = not passes_stream_through(stream_profile)

            stream_profile_id = stream_profile.id

        return (stream_url, stream_user_agent, stream_context.get('input_headers'), transcode, stream_profile_id, slot_reserved, None, stream.id), True
    except Exception as e:
        logger.error(
            f"Error generating stream URL for channel {channel_id}: {_redact_urls(e)}"
        )
        error_text = _client_error(e)
        released = True
        if slot_reserved:
            released = _release_channel_slot(channel)
            if not released:
                logger.warning(f"Failed to release stream for channel {channel_id} after URL generation error")
        return (None, None, None, False, None, False, error_text, None), released


def generate_stream_url(
    channel_id: str,
    user=None,
    allowed_m3u_profiles=None,
    override_stream_profile_id=None,
    allow_stream_fallback=True,
    start_state: Optional[StreamStartState] = None,
) -> Tuple[
    Optional[str], Optional[str], Optional[dict], bool, Optional[int], bool,
    Optional[str], Optional[int]
]:
    """
    Generate the appropriate stream URL for a channel or stream based on its profile settings.

    Args:
        channel_id: The UUID of the channel or stream hash

    override_stream_profile_id: resolve Dispatcharr stream profile as Proxy
    (transcode=False) instead of a saved Redirect profile. Used by skip_redirect
    previews so StreamManager can promote HLS/RTSP/UDP to ffmpeg normally.

    allow_stream_fallback: when a channel stream's URL cannot be resolved, try
    the channel's next stream (proxied starts only, within a time budget).

    start_state: shared across the retries of one start (see StreamStartState).

    Returns:
        Tuple: (stream_url, user_agent, input_headers, transcode_flag, profile_id,
        slot_reserved, error_reason, stream_id)
    """
    try:
        channel_or_stream = get_stream_object(channel_id)
        _stream_key, preferred_m3u_profile_id = parse_preview_worker_id(channel_id)

        # Handle direct stream preview (custom streams)
        if isinstance(channel_or_stream, Stream):
            stream = channel_or_stream
            logger.info(f"Previewing stream directly: {stream.id} ({stream.name})")

            if not stream.m3u_account:
                logger.error(f"Stream {stream.id} has no M3U account")
                return None, None, None, False, None, False, "Stream has no M3U account", None

            stream_id, profile_id, error_reason, slot_reserved = stream.get_stream(
                preferred_profile_id=preferred_m3u_profile_id,
            )
            if not stream_id or not profile_id:
                logger.error(f"No profile available for stream {stream.id}: {error_reason}")
                return None, None, None, False, None, False, error_reason, None

            try:
                m3u_profile = M3UAccountProfile.objects.select_related(
                    "m3u_account__user_agent"
                ).get(id=profile_id)
                # Prefer the profile's account so select_related populates the UA.
                m3u_account = m3u_profile.m3u_account or stream.m3u_account

                # Cold start: a malformed Stalker link is still better than a
                # 503 here; the stream manager retries and refreshes it.
                stream_context = _resolve_live_stream_context(
                    stream, allow_malformed_link=True,
                    stalker_client_cache=start_state.stalker_client_cache if start_state else None,
                )
                stream_user_agent = stream_context.get('user_agent')
                if stream_user_agent is None:
                    stream_user_agent = m3u_account.get_user_agent_string()

                if m3u_account.account_type == M3UAccount.Types.STALKER:
                    stream_url = transform_url(
                        stream_context['url'],
                        m3u_profile.search_pattern,
                        m3u_profile.replace_pattern,
                    )
                else:
                    stream_url = _resolve_live_stream_url(
                        stream, m3u_account, m3u_profile
                    )
                if not stream_url:
                    error_reason = (
                        "Failed to resolve stream URL for selected M3U profile "
                        "(credential transform did not match)"
                    )
                    if slot_reserved and not stream.release_stream(
                        m3u_profile_id=preferred_m3u_profile_id
                    ):
                        logger.warning(
                            "Failed to release stream %s after URL resolution failure",
                            stream.id,
                        )
                    return None, None, None, False, None, False, error_reason, None

                if override_stream_profile_id is not None:
                    # skip_redirect: treat as Proxy so StreamManager can promote
                    # HLS/RTSP/UDP to ffmpeg the same way a Proxy channel does.
                    transcode = False
                    stream_profile_id = override_stream_profile_id
                    logger.debug(
                        f"Using override stream profile id {stream_profile_id} "
                        f"for stream {stream.id}"
                    )
                else:
                    stream_profile = stream.get_stream_profile()
                    logger.debug(f"Using stream profile: {stream_profile.name}")
                    transcode = not passes_stream_through(stream_profile)
                    stream_profile_id = stream_profile.id

                return stream_url, stream_user_agent, stream_context.get('input_headers'), transcode, stream_profile_id, slot_reserved, None, stream.id
            except Exception as e:
                logger.error(f"Error generating stream URL for stream {stream.id}: {e}")
                if slot_reserved:
                    if not stream.release_stream(
                        m3u_profile_id=preferred_m3u_profile_id
                    ):
                        logger.warning(
                            "Failed to release stream %s after URL generation error",
                            stream.id,
                        )
                return None, None, None, False, None, False, str(e), None


        # Handle channel preview (existing logic)
        channel = channel_or_stream

        # A stream whose URL cannot be resolved (for example a portal that
        # refuses the login) must not fail the whole channel: try the next one.
        # Redirect profiles hand the URL to the client, so they keep the
        # previous single-stream behavior.
        try_next_stream = allow_stream_fallback and (
            override_stream_profile_id is not None
            or not channel.get_stream_profile().is_redirect()
        )
        state = start_state if start_state is not None else StreamStartState()
        state.capacity_wait = False
        while True:
            if state.failed_stream_ids:
                # Every selection of a further stream, including on a view
                # retry, must fit the time budget and keep startup ownership.
                if time.monotonic() - state.started >= STREAM_FALLBACK_BUDGET_SECONDS:
                    logger.warning(
                        f"Stream fallback budget spent for channel {channel_id}; "
                        f"not trying another stream"
                    )
                    state.stop = True
                    return None, None, None, False, None, False, state.last_resolution_error, None
                if state.keep_alive is not None and not state.keep_alive():
                    # Another worker may own the start now: leave it alone.
                    logger.warning(
                        f"Lost startup ownership of channel {channel_id}; "
                        f"not trying another stream"
                    )
                    state.stop = True
                    return None, None, None, False, None, False, state.last_resolution_error, None
                # Never take over a stream another channel is using: the
                # per-stream profile key is shared between channels.
                stream_id, profile_id, error_reason, slot_reserved = channel.get_stream(
                    user,
                    allowed_m3u_profiles,
                    exclude_stream_ids=list(state.failed_stream_ids),
                    avoid_streams_in_use=True,
                )
            else:
                stream_id, profile_id, error_reason, slot_reserved = channel.get_stream(
                    user,
                    allowed_m3u_profiles,
                )

            if not stream_id or not profile_id:
                if state.last_resolution_error:
                    if error_reason and "maximum connection limits" in error_reason:
                        # The remaining streams are full: the view keeps
                        # retrying capacity errors until a slot frees up.
                        state.capacity_wait = True
                        message = (
                            f"{state.last_resolution_error}; other streams: {error_reason}"
                        )
                    else:
                        message = state.last_resolution_error
                    logger.error(
                        f"No working stream for channel {channel_id}: streams "
                        f"{state.failed_stream_ids} failed; {message}"
                    )
                    return None, None, None, False, None, False, message, None
                logger.error(f"No stream available for channel {channel_id}: {error_reason}")
                return None, None, None, False, None, False, error_reason, None

            result, released = _resolve_channel_assignment(
                channel,
                channel_id,
                stream_id,
                profile_id,
                slot_reserved,
                allowed_m3u_profiles,
                override_stream_profile_id,
                state.stalker_client_cache,
                restart_deadline=(
                    state.started + STREAM_FALLBACK_BUDGET_SECONDS if state.recovering else None
                ),
            )
            if result[0] is not None:
                return result
            if slot_reserved and not released:
                # The failed slot is still counted: reserve nothing more.
                state.stop = True
                return result
            if not (try_next_stream and slot_reserved):
                # A reused assignment belongs to a running channel.
                return result

            state.last_resolution_error = result[6]
            state.failed_stream_ids.append(stream_id)
            logger.warning(
                f"Could not resolve stream {stream_id} for channel {channel_id} "
                f"({state.last_resolution_error}); trying the next stream"
            )
    except Exception as e:
        logger.error(f"Error generating stream URL: {e}")
        return None, None, None, False, None, False, str(e), None
    finally:
        close_old_connections()

# Bounds catastrophic backtracking on user-authored profile patterns.
# Matches the rename / regex-preview timeout used elsewhere.
URL_TRANSFORM_REGEX_TIMEOUT = 0.1


def transform_url(
    input_url: str, search_pattern: str, replace_pattern: str
) -> Optional[str]:
    """
    Transform a URL using regex pattern replacement.

    When search/replace are empty, returns *input_url* unchanged. When patterns
    are set but do not match (or the regex errors/times out), returns None.

    Args:
        input_url: The base URL to transform
        search_pattern: The regex search pattern
        replace_pattern: The replacement pattern

    Returns:
        Transformed URL, original URL when no patterns, or None on failure.
    """
    if not search_pattern or not replace_pattern:
        return input_url

    try:
        logger.debug("Executing URL pattern replacement:")
        logger.debug(f"  base URL: {input_url}")
        logger.debug(f"  search: {search_pattern}")

        # Convert JS-style backreferences in replace pattern: $<name> -> \g<name>, $1 -> \1
        # Fixed conversion patterns only; timeout is reserved for the user search.
        safe_replace_pattern = regex.sub(r'\$<([^>]+)>', r'\\g<\1>', replace_pattern)
        safe_replace_pattern = regex.sub(r'\$(\d+)', r'\\\1', safe_replace_pattern)
        logger.debug(f"  replace: {replace_pattern}")
        logger.debug(f"  safe replace: {safe_replace_pattern}")

        # Apply the transformation (regex module accepts JS-style (?<name>...) natively).
        # timeout bounds ReDoS from nested quantifiers in search_pattern.
        stream_url, match_count = regex.subn(
            search_pattern,
            safe_replace_pattern,
            input_url,
            timeout=URL_TRANSFORM_REGEX_TIMEOUT,
        )
        if match_count == 0:
            logger.warning(
                "URL pattern %r did not match: %s",
                search_pattern,
                input_url,
            )
            return None

        logger.info(f"Generated stream url: {stream_url}")
        return stream_url
    except Exception as e:
        logger.error("Error transforming URL: %s", e)
        return None

def get_stream_info_for_switch(
    channel_id: str,
    target_stream_id: Optional[int] = None,
    target_profile_id: Optional[int] = None,
    stalker_client_cache: Optional[dict] = None,
    reconnect: bool = False,
) -> dict:
    """
    Get stream information for a channel switch, optionally to a specific stream ID.

    Args:
        channel_id: The UUID of the channel
        target_stream_id: Optional specific stream ID to switch to
        reconnect: Use bounded portal requests during live recovery and failover.
        stalker_client_cache: Optional dict, owned by the caller, used to reuse
            an already-authenticated StalkerClient across repeated calls (e.g.
            connection retries for the same channel) instead of re-handshaking
            with the portal every time.

    Returns:
        dict: Stream information including URL, user agent and transcode flag
    """
    slot_reserved = False
    channel = None
    preview_stream = None
    try:
        from core.utils import RedisClient

        channel_or_stream = get_stream_object(channel_id)
        redis_client = RedisClient.get_client()

        if isinstance(channel_or_stream, Stream):
            stream = channel_or_stream
            if target_stream_id and target_stream_id != stream.id:
                return {'error': 'Stream previews cannot switch to a different stream'}

            stream_id, m3u_profile_id, error_reason, slot_reserved = stream.get_stream()
            if stream_id is None or m3u_profile_id is None:
                return {'error': error_reason or 'No profile available for stream'}
            # get_stream() above reserved the default preview slot.
            preview_stream = stream

            profile = get_object_or_404(M3UAccountProfile, pk=m3u_profile_id)
            stream_profile = stream.get_stream_profile()
            return _build_runtime_stream_info(
                stream, profile, stream_profile, stalker_client_cache=stalker_client_cache,
                reconnect=reconnect,
            )

        channel = channel_or_stream

        # Use the target stream if specified, otherwise use current stream
        if target_stream_id:
            stream_id = target_stream_id

            # Get the stream object
            stream = get_object_or_404(
                Stream.objects.select_related("m3u_account"),
                pk=stream_id,
            )

            existing_profile_id = redis_client.get(f"stream_profile:{stream_id}") if redis_client else None
            if existing_profile_id:
                m3u_profile_id = int(existing_profile_id)
            else:
                # Find compatible profile for this stream with connection availability check
                m3u_account = stream.m3u_account
                if not m3u_account:
                    return {'error': 'Stream has no M3U account'}

                if target_profile_id:
                    selected_profile = M3UAccountProfile.objects.select_related(
                        "m3u_account__user_agent"
                    ).filter(
                        id=target_profile_id,
                        m3u_account=m3u_account,
                        is_active=True,
                    ).first()
                    if not selected_profile:
                        return {'error': 'Requested M3U profile is unavailable'}
                    m3u_profile_id = selected_profile.id
                else:
                    m3u_profiles = m3u_account.profiles.filter(is_active=True)
                    default_profile = next((obj for obj in m3u_profiles if obj.is_default), None)

                    if not default_profile:
                        return {'error': 'M3U account has no default profile'}

                    # Check profiles in order: default first, then others
                    profiles = [default_profile] + [obj for obj in m3u_profiles if not obj.is_default]

                    selected_profile = None
                    for profile in profiles:
                        if redis_client:
                            channel_using_profile = False
                            existing_stream_id = redis_client.get(f"channel_stream:{channel.id}")
                            if existing_stream_id:
                                existing_profile_id = redis_client.get(
                                    f"stream_profile:{existing_stream_id}"
                                )
                                if existing_profile_id and int(existing_profile_id) == profile.id:
                                    channel_using_profile = True

                            if profile_available_for_channel_switch(
                                profile,
                                redis_client,
                                channel_already_on_profile=channel_using_profile,
                            ):
                                current_connections = get_profile_connection_count(
                                    profile, redis_client
                                )
                                selected_profile = profile
                                logger.debug(
                                    f"Selected profile {profile.id} with "
                                    f"{current_connections}/{profile.max_streams} connections"
                                )
                                break
                            logger.debug(
                                f"Profile {profile.id} unavailable for channel switch"
                            )
                        else:
                            selected_profile = profile
                            break

                    if not selected_profile:
                        return {'error': 'No profiles available with connection capacity'}

                    m3u_profile_id = selected_profile.id
        else:
            stream_id, m3u_profile_id, error_reason, slot_reserved = channel.get_stream()
            if stream_id is None or m3u_profile_id is None:
                return {'error': error_reason or 'No stream assigned to channel'}

        # Get the stream and profile objects directly
        stream = get_object_or_404(Stream, pk=stream_id)
        m3u_profile = get_object_or_404(
            M3UAccountProfile.objects.select_related("m3u_account__user_agent"),
            pk=m3u_profile_id,
        )

        m3u_account = m3u_profile.m3u_account
        stream_context = _resolve_live_stream_context(
            stream, stalker_client_cache=stalker_client_cache, reconnect=reconnect
        )

        if m3u_account.account_type == M3UAccount.Types.STALKER:
            stream_url = transform_url(
                stream_context['url'],
                m3u_profile.search_pattern,
                m3u_profile.replace_pattern,
            )
        else:
            stream_url = _resolve_live_stream_url(stream, m3u_account, m3u_profile)
        if not stream_url:
            if slot_reserved:
                channel.release_stream()
            return {
                "error": (
                    "Failed to resolve stream URL for selected M3U profile "
                    "(credential transform did not match)"
                )
            }

        # Get transcode info from the channel's stream profile
        stream_profile = channel.get_stream_profile()
        # Reuse the context resolved above: resolving again calls the portal a
        # second time and can get a different (possibly malformed) link.
        stream_info = _build_runtime_stream_info(
            stream,
            m3u_profile,
            stream_profile,
            stalker_client_cache=stalker_client_cache,
            stream_context=stream_context,
        )
        stream_info['stream_name'] = stream.name
        return stream_info
    except Exception as e:
        if slot_reserved and channel is not None:
            channel.release_stream()
        elif slot_reserved and preview_stream is not None:
            preview_stream.release_stream()
        logger.error(f"Error getting stream info for switch: {e}", exc_info=True)
        return {'error': f'Error: {str(e)}'}
    finally:
        close_old_connections()

def order_alternates_from_current(
    alternate_streams: List[dict],
    ordered_stream_ids: List[int],
    current_stream_id: Optional[int],
) -> List[dict]:
    """
    Reorder failover candidates to start after the current stream in channel order,
    wrapping around.
    """
    if not alternate_streams or not ordered_stream_ids or current_stream_id is None:
        return alternate_streams

    alt_by_id = {entry['stream_id']: entry for entry in alternate_streams}

    try:
        current_index = ordered_stream_ids.index(current_stream_id)
    except ValueError:
        return alternate_streams

    rotated = []
    for offset in range(1, len(ordered_stream_ids)):
        stream_id = ordered_stream_ids[(current_index + offset) % len(ordered_stream_ids)]
        entry = alt_by_id.get(stream_id)
        if entry is not None:
            rotated.append(entry)
    return rotated

def get_alternate_streams(
    channel_id: str,
    current_stream_id: Optional[int] = None,
    allowed_m3u_profiles=None,
    current_stream_info: Optional[dict] = None,
) -> List[dict]:
    """
    Get alternative streams for a channel when the current stream fails.

    Args:
        channel_id: The UUID of the channel
        current_stream_id: The currently failing stream ID to exclude
        current_stream_info: Optional dict that receives the excluded stream's
            stream_name and provider_name (its M3U account name), so callers can
            attribute failover events without another query

    Returns:
        List[dict]: List of stream information dictionaries with stream_id and profile_id
    """
    # A stream preview plays one stream, so it has no alternates to fail over to.
    if not is_uuid(channel_id):
        return []

    try:
        from core.utils import RedisClient

        channel = Channel.objects.filter(uuid=channel_id).first()
        if channel is None:
            logger.debug("Channel %s not found for alternate streams", channel_id)
            return []

        redis_client = RedisClient.get_client()
        logger.debug(f"Looking for alternate streams for channel {channel_id}, current stream ID: {current_stream_id}")

        # Get all assigned streams for this channel using the correct ordering
        streams = channel.streams.select_related('m3u_account').order_by('channelstream__order')
        ordered_stream_ids = list(streams.values_list('id', flat=True))
        logger.debug(f"Channel {channel_id} has {len(ordered_stream_ids)} total assigned streams")

        if not ordered_stream_ids:
            logger.warning(f"No streams assigned to channel {channel_id}")
            return []

        alternate_streams = []

        # Process each stream in the user-defined order
        for stream in streams:
            logger.debug(f"Checking stream ID {stream.id} ({stream.name}) for channel {channel_id}")

            # Skip the current failing stream
            if current_stream_id and stream.id == current_stream_id:
                logger.debug(f"Skipping current stream ID {current_stream_id}")
                if current_stream_info is not None:
                    current_stream_info['stream_name'] = stream.name
                    current_stream_info['provider_name'] = (
                        stream.m3u_account.name if stream.m3u_account else None
                    )
                continue

            # Find compatible profiles for this stream with connection checking
            try:
                m3u_account = stream.m3u_account
                if not m3u_account:
                    logger.debug(f"Stream {stream.id} has no M3U account")
                    continue
                if m3u_account.is_active == False:
                    logger.debug(f"M3U account {m3u_account.id} is inactive, skipping.")
                    continue
                if allowed_m3u_profiles is not None:
                    profiles = allowed_m3u_profiles.get(m3u_account.id, [])
                else:
                    m3u_profiles = m3u_account.profiles.filter(is_active=True)
                    default_profile = next((obj for obj in m3u_profiles if obj.is_default), None)
                    if not default_profile:
                        logger.debug(f"M3U account {m3u_account.id} has no default profile")
                        continue
                    profiles = [default_profile] + [obj for obj in m3u_profiles if not obj.is_default]

                selected_profile = None
                for profile in profiles:
                    if redis_client:
                        channel_using_profile = False
                        existing_stream_id = redis_client.get(f"channel_stream:{channel.id}")
                        if existing_stream_id:
                            existing_profile_id = redis_client.get(
                                f"stream_profile:{existing_stream_id}"
                            )
                            if existing_profile_id and int(existing_profile_id) == profile.id:
                                channel_using_profile = True
                                logger.debug(
                                    f"Channel {channel.id} already using profile {profile.id}"
                                )

                        if profile_available_for_channel_switch(
                            profile,
                            redis_client,
                            channel_already_on_profile=channel_using_profile,
                        ):
                            current_connections = get_profile_connection_count(
                                profile, redis_client
                            )
                            selected_profile = profile
                            logger.debug(
                                f"Found available profile {profile.id} for stream {stream.id}: "
                                f"{current_connections}/{profile.max_streams} "
                                f"(already using: {channel_using_profile})"
                            )
                            break
                        logger.debug(
                            f"Profile {profile.id} unavailable for alternate stream {stream.id}"
                        )
                    else:
                        selected_profile = profile
                        break

                if selected_profile:
                    alternate_streams.append({
                        'stream_id': stream.id,
                        'profile_id': selected_profile.id,
                        'name': stream.name
                    })
                else:
                    logger.debug(f"No available profiles for stream ID {stream.id}")

            except Exception as inner_e:
                logger.error(f"Error finding profiles for stream {stream.id}: {inner_e}")
                continue

        if alternate_streams:
            stream_ids = ', '.join([str(s['stream_id']) for s in alternate_streams])
            logger.info(f"Found {len(alternate_streams)} alternate streams with available connections for channel {channel_id}: [{stream_ids}]")
        else:
            logger.warning(f"No alternate streams with available connections found for channel {channel_id}")

        return order_alternates_from_current(
            alternate_streams, ordered_stream_ids, current_stream_id
        )
    except Exception as e:
        logger.error(f"Error getting alternate streams for channel {channel_id}: {e}", exc_info=True)
        return []
    finally:
        close_old_connections()

def validate_stream_url(url, user_agent=None, timeout=(5, 5)):
    """
    Validate if a stream URL is accessible without downloading the full content.

    Note: UDP/RTP/RTSP streams are automatically considered valid as they cannot
    be validated via HTTP methods.

    Args:
        url (str): The URL to validate
        user_agent (str): User agent to use for the request
        timeout (tuple): Connection and read timeout in seconds

    Returns:
        tuple: (is_valid, url, status_code, message). ``url`` is the
        requested profile URL to hand to the client (not a post-CDN hop
        from the probe). Validation still follows redirects internally.
    """
    # Check if URL uses non-HTTP protocols (UDP/RTP/RTSP)
    # These cannot be validated via HTTP methods, so we skip validation
    if url.startswith(('udp://', 'rtp://', 'rtsp://')):
        logger.info(f"Skipping HTTP validation for non-HTTP protocol: {url}")
        return True, url, 200, "Non-HTTP protocol (UDP/RTP/RTSP) - validation skipped"

    try:
        user_agent = expand_random_user_agent(user_agent)
        # Create session with proper headers. Match Accept to the URL shape so
        # we do not ask a TS endpoint for a playlist (or the reverse).
        session = requests.Session()
        headers = {
            'User-Agent': user_agent,
            'Accept': (
                ACCEPT_HLS
                if detect_stream_type(url) == 'hls'
                else ACCEPT_MPEGTS
            ),
            'Connection': 'close',  # Don't keep connection alive
        }
        session.headers.update(headers)

        # Make HEAD request first as it's faster and doesn't download content
        head_request_success = True
        try:
            head_response = session.head(
                url,
                timeout=timeout,
                allow_redirects=True
            )
        except requests.exceptions.RequestException as e:
            head_request_success = False
            logger.warning(f"Request error (HEAD), assuming HEAD not supported: {str(e)}")

        # If HEAD not supported, server will return 405 or other error
        if head_request_success and (200 <= head_response.status_code < 300):
            # Follow redirects only for the probe. Hand the original profile
            # URL back to the client; CDN hop URLs can expire or be
            # client-specific and are not safe to redirect external players to.
            return True, url, head_response.status_code, "Valid (HEAD request)"

        # Try a GET request with stream=True to avoid downloading all content
        get_response = session.get(
            url,
            stream=True,
            timeout=timeout,
            allow_redirects=True
        )

        # IMPORTANT: Check status code first before checking content
        if not (200 <= get_response.status_code < 300):
            logger.warning(f"Stream validation failed with HTTP status {get_response.status_code}")
            return False, url, get_response.status_code, f"Invalid HTTP status: {get_response.status_code}"

        # Only check content if status code is valid
        try:
            chunk = next(get_response.iter_content(chunk_size=188*10))
            is_valid = len(chunk) > 0
            message = f"Valid (GET request, received {len(chunk)} bytes)"
        except StopIteration:
            is_valid = False
            message = "Empty response from server"

        # Check content type for additional validation
        content_type = get_response.headers.get('Content-Type', '').lower()

        # Expanded list of valid content types for streaming media
        valid_content_types = [
            'video/',
            'audio/',
            'mpegurl',
            'octet-stream',
            'mp2t',
            'mp4',
            'mpeg',
            'dash+xml',
            'application/mp4',
            'application/mpeg',
            'application/x-mpegurl',
            'application/vnd.apple.mpegurl',
            'application/ogg',
            'm3u',
            'playlist',
            'binary/',
            'rtsp',
            'rtmp',
            'hls',
            'ts'
        ]

        content_type_valid = any(type_str in content_type for type_str in valid_content_types)

        # Always consider the stream valid if we got data, regardless of content type
        # But add content type info to the message for debugging
        if content_type:
            content_type_msg = f" (Content-Type: {content_type}"
            if content_type_valid:
                content_type_msg += ", recognized as valid stream format)"
            else:
                content_type_msg += ", unrecognized but may still work)"
            message += content_type_msg

        # Clean up connection
        get_response.close()

        # Same as HEAD: probe may have followed redirects; client gets `url`.
        return is_valid, url, get_response.status_code, message

    except requests.exceptions.Timeout:
        return False, url, 0, "Timeout connecting to stream"
    except requests.exceptions.TooManyRedirects:
        return False, url, 0, "Too many redirects"
    except requests.exceptions.RequestException as e:
        return False, url, 0, f"Request error: {str(e)}"
    except Exception as e:
        return False, url, 0, f"Validation error: {str(e)}"
    finally:
        if 'session' in locals():
            session.close()

def get_connections_left(m3u_profile_id: int) -> int:
    """
    Get the number of available connections left for an M3U profile.

    Args:
        m3u_profile_id: The ID of the M3U profile

    Returns:
        int: Number of connections available (0 if none available)
    """
    try:
        from core.utils import RedisClient

        # Get the M3U profile
        m3u_profile = M3UAccountProfile.objects.get(id=m3u_profile_id)

        # If max_streams is 0, it means unlimited
        if m3u_profile.max_streams == 0:
            return 999999  # Return a large number to indicate unlimited

        # Get Redis client
        redis_client = RedisClient.get_client()
        if not redis_client:
            logger.warning("Redis not available, assuming connections available")
            return max(0, m3u_profile.max_streams - 1)  # Conservative estimate

        # Check current connections for this specific profile
        profile_connections_key = f"profile_connections:{m3u_profile_id}"
        current_connections = int(redis_client.get(profile_connections_key) or 0)

        # Calculate available connections
        connections_left = max(0, m3u_profile.max_streams - current_connections)

        logger.debug(f"M3U profile {m3u_profile_id}: {current_connections}/{m3u_profile.max_streams} used, {connections_left} available")

        return connections_left

    except M3UAccountProfile.DoesNotExist:
        logger.error(f"M3U profile {m3u_profile_id} not found")
        return 0
    except Exception as e:
        logger.error(f"Error getting connections left for M3U profile {m3u_profile_id}: {e}")
        return 0
    finally:
        close_old_connections()
