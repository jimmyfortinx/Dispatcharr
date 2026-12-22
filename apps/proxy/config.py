"""Shared configuration between proxy types"""
import os
import time
from django.db import connection

def _seconds_by_id(value):
    """Parse ``"63:15,71:5"`` into ``{63: 15.0, 71: 5.0}``; bad entries are skipped."""
    result = {}
    for item in (value or "").split(","):
        key, _, seconds = item.partition(":")
        try:
            result[int(key.strip())] = float(seconds)
        except ValueError:
            continue
    return result


class BaseConfig:
    DEFAULT_USER_AGENT = 'VLC/3.0.20 LibVLC/3.0.20' # Will only be used if connection to settings fail
    CHUNK_SIZE = 8192
    CLIENT_POLL_INTERVAL = 0.1
    MAX_RETRIES = 3
    STREAM_RETRY_TIMEOUT = 3
    RETRY_WINDOW_SECONDS = 1800  # Reset retry counter after this long without a failure
    STABLE_CONNECTION_THRESHOLD = 30  # Seconds of uptime before switch rotation state resets
    RETRY_WAIT_INTERVAL = 0.5  # seconds to wait between retries
    # Fallback when proxy_settings is unavailable. Prefer get_connection_timeout().
    CONNECTION_TIMEOUT = 10
    # Fallback when proxy_settings is unavailable. Prefer get_stream_startup_timeout().
    STREAM_STARTUP_TIMEOUT = 8
    MAX_STREAM_SWITCHES = 10  # Maximum number of stream switch attempts before giving up
    FAILOVER_ROTATION_COOLDOWN = 60 # Wait this long after exhausting all streams before wrapping back to the top.
    BUFFER_CHUNK_SIZE = 188 * 1361  # ~256KB
    BUFFERING_TIMEOUT = 15  # Seconds to wait for buffering before switching streams
    BUFFER_SPEED = 0.95 # Speeds just under realtime are often stable enough; avoid thrashing at ~0.99x.

    # Cache for proxy settings (class-level, shared across all instances).
    # Backed by CoreSettings Redis group cache; this local copy avoids Redis
    # chatter inside the proxy hot path. Cleared when proxy_settings is saved.
    _proxy_settings_cache = None
    _proxy_settings_cache_time = 0
    _proxy_settings_cache_ttl = 10  # Cache for 10 seconds

    @classmethod
    def clear_proxy_settings_cache(cls):
        """Drop process-local proxy settings (called on CoreSettings invalidate)."""
        cls._proxy_settings_cache = None
        cls._proxy_settings_cache_time = 0

    @classmethod
    def get_proxy_settings(cls):
        """Get proxy settings from CoreSettings JSON data with fallback to defaults (cached)"""
        # Check if cache is still valid
        now = time.time()
        if cls._proxy_settings_cache is not None and (now - cls._proxy_settings_cache_time) < cls._proxy_settings_cache_ttl:
            return cls._proxy_settings_cache

        # Cache miss or expired - fetch from database
        try:
            from core.models import CoreSettings
            settings = CoreSettings.get_proxy_settings()
            cls._proxy_settings_cache = settings
            cls._proxy_settings_cache_time = now
            return settings

        except Exception:
            # Return defaults if database query fails
            return {
                "buffering_timeout": 15,
                "buffering_speed": 1.0,
                "advanced_stream_analysis": True,
                "redis_chunk_ttl": 60,
                "channel_shutdown_delay": 0,
                "channel_init_grace_period": 60,
                "channel_client_wait_period": 5,
                "connection_ready_chunks": 16,
                "min_stable_time_before_reconnect": 10,
                "new_client_behind_seconds": 6,
                "init_min_buffer_seconds": 2,
                "init_buffer_max_wait_seconds": 3,
                "stream_startup_timeout": 8,
                "connection_timeout": 10,
                "validate_redirect_urls": True,
                "max_retries": 3,
                "stream_retry_timeout": 3,
            }

        finally:
            # Always close the connection after reading settings
            try:
                connection.close()
            except Exception:
                pass

    @classmethod
    def get_redis_chunk_ttl(cls):
        """Get Redis chunk TTL from database or default"""
        settings = cls.get_proxy_settings()
        return settings.get("redis_chunk_ttl", 60)

    @property
    def REDIS_CHUNK_TTL(self):
        return self.get_redis_chunk_ttl()

class HLSConfig(BaseConfig):
    MIN_SEGMENTS = 12
    MAX_SEGMENTS = 16
    WINDOW_SIZE = 12
    INITIAL_SEGMENTS = 3
    INITIAL_CONNECTION_WINDOW = 10
    CLIENT_TIMEOUT_FACTOR = 1.5
    CLIENT_CLEANUP_INTERVAL = 10
    FIRST_SEGMENT_TIMEOUT = 5.0
    INITIAL_BUFFER_SECONDS = 25.0
    MAX_INITIAL_SEGMENTS = 10
    BUFFER_READY_TIMEOUT = 30.0

class TSConfig(BaseConfig):
    """Configuration settings for TS proxy"""

    # Buffer settings
    INITIAL_BEHIND_CHUNKS = 4  # How many chunks behind to start a client (4 chunks = ~1MB)
    CHUNK_BATCH_SIZE = 5       # How many chunks to fetch in one batch
    NEW_CLIENT_BEHIND_SECONDS = 6  # Start new clients this many seconds behind live (0 = start at live)
    # Advanced stream analysis init: wait for at least this much stream time before promoting.
    INIT_MIN_BUFFER_SECONDS = 2
    # After min is met, wait this long (wall clock) for the full New Client Buffer.
    INIT_BUFFER_MAX_WAIT_SECONDS = 3
    KEEPALIVE_INTERVAL = 0.5   # Seconds between keepalive packets when at buffer head
    # Chunk read timeout
    CHUNK_TIMEOUT = 5        # Seconds to wait for each chunk read

    # Streaming settings
    TARGET_BITRATE = 8000000   # Target bitrate (8 Mbps)
    STREAM_TIMEOUT = 20        # Disconnect after this many seconds of no data
    HEALTH_CHECK_INTERVAL = 5  # Check stream health every N seconds

    # Resource management
    CLEANUP_INTERVAL = 60  # Check for inactive channels every 60 seconds

    # Client tracking settings
    CLIENT_RECORD_TTL = 60  # How long client records persist in Redis (seconds). Client will be considered MIA after this time.
    CLEANUP_CHECK_INTERVAL = 1  # How often to check for disconnected clients (seconds)
    CLIENT_HEARTBEAT_INTERVAL = 5  # How often to send client heartbeats (seconds)
    GHOST_CLIENT_MULTIPLIER = 10.0  # How many heartbeat intervals before client considered ghost (10 = 50s, must exceed STREAM_TIMEOUT + FAILOVER_GRACE_PERIOD = 40s)
    CLIENT_WAIT_TIMEOUT = 60  # Seconds to wait for channel to become ready

    # Native HLS output (code-level; not DB / UI Proxy Settings)
    HLS_SEGMENT_DURATION = 4  # Target segment length in seconds
    # Floor for HLS segment Redis TTL sizing (not the advertised playlist
    # length; the playlist tracks surviving Redis chunks).
    HLS_WINDOW_SIZE = 10
    # Pull-based HLS clients: treat as ghost after this many missed segment
    # intervals with no playlist/segment poll (3 x 4s = 12s). Matches the
    # spirit of the legacy hls_proxy CLIENT_TIMEOUT_FACTOR approach.
    HLS_CLIENT_GHOST_SEGMENTS = 3

    # Relay profile (code-level): one upstream connection per viewer, passed
    # through as received. Dispatcharr only watches the bytes.
    RELAY_CONNECT_TIMEOUT = 5         # Seconds to open the upstream connection
    RELAY_NO_DATA_SECONDS = 5         # No byte from upstream for this long: dead
    # Per M3U account override of RELAY_NO_DATA_SECONDS, for providers that pause
    # then send a burst. Env: RELAY_NO_DATA_SECONDS_BY_ACCOUNT="<account id>:<seconds>,..."
    RELAY_NO_DATA_SECONDS_BY_ACCOUNT = _seconds_by_id(
        os.environ.get("RELAY_NO_DATA_SECONDS_BY_ACCOUNT")
    )
    RELAY_PAUSE_LOG_SECONDS = 3       # Log a pause this long when data comes back on the same connection
    RELAY_STALL_RETRY_WINDOW_SECONDS = 30  # A stall reopens the same stream first; a second stall within this window moves on
    RELAY_TRIM_REWIND = True          # Drop the part of a reconnect burst the player already got (same stream)
    RELAY_MAX_REWIND_SECONDS = 60     # A bigger clock gap is another clock: nothing dropped, no rewind counted
    RELAY_TRIM_MAX_SECONDS = 3        # Stop dropping after this long and pass the rest through
    RELAY_CLOCK_FROZEN_SECONDS = 15   # Bytes arrive but the PCR clock does not move: dead
    RELAY_DEAD_STREAM_TTL = 120       # Seconds a dead stream is tried last on reconnect
    RELAY_START_BUDGET_SECONDS = 20   # Time to find a stream that opens
    RELAY_RECONNECT_BUDGET_SECONDS = 15  # Time to reopen after the provider closes, player kept
    RELAY_SHORT_SESSION_SECONDS = 10  # An upstream that closes sooner counts as short
    RELAY_MAX_SHORT_SESSIONS = 3      # Short sessions in a row before moving to the next stream
    RELAY_SLOW_WINDOW_SECONDS = 30    # Window for the "slower than real time" check
    RELAY_SLOW_RATIO = 0.9            # Media seconds per wall second under this: log it
    RELAY_READ_SIZE = 64 * 1024       # Bytes per upstream read
    RELAY_START_WAIT_SECONDS = 2      # Open wait before answering the player with keepalives
    RELAY_KEEPALIVE_SECONDS = 1       # TS null packets this often while no data is ready
    RELAY_GIVE_UP_SECONDS = 60        # End the player connection after this long without data
    RELAY_RETRY_DELAY_SECONDS = 2     # Pause between reconnect attempts that found nothing
    RELAY_FORWARD_PLAYER_USER_AGENT = True  # Send the player's User-Agent to the provider

    # Stream health and recovery settings
    MAX_HEALTH_RECOVERY_ATTEMPTS = 2     # Maximum times to attempt recovery for a single stream
    FAILOVER_GRACE_PERIOD = 20           # Extra time (seconds) to allow for stream switching before disconnecting clients
    URL_SWITCH_TIMEOUT = 20   # Max time allowed for a stream switch operation
    MAX_KEEPALIVE_DURATION = 300         # Keepalive packets prevent _is_timeout() from firing, so without this a permanently failed stream holds clients open indefinitely.



    # Database-dependent settings with fallbacks
    @classmethod
    def get_channel_shutdown_delay(cls):
        """Get channel shutdown delay from database or default"""
        settings = cls.get_proxy_settings()
        configured = settings.get("channel_shutdown_delay", 5)
        if configured == 0:
            return max(settings.get("channel_init_grace_period", 5), 5)
        return configured

    @classmethod
    def get_buffering_timeout(cls):
        """Get buffering timeout from database or default"""
        settings = cls.get_proxy_settings()
        return settings.get("buffering_timeout", 15)

    @classmethod
    def get_buffering_speed(cls):
        """Get buffering speed threshold from database or default"""
        settings = cls.get_proxy_settings()
        configured = settings.get("buffering_speed", 0.95)
        if configured == 1.0:
            return 0.95
        return configured

    @classmethod
    def get_advanced_stream_analysis(cls):
        """Use MPEG-TS stream analysis instead of FFmpeg speed."""
        settings = cls.get_proxy_settings()
        return bool(settings.get("advanced_stream_analysis", True))

    @classmethod
    def get_channel_init_grace_period(cls):
        """Max seconds to wait for initial buffer fill during channel startup."""
        settings = cls.get_proxy_settings()
        return settings.get("channel_init_grace_period", 60)

    @classmethod
    def get_channel_client_wait_period(cls):
        """Seconds to keep a ready channel alive waiting for the first client to connect."""
        settings = cls.get_proxy_settings()
        return settings.get("channel_client_wait_period", 5)

    @classmethod
    def get_connection_ready_chunks(cls):
        """Get how many chunks to buffer before clients start."""
        settings = cls.get_proxy_settings()
        return settings.get("connection_ready_chunks", 16)

    @classmethod
    def get_max_reconnect_attempts(cls):
        """Backward-compatible alias for get_max_retries()."""
        return cls.get_max_retries()

    @classmethod
    def get_min_stable_time_before_reconnect(cls):
        """Get stable time needed to reset reconnect budget."""
        settings = cls.get_proxy_settings()
        return settings.get("min_stable_time_before_reconnect", 10)

    @classmethod
    def get_init_min_buffer_seconds(cls):
        """Minimum stream-time seconds before advanced stream analysis channel init may promote."""
        settings = cls.get_proxy_settings()
        return settings.get("init_min_buffer_seconds", cls.INIT_MIN_BUFFER_SECONDS)

    @classmethod
    def get_init_buffer_max_wait_seconds(cls):
        """Wall-clock seconds to wait for full New Client Buffer after min is met."""
        settings = cls.get_proxy_settings()
        return settings.get(
            "init_buffer_max_wait_seconds", cls.INIT_BUFFER_MAX_WAIT_SECONDS
        )

    @classmethod
    def get_validate_redirect_urls(cls):
        """Whether Redirect mode probes the provider URL (HEAD/GET) before handing off."""
        settings = cls.get_proxy_settings()
        return bool(settings.get("validate_redirect_urls", True))

    @classmethod
    def get_stream_startup_timeout(cls):
        """Seconds without data from a newly connected stream before failover."""
        settings = cls.get_proxy_settings()
        return settings.get("stream_startup_timeout", cls.STREAM_STARTUP_TIMEOUT)

    @classmethod
    def get_connection_timeout(cls):
        """Seconds without data from an active stream before marking it unhealthy."""
        settings = cls.get_proxy_settings()
        return settings.get("connection_timeout", cls.CONNECTION_TIMEOUT)

    @classmethod
    def get_max_retries(cls):
        """Get maximum retry attempts from database or default"""
        settings = cls.get_proxy_settings()
        return settings.get("max_retries", 3)

    @classmethod
    def get_stream_retry_timeout(cls):
        """Get stream connection retry timeout from database or default"""
        settings = cls.get_proxy_settings()
        return settings.get("stream_retry_timeout", 3)

    # Dynamic property access for these settings
    @property
    def CHANNEL_SHUTDOWN_DELAY(self):
        return self.get_channel_shutdown_delay()

    @property
    def BUFFERING_TIMEOUT(self):
        return self.get_buffering_timeout()

    @property
    def BUFFERING_SPEED(self):
        return self.get_buffering_speed()

    @property
    def CHANNEL_INIT_GRACE_PERIOD(self):
        return self.get_channel_init_grace_period()

    @property
    def CONNECTION_READY_CHUNKS(self):
        return self.get_connection_ready_chunks()

    @property
    def MAX_RECONNECT_ATTEMPTS(self):
        return self.get_max_reconnect_attempts()

    @property
    def MIN_STABLE_TIME_BEFORE_RECONNECT(self):
        return self.get_min_stable_time_before_reconnect()

    @property
    def CHANNEL_CLIENT_WAIT_PERIOD(self):
        return self.get_channel_client_wait_period()

    @property
    def VALIDATE_REDIRECT_URLS(self):
        return self.get_validate_redirect_urls()

    @property
    def MAX_RETRIES(self):
        return self.get_max_retries()

    @property
    def STREAM_RETRY_TIMEOUT(self):
        return self.get_stream_retry_timeout()
