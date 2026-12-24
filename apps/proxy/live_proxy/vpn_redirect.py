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
from apps.proxy.utils import check_user_stream_limits
from core.models import is_vpn_redirect_profile
from dispatcharr.utils import get_client_ip

from . import relay
from .server import ProxyServer
from .slot_release import redis_getdel
from .utils import get_logger, posix_spawn_proc

logger = get_logger()
SESSION_TTL = 90  # Idle time allowed for the player to reconnect.
LEASE_TTL = 30
CHANNEL_RETRY_TTL = 10  # UHF reopens the original channel URL after a disconnect.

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


def _retry_key(channel, stream, profile, user, ip, agent):
    account = stream.m3u_account
    if account.account_type != M3UAccount.Types.STALKER:
        return None
    # A changed source, credential or player must get its own Stalker link.
    identity = [
        user.pk if user else None,
        ip,
        agent,
        str(channel.uuid),
        stream.id,
        profile.id,
        account.pk,
        account.server_url,
        (account.custom_properties or {}).get("mac"),
        (stream.custom_properties or {}).get("cmd"),
        profile.search_pattern,
        profile.replace_pattern,
    ]
    digest = salted_hmac(
        "vpn-retry", json.dumps(identity), algorithm="sha256"
    ).hexdigest()
    return f"vpn:retry:{digest}"


def _claim_retry(redis, retry_key):
    """Only one channel request can reclaim a recently finished session."""
    if not retry_key:
        return None
    token = relay._text(redis_getdel(redis, retry_key))
    if not token:
        return None
    raw = redis.get(f"vpn:session:{token}")
    if not raw:
        return None
    session = json.loads(raw)
    if session.get("retry_key") != retry_key or not session.get("ended"):
        return None
    return token, session


def _redirect(token):
    response = HttpResponseRedirect(f"/proxy/ts/vpn/{token}.ts")
    response["Cache-Control"] = "private, no-store"
    return response


def mint(channel, client_id, user, ip, agent, redis):
    """Resolve once. A player that never follows the 302 consumes no media slot."""
    started = time.monotonic()
    allowed = get_allowed_m3u_profiles(user) if user else None
    candidates = relay.ordered_candidates(channel, redis, allowed)
    if not candidates or not ip:
        return HttpResponse(status=503)
    stream, profiles = candidates[0]
    profile = profiles[0]
    try:
        retry_key = _retry_key(channel, stream, profile, user, ip, agent)
        retry = _claim_retry(redis, retry_key)
        if retry:
            token, previous = retry
            logger.info(
                "VPNRedirect [%s] channel_retry session=%s stream=%s link_reused=true lookup=%.3fs",
                client_id,
                previous["client"],
                stream.id,
                time.monotonic() - started,
            )
            return _redirect(token)
        url, headers = relay._resolve_url(stream, profile, agent)
        if relay._is_hls(url, ""):
            return HttpResponse(status=415)
        session = {
            "channel": str(channel.uuid),
            "stream": stream.id,
            "profile": profile.id,
            "user": user.pk if user else None,
            "ip": ip,
            "client": client_id,
            "url": url,
            # Stalker authentication is only needed to obtain the link.
            # Do not persist portal credentials in the media session.
            "headers": {}
            if stream.m3u_account.account_type == M3UAccount.Types.STALKER
            else headers,
            "attempt": 0,
            "retry_key": retry_key,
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
        stream.id,
        profile.id,
        time.monotonic() - started,
    )
    return _redirect(token)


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


def _launch(session, ticket, connection):
    proc = posix_spawn_proc(["vpn-redirect"], new_session=False)
    try:
        grant = {
            "ticket": ticket,
            "client": connection,
            "url": session["url"],
            "headers": session["headers"],
        }
        with gevent.Timeout(5, TimeoutError):
            with FileObjectPosix(proc.stdin.fileno(), "wb", close=False) as writer:
                writer.write(json.dumps(grant).encode() + b"\n")
            with FileObjectPosix(proc.stdout.fileno(), "rb", close=False) as reader:
                if reader.readline() != b"ready\n":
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
    profile = next(
        (
            p
            for stream, profiles in relay.ordered_candidates(channel, redis, allowed)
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
            f"{time.time() - previous:.3f}s" if previous else "initial",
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
        retry_key = session.get("retry_key")
        if retry_key and not delivered:
            # A rejected Stalker link must not be offered on the next request.
            redis.delete(key)
            return
        session["ended"] = time.time()
        redis.set(key, json.dumps(session), ex=SESSION_TTL)
        if retry_key:
            token = key.removeprefix("vpn:session:")
            redis.set(retry_key, token, ex=CHANNEL_RETRY_TTL)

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
