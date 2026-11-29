import logging
import time
from typing import Optional
from urllib.parse import urlsplit

import requests
import spotipy
from requests.adapters import HTTPAdapter
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyClientCredentials
from urllib3.util.retry import Retry

from library_manager.models import Artist, TrackingTier

from . import spotify_gate
from .downloader import SpotifyPlaylistClient
from .spotify_auth_helper import get_spotify_oauth_credentials
from .spotify_gate import (
    MAX_VALID_RETRY_AFTER_SECONDS,
    Admission,
    SpotifyGateDeferred,
    get_priority,
)

logger = logging.getLogger(__name__)

# Global flag to enable/disable rate limiting (can be disabled for testing)
RATE_LIMITING_ENABLED = True

# Log API call stats every N calls
_API_CALL_LOG_INTERVAL = 50
_api_call_count = 0  # Thread-local would be better but this is single-worker

# Maximum time (in seconds) to wait for a Spotify rate limit retry
# If Spotify asks for longer, we fail fast and let the task reschedule
MAX_RATE_LIMIT_WAIT_SECONDS = 300  # 5 minutes


class SpotifyRateLimitError(Exception):
    """Raised when Spotify rate limit exceeds our maximum wait threshold."""

    def __init__(self, message: str, retry_after_seconds: int):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class LimitedRetry(Retry):
    """Custom retry class that fails fast on excessive rate limit waits.

    Spotify sometimes returns Retry-After headers of 6+ hours. Rather than
    blocking for that long (holding locks and memory), we fail fast after
    a configurable maximum wait time. This allows tasks to release resources
    and reschedule themselves.
    """

    def get_retry_after(self, response):
        """Override to cap the retry-after time."""
        retry_after = super().get_retry_after(response)
        # Only absurd values are rejected; a valid multi-hour quota delay is
        # preserved (the gate persists the full server Retry-After).
        if retry_after is not None and retry_after > MAX_VALID_RETRY_AFTER_SECONDS:
            logger.warning(
                f"Spotify rate limit requests {retry_after}s wait, "
                f"exceeds validation max of {MAX_VALID_RETRY_AFTER_SECONDS}s"
            )
            raise SpotifyRateLimitError(
                f"Spotify rate limit ({retry_after}s) exceeds maximum valid "
                f"Retry-After ({MAX_VALID_RETRY_AFTER_SECONDS}s)",
                retry_after_seconds=int(retry_after),
            )
        return retry_after


class RateLimitedHTTPAdapter(HTTPAdapter):
    """HTTP adapter that enforces global Spotify API rate limits.

    Before each request, checks the global rate limit state and waits if
    necessary. After each request, records the call for tracking.

    This ensures all Spotify API calls across all workers respect a shared
    rate limit, preventing the aggressive rate limiting that results in
    multi-hour bans.
    """

    def send(self, request, *args, **kwargs):
        """Send a request through the shared gate.

        The gate reserves a permit in a short DB transaction before the send;
        no transaction or advisory lock is held across the network call or
        any sleep. A gate failure fails closed (no unchecked send).
        """
        if not (RATE_LIMITING_ENABLED and "api.spotify.com" in request.url):
            return super().send(request, *args, **kwargs)

        admission = self._admit()
        try:
            response = super().send(request, *args, **kwargs)
        except BaseException:
            spotify_gate.finish(admission)
            raise

        self._record(admission, response)
        return response

    def _admit(self) -> Admission:
        """Reserve a permit, waiting once outside the lock if necessary."""
        priority = get_priority()
        admission = spotify_gate.reserve(priority)
        if not admission.admitted:
            # Sleep outside the gate transaction, then re-check once.
            time.sleep(admission.wait_seconds)
            admission = spotify_gate.reserve(priority)
            if not admission.admitted:
                raise SpotifyGateDeferred(
                    "Spotify request still not admitted after waiting; "
                    "stop this job and retry later",
                    retry_after_seconds=int(admission.wait_seconds),
                )
        return admission

    def _record(self, admission: Admission, response) -> None:
        """Release the permit and record any shared 429 block."""
        global _api_call_count
        reason = None
        retry_after = None
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            try:
                body = response.json()
                reason = (body.get("error") or {}).get("reason")
            except (ValueError, AttributeError, TypeError):
                reason = None
            # Never log full URLs: query strings and catalog IDs are private.
            host = (
                urlsplit(response.request.url).netloc if response.request else "unknown"
            )
            logger.warning(
                "[SPOTIFY API] 429 Rate Limited! host: %s, reason: %s, Retry-After: %s",
                host,
                reason,
                retry_after,
            )
        else:
            _api_call_count += 1

        spotify_gate.finish(
            admission,
            status_code=response.status_code,
            retry_after=retry_after,
            reason=reason,
        )


def create_limited_session() -> requests.Session:
    """Create a requests session with rate-limit-aware retry configuration.

    Uses RateLimitedHTTPAdapter which:
    1. Enforces global rate limits before each request (shared across workers)
    2. Records each API call for tracking
    3. Fails fast if rate limited, allowing tasks to reschedule
    """
    session = requests.Session()

    # urllib3 retries are disabled: a retry under the same reservation would
    # send an un-admitted request. Any retry must re-enter send() and reserve
    # a fresh permit.
    retry = Retry(total=0, status_forcelist=[], backoff_factor=0)

    adapter = RateLimitedHTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    return session


class PublicSpotifyClient:
    """Spotify client using Client Credentials flow (app-level auth).

    This client uses separate rate limit buckets from OAuth clients, making it
    ideal for public metadata operations like fetching track info, album details,
    and artist data. Does NOT support private playlist access.

    Rate limits are per-app rather than per-user, providing better throughput
    for bulk operations that don't require user authorization.

    Uses a custom session with LimitedRetry to fail fast on excessive rate limits.
    """

    _instance: Optional["PublicSpotifyClient"] = None

    def __new__(cls) -> "PublicSpotifyClient":
        """Singleton pattern to reuse the same client instance."""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized = True

        from src.app_settings.registry import get_setting_with_default

        client_id = get_setting_with_default("spotipy_client_id", "") or ""
        client_secret = get_setting_with_default("spotipy_client_secret", "") or ""

        # Only initialize if credentials are available
        if not client_id or not client_secret:
            logger.warning(
                "SPOTIPY_CLIENT_ID or SPOTIPY_CLIENT_SECRET not configured - "
                "PublicSpotifyClient will not be functional"
            )
            self.sp = None
            return

        logger.info("[SPOTIFY INIT] Initializing PublicSpotifyClient...")
        client_credentials_manager = SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            cache_handler=MemoryCacheHandler(),
        )
        # Use custom session with rate-limit-aware retry
        self.sp = spotipy.Spotify(
            client_credentials_manager=client_credentials_manager,
            requests_session=create_limited_session(),
        )
        logger.info("[SPOTIFY INIT] ✓ PublicSpotifyClient ready")

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton instance (useful for testing or token refresh)."""
        cls._instance = None


class OAuthSpotifyClient:
    """Spotify client using OAuth flow (user-level auth).

    This client supports private playlist access and user-specific operations.
    Falls back to Client Credentials if no OAuth token is available.

    Use this client ONLY for operations that require user authorization:
    - Private playlist access
    - User profile operations
    - Library modifications

    Uses a custom session with LimitedRetry to fail fast on excessive rate limits.
    """

    _instance: Optional["OAuthSpotifyClient"] = None

    def __new__(cls) -> "OAuthSpotifyClient":
        """Singleton pattern to reuse the same client instance."""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized = True

        logger.info("[SPOTIFY INIT] Initializing OAuthSpotifyClient...")
        oauth_creds = get_spotify_oauth_credentials()

        if oauth_creds:
            logger.info("[SPOTIFY INIT] Using OAuth token for OAuthSpotifyClient")
            # Use custom session with rate-limit-aware retry
            self.sp = spotipy.Spotify(
                auth=oauth_creds["access_token"],
                requests_session=create_limited_session(),
            )
            self.is_oauth = True
        else:
            logger.info(
                "[SPOTIFY INIT] No OAuth token, falling back to client credentials"
            )
            # Fall back to client credentials (public access only)
            from src.app_settings.registry import get_setting_with_default

            client_credentials_manager = SpotifyClientCredentials(
                client_id=get_setting_with_default("spotipy_client_id", "") or "",
                client_secret=get_setting_with_default("spotipy_client_secret", "")
                or "",
                cache_handler=MemoryCacheHandler(),
            )
            self.sp = spotipy.Spotify(
                client_credentials_manager=client_credentials_manager,
                requests_session=create_limited_session(),
            )
            self.is_oauth = False
        logger.info("[SPOTIFY INIT] ✓ OAuthSpotifyClient ready")

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton instance (for token refresh)."""
        cls._instance = None

    def refresh_token(self) -> Optional[spotipy.Spotify]:
        """Refresh OAuth token and reinitialize the client.

        Forces a refresh of the stored token so callers that hit a 401 don't
        get the same expired access_token back from the DB cache. Returns the
        newly-constructed Spotipy client so callers can update any captured
        references (the singleton's ``.sp`` is replaced — outside references
        do not auto-update).

        Returns:
            The new spotipy.Spotify instance on success, None on failure.
        """
        oauth_creds = get_spotify_oauth_credentials(force_refresh=True)
        if oauth_creds:
            self.sp = spotipy.Spotify(
                auth=oauth_creds["access_token"],
                requests_session=create_limited_session(),
            )
            self.is_oauth = True
            return self.sp
        return None


# Backwards compatibility alias
class SpotifyClient(OAuthSpotifyClient):
    """Legacy alias for OAuthSpotifyClient. Prefer using OAuthSpotifyClient directly."""

    pass


def track_artists_in_playlist(playlist_url: str, task_id: Optional[str] = None) -> None:
    """Mark all primary artists in a playlist as tracked."""
    # Use OAuth client for playlist access (may be private)
    oauth_client = OAuthSpotifyClient()
    # Use public client for any metadata operations
    public_client = PublicSpotifyClient()
    client = SpotifyPlaylistClient(oauth_client.sp, public_client=public_client.sp)
    playlist = client.get_playlist(playlist_url)
    # pp(playlist)
    artists_to_track = []
    for track in playlist["tracks"]["items"]:
        from library_manager.validators import is_local_track

        # Skip local files - they're user-uploaded and have no Spotify metadata
        if is_local_track(track["track"]):
            print(
                f"Skipping local file '{track['track']['name']}' - cannot track artists from local files"
            )
            continue
        if len(track["track"]["artists"]) == 0:
            print(
                f"Skipping track {track['track']['name']}('{track['track']['uri']}') due to lack of artists"
            )
            print(track["track"])
            continue
        primary_artist = track["track"]["artists"][0]
        if primary_artist["id"] is None:
            print(
                f"Skipping track {track['track']['name']}('{track['track']['uri']}') due to being placeholder artist"
            )
            print(primary_artist)
            continue
        from library_manager.validators import extract_spotify_id_from_uri

        # Extract base62 Spotify ID from URI/URL (avoids hex encoding)
        primary_artist_gid = extract_spotify_id_from_uri(primary_artist["id"])
        if not primary_artist_gid:
            print(f"Skipping artist with invalid ID format: {primary_artist['id']}")
            continue

        primary_artist_info = {
            "name": (primary_artist.get("name") or "Unknown Artist").strip(),
            "gid": primary_artist_gid,
            "tracking_tier": TrackingTier.TRACKED,
        }
        if primary_artist_info not in artists_to_track:
            artists_to_track.append(primary_artist_info)

    for artist_info in artists_to_track:
        artist_gid = artist_info["gid"]
        # Get or create artist
        try:
            artist = Artist.objects.get(gid=artist_gid)
            # Update existing artist
            artist.name = artist_info["name"]
            artist.tracking_tier = max(
                artist.tracking_tier, artist_info["tracking_tier"]
            )
            artist.save()
        except Artist.DoesNotExist:
            Artist.objects.create(**artist_info)

    print(f"ensured {len(artists_to_track)} artists were tracked")
