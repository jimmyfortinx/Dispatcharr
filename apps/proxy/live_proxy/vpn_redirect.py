"""Player-controlled MPEG-TS sessions. Only nginx and the native helper see media."""

import json
import secrets
import subprocess
import time
from types import SimpleNamespace

import gevent
from django.db import close_old_connections
from django.http import HttpResponse, HttpResponseRedirect
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_safe
from gevent.fileobject import FileObjectPosix

from apps.accounts.models import User
from apps.channels.models import Channel
from apps.m3u.connection_pool import release_profile_slot, reserve_profile_slot
from apps.m3u.models import M3UAccount
from apps.m3u.utils import get_allowed_m3u_profiles
from apps.proxy.config import TSConfig
from apps.proxy.utils import check_user_stream_limits
from core.models import is_vpn_redirect_profile
from core.utils import ACCEPT_MPEGTS
from dispatcharr.utils import get_client_ip

from . import relay
from .server import ProxyServer
from .utils import get_logger, posix_spawn_proc

logger = get_logger()
SESSION_TTL = 90  # Idle time allowed for the player to reconnect.
LEASE_TTL = 30

# Only copy media negotiation headers. nginx supplies Range separately. Cookies,
# credentials, forwarding headers and the local Referer belong to Dispatcharr.
PLAYER_HEADERS = (
    "User-Agent",
    "Accept",
    "Accept-Language",
    "Icy-MetaData",
    "Cache-Control",
    "Pragma",
)


def _player_headers(request_headers):
    result = {
        name: request_headers[name]
        for name in PLAYER_HEADERS
        if name in request_headers
    }
    # An explicit empty value suppresses Go's default User-Agent.
    result.setdefault("User-Agent", "")
    return result


def _probe(url, agent):
    """Mirror Redirect's HEAD/GET check using the media helper's public-only dialer."""
    proc = posix_spawn_proc(["vpn-redirect", "probe"], new_session=False)
    try:
        grant = {
            "url": url,
            "headers": {"User-Agent": agent or "", "Accept": ACCEPT_MPEGTS},
        }
        return int(_exchange(proc, grant, timeout=12))
    finally:
        _close(proc)


def _select_source(candidates, client_id, agent, redis):
    """Resolve a fresh link. A probe holds a slot only for its own lifetime."""
    validate = TSConfig.get_validate_redirect_urls()
    failure = 503
    if not validate:
        # With validation disabled, do not probe or try alternate providers.
        candidates = [(stream, profiles[:1]) for stream, profiles in candidates[:1]]
    for stream, profiles in candidates:
        for profile in profiles:
            if validate and not reserve_profile_slot(profile, redis)[0]:
                continue
            started = time.monotonic()
            try:
                url, headers = relay._resolve_url(stream, profile, agent)
                if relay._is_hls(url, ""):
                    failure = 415
                    continue
                if validate:
                    resolved = time.monotonic()
                    status = _probe(url, headers.get("User-Agent") or agent)
                    logger.info(
                        "VPNRedirect [%s] stream=%s profile=%s "
                        "probe_status=%s resolve=%.3fs probe=%.3fs",
                        client_id,
                        stream.id,
                        profile.id,
                        status,
                        resolved - started,
                        time.monotonic() - resolved,
                    )
                    if status not in (200, 206):
                        failure = 502
                        continue
                # Never keep Stalker authentication data in a media session.
                if stream.m3u_account.account_type == M3UAccount.Types.STALKER:
                    headers = {}
                return (stream.id, profile, url, headers), None
            except Exception as exc:  # noqa: BLE001 - redact provider URLs
                logger.warning(
                    "VPNRedirect [%s] stream=%s profile=%s resolve_error=%s",
                    client_id,
                    stream.id,
                    profile.id,
                    type(exc).__name__,
                )
            finally:
                if validate:
                    release_profile_slot(profile.id, redis)
    return None, failure


def mint(channel, client_id, user, ip, agent, redis):
    """A new channel request always gets a fresh private redirect."""
    started = time.monotonic()
    if not ip:
        return HttpResponse(status=503)
    if user and not check_user_stream_limits(
        user, client_id, media_id=str(channel.uuid)
    ):
        return HttpResponse(status=429)
    allowed = get_allowed_m3u_profiles(user) if user else None
    candidates = relay.ordered_candidates(channel, redis, allowed)
    try:
        source, failure = _select_source(candidates, client_id, agent, redis)
        if not source:
            return HttpResponse(status=failure)
        stream_id, profile, url, headers = source
        session = {
            "channel": str(channel.uuid),
            "stream": stream_id,
            "profile": profile.id,
            "user": user.pk if user else None,
            "ip": ip,
            "client": client_id,
            "url": url,
            "headers": headers,
            "attempt": 0,
        }
        token = secrets.token_urlsafe(24)
        redis.set(f"vpn:session:{token}", json.dumps(session), ex=SESSION_TTL)
    except Exception as exc:  # noqa: BLE001 - redact provider credentials at the boundary
        logger.warning(
            "VPNRedirect [%s] resolve_error=%s", client_id, type(exc).__name__
        )
        return HttpResponse(status=503)
    # Correlate players that retry the original channel URL instead of the 302.
    viewer = salted_hmac(
        "vpn-viewer", f"{ip}|{agent}|{session['user']}|{channel.uuid}"
    ).hexdigest()[:12]
    logger.info(
        "VPNRedirect [%s] viewer=%s channel=%s stream=%s profile=%s link=%.3fs",
        client_id,
        viewer,
        channel.uuid,
        stream_id,
        profile.id,
        time.monotonic() - started,
    )
    response = HttpResponseRedirect(f"/proxy/ts/vpn/{token}.ts")
    response["Cache-Control"] = "private, no-store"
    return response


def _close(proc):
    proc.stdin.close()
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=1)
    finally:
        proc.stdout.close()
        proc.stderr.close()


def _exchange(proc, grant, timeout):
    with gevent.Timeout(timeout, TimeoutError):
        with FileObjectPosix(proc.stdin.fileno(), "wb", close=False) as writer:
            writer.write(json.dumps(grant).encode() + b"\n")
        with FileObjectPosix(proc.stdout.fileno(), "rb", close=False) as reader:
            return reader.readline()


def _launch(session, ticket, connection):
    proc = posix_spawn_proc(["vpn-redirect"], new_session=False)
    try:
        grant = {
            "ticket": ticket,
            "client": connection,
            "url": session["url"],
            "headers": session["headers"],
        }
        if _exchange(proc, grant, timeout=5) != b"ready\n":
            raise RuntimeError("Transport unavailable")
        return proc
    except BaseException:
        _close(proc)
        raise


def _watch(proc, redis, key, lease, client_id):
    """Drain diagnostics and maintain viewer accounting even during a long silence."""
    sent = 0
    try:
        with FileObjectPosix(proc.stderr.fileno(), "rb", close=False) as diagnostics:

            def drain():
                nonlocal sent
                for line in diagnostics:
                    if line.startswith(b"bytes="):
                        sent = int(line[6:])
                    if line.startswith(b"VPNRedirect "):
                        logger.info("%s", line.decode(errors="replace").rstrip())

            logs = gevent.spawn(drain)
            try:
                while True:
                    logs.join(timeout=relay.HEARTBEAT_SECONDS)
                    if logs.ready():
                        return logs.successful() and sent > 0
                    if redis.exists(relay.stop_key(client_id)):
                        return False
                    lease.reacquire()
                    redis.expire(key, SESSION_TTL)
                    client = relay.client_key(client_id)
                    redis.hset(client, mapping={"bytes": sent})
                    redis.expire(client, relay.CLIENT_KEY_TTL)
            finally:
                logs.kill()
    except Exception as exc:  # noqa: BLE001 - redact provider credentials at the boundary
        logger.warning(
            "VPNRedirect [%s] monitor_error=%s", client_id, type(exc).__name__
        )
    finally:
        _close(proc)


def _serve(session, key, client_ip, request_headers, redis, lease):
    requested = time.time()
    agent = request_headers.get("User-Agent")
    client_id = session["client"]
    user = None
    if session["user"] is not None:
        user = User.objects.filter(pk=session["user"], is_active=True).first()
        if not user:
            return HttpResponse(status=403)
    channel = (
        Channel.objects.select_related("override")
        .filter(uuid=session["channel"])
        .first()
    )
    stream_profile = channel.get_stream_profile() if channel else None
    if not is_vpn_redirect_profile(stream_profile):
        return HttpResponse(status=410)
    allowed = get_allowed_m3u_profiles(user) if user else None
    candidates = relay.ordered_candidates(channel, redis, allowed)
    profile = next(
        (
            p
            for stream, profiles in candidates
            if stream.id == session["stream"]
            for p in profiles
            if p.id == session["profile"]
        ),
        None,
    )
    if not profile:
        return HttpResponse(status=403)
    if user and not check_user_stream_limits(
        user, client_id, media_id=session["channel"]
    ):
        return HttpResponse(status=429)
    # Some players retry the private media URL directly instead of the channel.
    if (
        session.get("ended")
        and profile.m3u_account.account_type == M3UAccount.Types.STALKER
    ):
        source, failure = _select_source(candidates, client_id, agent, redis)
        if not source:
            return HttpResponse(status=failure)
        # A slow portal may have outlived the lock. Never overwrite a newer owner.
        lease.reacquire()
        stream_id, profile, url, headers = source
        session.update(stream=stream_id, profile=profile.id, url=url, headers=headers)
    if not reserve_profile_slot(profile, redis)[0]:
        return HttpResponse(status=503)

    def release():
        try:
            release_profile_slot(profile.id, redis)
        finally:
            redis.delete(relay.client_key(client_id))

    try:
        session["attempt"] += 1
        previous = session.pop("ended", None)
        redis.set(key, json.dumps(session), ex=SESSION_TTL)
        connection = f"{client_id}/{session['attempt']}"
        logger.info(
            "VPNRedirect [%s] stream=%s player_retry_delay=%s",
            connection,
            session["stream"],
            f"{requested - previous:.3f}s" if previous else "initial",
        )
        upstream = SimpleNamespace(stream_id=session["stream"], profile_id=profile.id)
        relay._register(
            redis, client_id, session["channel"], upstream, user, client_ip, agent
        )
        redis.hset(
            relay.client_key(client_id), mapping={"vpn_profile_id": stream_profile.pk}
        )
        ticket = secrets.token_hex(16)
        media = session
        if profile.m3u_account.account_type == M3UAccount.Types.STALKER:
            # Read the actual media request on every attempt, including retries
            # of a cached URL. Never merge Stalker or session headers into it.
            media = {**session, "headers": _player_headers(request_headers)}
            logger.info(
                "VPNRedirect [%s] media_headers=player fields=%s",
                connection,
                ",".join(sorted(media["headers"])),
            )
        proc = _launch(media, ticket, connection)
    except BaseException:
        release()
        raise

    def finish_session(delivered):
        if not lease.owned():
            return
        if (
            profile.m3u_account.account_type == M3UAccount.Types.STALKER
            and not delivered
        ):
            # A rejected Stalker link must not be offered on the next request.
            redis.delete(key)
            return
        session["ended"] = time.time()
        redis.set(key, json.dumps(session), ex=SESSION_TTL)

    def supervise():
        delivered = False
        try:
            delivered = _watch(proc, redis, key, lease, client_id)
        finally:
            try:
                release()
                finish_session(delivered)
            finally:
                lease.release()

    # The lock crosses greenlets, hence thread_local=False at creation.
    gevent.spawn(supervise)
    response = HttpResponse(content_type="video/mp2t")
    response["X-Accel-Redirect"] = f"/_vpn/{ticket}"
    return response


@require_safe
def playback(request, token):
    redis = ProxyServer.get_instance().redis_client
    key = f"vpn:session:{token}"
    lease = redis.lock(f"vpn:lock:{token}", timeout=LEASE_TTL, thread_local=False)
    ip = get_client_ip(request)
    try:
        # Allow a rapid retry to catch the previous connection releasing its slot.
        if not lease.acquire(blocking_timeout=0.5):
            return HttpResponse(status=409)
        handed_off = False
        try:
            raw = redis.get(key)
            if not raw:
                return HttpResponse(status=410)
            session = json.loads(raw)
            if not ip or session["ip"] != ip:
                return HttpResponse(status=403)
            if request.method == "HEAD":
                return HttpResponse(content_type="video/mp2t")
            result = _serve(session, key, ip, request.headers, redis, lease)
            handed_off = result.has_header("X-Accel-Redirect")
            return result
        finally:
            if not handed_off:
                lease.release()
    except Exception as exc:  # noqa: BLE001 - redact provider credentials at the boundary
        logger.warning("VPNRedirect setup_error=%s", type(exc).__name__)
        return HttpResponse(status=503)
    finally:
        close_old_connections()
