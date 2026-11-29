"""Tests for Spotify client architecture and SpotifyPlaylistClient."""

from unittest.mock import MagicMock, patch

import pytest
from downloader.downloader import SpotifyPlaylistClient
from downloader.spotipy_tasks import (
    MAX_VALID_RETRY_AFTER_SECONDS,
    LimitedRetry,
    OAuthSpotifyClient,
    PublicSpotifyClient,
    RateLimitedHTTPAdapter,
    SpotifyClient,
    SpotifyRateLimitError,
    create_limited_session,
)


class TestPublicSpotifyClient:
    """Tests for the PublicSpotifyClient class."""

    def setup_method(self) -> None:
        """Reset singleton before each test."""
        PublicSpotifyClient.reset()

    def teardown_method(self) -> None:
        """Reset singleton after each test."""
        PublicSpotifyClient.reset()

    @patch(
        "src.app_settings.registry.get_setting_with_default",
        side_effect=lambda k, d="": {
            "spotipy_client_id": "test_id",
            "spotipy_client_secret": "test_secret",
        }.get(k, d),
    )
    @patch("downloader.spotipy_tasks.create_limited_session")
    @patch("downloader.spotipy_tasks.SpotifyClientCredentials")
    @patch("downloader.spotipy_tasks.spotipy.Spotify")
    def test_uses_client_credentials(
        self,
        mock_spotify: MagicMock,
        mock_creds: MagicMock,
        mock_create_session: MagicMock,
        _mock_settings: MagicMock,
    ) -> None:
        """PublicSpotifyClient should use Client Credentials flow."""
        client = PublicSpotifyClient()

        mock_creds.assert_called_once()
        mock_spotify.assert_called_once()
        assert client.sp is not None

    @patch(
        "src.app_settings.registry.get_setting_with_default",
        side_effect=lambda k, d="": {
            "spotipy_client_id": "test_id",
            "spotipy_client_secret": "test_secret",
        }.get(k, d),
    )
    @patch("downloader.spotipy_tasks.create_limited_session")
    @patch("downloader.spotipy_tasks.SpotifyClientCredentials")
    @patch("downloader.spotipy_tasks.spotipy.Spotify")
    def test_singleton_pattern(
        self,
        mock_spotify: MagicMock,
        mock_creds: MagicMock,
        mock_create_session: MagicMock,
        _mock_settings: MagicMock,
    ) -> None:
        """PublicSpotifyClient should reuse the same instance."""
        client1 = PublicSpotifyClient()
        client2 = PublicSpotifyClient()

        assert client1 is client2
        assert mock_creds.call_count == 1

    @patch(
        "src.app_settings.registry.get_setting_with_default",
        side_effect=lambda k, d="": {
            "spotipy_client_id": "test_id",
            "spotipy_client_secret": "test_secret",
        }.get(k, d),
    )
    @patch("downloader.spotipy_tasks.create_limited_session")
    @patch("downloader.spotipy_tasks.SpotifyClientCredentials")
    @patch("downloader.spotipy_tasks.spotipy.Spotify")
    def test_reset_clears_singleton(
        self,
        mock_spotify: MagicMock,
        mock_creds: MagicMock,
        mock_create_session: MagicMock,
        _mock_settings: MagicMock,
    ) -> None:
        """PublicSpotifyClient.reset() should clear the singleton."""
        client1 = PublicSpotifyClient()
        PublicSpotifyClient.reset()
        client2 = PublicSpotifyClient()

        assert client1 is not client2
        assert mock_creds.call_count == 2


class TestOAuthSpotifyClient:
    """Tests for the OAuthSpotifyClient class."""

    def setup_method(self) -> None:
        """Reset singleton before each test."""
        OAuthSpotifyClient.reset()

    def teardown_method(self) -> None:
        """Reset singleton after each test."""
        OAuthSpotifyClient.reset()

    @patch("downloader.spotipy_tasks.create_limited_session")
    @patch("downloader.spotipy_tasks.get_spotify_oauth_credentials")
    @patch("downloader.spotipy_tasks.spotipy.Spotify")
    def test_uses_oauth_when_available(
        self,
        mock_spotify: MagicMock,
        mock_get_oauth: MagicMock,
        mock_create_session: MagicMock,
    ) -> None:
        """OAuthSpotifyClient should use OAuth token when available."""
        mock_get_oauth.return_value = {"access_token": "test_token"}
        mock_session = MagicMock()
        mock_create_session.return_value = mock_session

        client = OAuthSpotifyClient()

        mock_spotify.assert_called_once_with(
            auth="test_token", requests_session=mock_session
        )
        assert client.is_oauth is True

    @patch(
        "src.app_settings.registry.get_setting_with_default",
        side_effect=lambda k, d="": {
            "spotipy_client_id": "test_id",
            "spotipy_client_secret": "test_secret",
        }.get(k, d),
    )
    @patch("downloader.spotipy_tasks.create_limited_session")
    @patch("downloader.spotipy_tasks.get_spotify_oauth_credentials")
    @patch("downloader.spotipy_tasks.SpotifyClientCredentials")
    @patch("downloader.spotipy_tasks.spotipy.Spotify")
    def test_falls_back_to_client_credentials(
        self,
        mock_spotify: MagicMock,
        mock_creds: MagicMock,
        mock_get_oauth: MagicMock,
        mock_create_session: MagicMock,
        _mock_settings: MagicMock,
    ) -> None:
        """OAuthSpotifyClient should fall back to Client Credentials when no OAuth."""
        mock_get_oauth.return_value = None

        client = OAuthSpotifyClient()

        mock_creds.assert_called_once()
        assert client.is_oauth is False

    @patch("downloader.spotipy_tasks.create_limited_session")
    @patch("downloader.spotipy_tasks.get_spotify_oauth_credentials")
    @patch("downloader.spotipy_tasks.spotipy.Spotify")
    def test_refresh_token(
        self,
        mock_spotify: MagicMock,
        mock_get_oauth: MagicMock,
        mock_create_session: MagicMock,
    ) -> None:
        """refresh_token() should update the client with new token."""
        mock_get_oauth.side_effect = [
            {"access_token": "old_token"},
            {"access_token": "new_token"},
        ]

        client = OAuthSpotifyClient()
        result = client.refresh_token()

        # New contract returns the freshly-built Spotipy client (or None).
        assert result is client.sp
        assert result is not None
        assert mock_get_oauth.call_count == 2


class TestSpotifyClientAlias:
    """Tests for the SpotifyClient backwards compatibility alias."""

    def setup_method(self) -> None:
        OAuthSpotifyClient.reset()

    def teardown_method(self) -> None:
        OAuthSpotifyClient.reset()

    def test_alias_is_oauth_client(self) -> None:
        """SpotifyClient should be an alias for OAuthSpotifyClient."""
        assert issubclass(SpotifyClient, OAuthSpotifyClient)


class TestSpotifyPlaylistClient:
    """Tests for SpotifyPlaylistClient (playlist-only Spotify operations)."""

    def test_accepts_both_clients(self) -> None:
        """SpotifyPlaylistClient should accept both OAuth and public clients."""
        mock_oauth = MagicMock()
        mock_public = MagicMock()

        client = SpotifyPlaylistClient(mock_oauth, public_client=mock_public)

        assert client.spotipy_client is mock_oauth
        assert client.public_client is mock_public

    def test_uses_oauth_as_fallback(self) -> None:
        """SpotifyPlaylistClient should use OAuth client as fallback when no public client."""
        mock_oauth = MagicMock()

        client = SpotifyPlaylistClient(mock_oauth)

        assert client.spotipy_client is mock_oauth
        assert client.public_client is mock_oauth

    def test_is_available_with_client(self) -> None:
        """is_available() should return True when a client is configured."""
        client = SpotifyPlaylistClient(MagicMock())
        assert client.is_available() is True

    def test_is_not_available_without_client(self) -> None:
        """is_available() should return False when no client is configured."""
        client = SpotifyPlaylistClient()
        assert client.is_available() is False

    def test_get_playlist_tries_oauth_first(self) -> None:
        """get_playlist() should try OAuth client first (can access private playlists)."""
        mock_oauth = MagicMock()
        mock_public = MagicMock()
        mock_oauth.playlist.return_value = {"id": "test", "tracks": {"items": []}}
        mock_oauth.next.return_value = None

        client = SpotifyPlaylistClient(mock_oauth, public_client=mock_public)
        client.get_playlist("test_id")

        mock_oauth.playlist.assert_called_once_with("test_id")
        mock_public.playlist.assert_not_called()

    def test_get_playlist_falls_back_to_public(self) -> None:
        """get_playlist() should fall back to public client when OAuth fails."""
        mock_oauth = MagicMock()
        mock_public = MagicMock()
        mock_oauth.playlist.side_effect = Exception("OAuth error")
        mock_public.playlist.return_value = {"id": "test", "tracks": {"items": []}}
        mock_public.next.return_value = None

        client = SpotifyPlaylistClient(mock_oauth, public_client=mock_public)
        client.get_playlist("test_id")

        mock_oauth.playlist.assert_called_once_with("test_id")
        mock_public.playlist.assert_called_once_with("test_id")

    def test_get_playlist_works_without_oauth(self) -> None:
        """get_playlist() should work with only public client (no OAuth configured)."""
        mock_client = MagicMock()
        mock_client.playlist.return_value = {"id": "test", "tracks": {"items": []}}
        mock_client.next.return_value = None

        client = SpotifyPlaylistClient(mock_client)

        result = client.get_playlist("test_id")

        assert result["id"] == "test"
        mock_client.playlist.assert_called_once_with("test_id")

    def test_get_playlist_raises_when_unavailable(self) -> None:
        """get_playlist() should raise when no client is available."""
        client = SpotifyPlaylistClient()

        with pytest.raises(RuntimeError, match="No Spotify client available"):
            client.get_playlist("test_id")

    def test_get_playlist_snapshot_id_works_without_oauth(self) -> None:
        """get_playlist_snapshot_id() should work with only public client."""
        mock_client = MagicMock()
        mock_client.playlist.return_value = {"snapshot_id": "abc123"}

        client = SpotifyPlaylistClient(mock_client)

        result = client.get_playlist_snapshot_id("test_id")

        assert result == "abc123"
        mock_client.playlist.assert_called_once()

    def test_get_playlist_snapshot_id_tries_oauth_first(self) -> None:
        """get_playlist_snapshot_id() should try OAuth client first."""
        mock_oauth = MagicMock()
        mock_public = MagicMock()
        mock_oauth.playlist.return_value = {"snapshot_id": "abc123"}

        client = SpotifyPlaylistClient(mock_oauth, public_client=mock_public)
        result = client.get_playlist_snapshot_id("test_id")

        assert result == "abc123"
        mock_oauth.playlist.assert_called_once()
        mock_public.playlist.assert_not_called()

    def test_get_playlist_snapshot_id_falls_back_to_public(self) -> None:
        """get_playlist_snapshot_id() should fall back to public on OAuth failure."""
        mock_oauth = MagicMock()
        mock_public = MagicMock()
        mock_oauth.playlist.side_effect = Exception("OAuth error")
        mock_public.playlist.return_value = {"snapshot_id": "public123"}

        client = SpotifyPlaylistClient(mock_oauth, public_client=mock_public)
        result = client.get_playlist_snapshot_id("test_id")

        assert result == "public123"
        mock_oauth.playlist.assert_called_once()
        mock_public.playlist.assert_called_once()

    def test_get_playlist_snapshot_id_refreshes_token_on_401(self) -> None:
        """get_playlist_snapshot_id() should refresh token on 401 and retry."""
        from spotipy.exceptions import SpotifyException

        mock_oauth = MagicMock()
        mock_public = MagicMock()
        # Refresh callback returns the new (mock) Spotipy client to use for
        # the retry, mirroring OAuthSpotifyClient.refresh_token's contract.
        mock_refresh = MagicMock(return_value=mock_oauth)

        mock_oauth.playlist.side_effect = [
            SpotifyException(http_status=401, code=-1, msg="Token expired"),
            {"snapshot_id": "refreshed123"},
        ]

        client = SpotifyPlaylistClient(
            mock_oauth, public_client=mock_public, on_auth_error=mock_refresh
        )
        result = client.get_playlist_snapshot_id("test_id")

        assert result == "refreshed123"
        mock_refresh.assert_called_once()
        assert mock_oauth.playlist.call_count == 2
        mock_public.playlist.assert_not_called()

    def test_get_playlist_snapshot_id_falls_back_if_refresh_fails(self) -> None:
        """get_playlist_snapshot_id() should fall back to public if refresh fails."""
        from spotipy.exceptions import SpotifyException

        mock_oauth = MagicMock()
        mock_public = MagicMock()
        # None signals refresh failure under the new contract.
        mock_refresh = MagicMock(return_value=None)

        mock_oauth.playlist.side_effect = SpotifyException(
            http_status=401, code=-1, msg="Token expired"
        )
        mock_public.playlist.return_value = {"snapshot_id": "public123"}

        client = SpotifyPlaylistClient(
            mock_oauth, public_client=mock_public, on_auth_error=mock_refresh
        )
        result = client.get_playlist_snapshot_id("test_id")

        assert result == "public123"
        mock_refresh.assert_called_once()
        mock_oauth.playlist.assert_called_once()
        mock_public.playlist.assert_called_once()

    def test_get_playlist_snapshot_id_aborts_on_persistent_401(self) -> None:
        """get_playlist_snapshot_id() should not loop if 401 persists after refresh."""
        from spotipy.exceptions import SpotifyException

        mock_oauth = MagicMock()
        mock_public = MagicMock()
        mock_refresh = MagicMock(return_value=mock_oauth)

        mock_oauth.playlist.side_effect = SpotifyException(
            http_status=401, code=-1, msg="Token expired"
        )
        mock_public.playlist.return_value = {"snapshot_id": "public123"}

        client = SpotifyPlaylistClient(
            mock_oauth, public_client=mock_public, on_auth_error=mock_refresh
        )
        result = client.get_playlist_snapshot_id("test_id")

        assert result == "public123"
        mock_refresh.assert_called_once()
        assert mock_oauth.playlist.call_count == 2
        mock_public.playlist.assert_called_once()

    def test_get_playlist_snapshot_id_returns_none_when_unavailable(self) -> None:
        """get_playlist_snapshot_id() should return None when no client available."""
        client = SpotifyPlaylistClient()
        result = client.get_playlist_snapshot_id("test_id")
        assert result is None


class TestSpotifyRateLimitError:
    """Tests for the SpotifyRateLimitError exception."""

    def test_stores_retry_after(self) -> None:
        """SpotifyRateLimitError should store the retry_after_seconds."""
        err = SpotifyRateLimitError("Rate limited", retry_after_seconds=3600)
        assert err.retry_after_seconds == 3600
        assert "Rate limited" in str(err)


class TestLimitedRetry:
    """Tests for the LimitedRetry class that caps rate limit wait times."""

    def test_allows_short_retry_after(self) -> None:
        """LimitedRetry should allow retry-after values within threshold."""
        retry = LimitedRetry(total=3)

        mock_response = MagicMock()
        mock_response.headers = {"Retry-After": "60"}

        result = retry.get_retry_after(mock_response)
        assert result == 60

    def test_allows_valid_six_hour_retry_after(self) -> None:
        """A valid six-hour quota delay must not be rejected or shortened."""
        retry = LimitedRetry(total=3)

        mock_response = MagicMock()
        mock_response.headers = {"Retry-After": "21600"}

        assert retry.get_retry_after(mock_response) == 21600

    def test_no_300_second_cap_on_six_hour_retry_after(self) -> None:
        """The old 300s fail-fast cap must not reject a valid quota delay."""
        retry = LimitedRetry(total=3)
        assert MAX_VALID_RETRY_AFTER_SECONDS > 21600
        mock_response = MagicMock()
        mock_response.headers = {"Retry-After": "21600"}
        assert retry.get_retry_after(mock_response) == 21600

    def test_handles_no_retry_after_header(self) -> None:
        """LimitedRetry should handle responses without Retry-After header."""
        retry = LimitedRetry(total=3)

        mock_response = MagicMock()
        mock_response.headers = {}

        result = retry.get_retry_after(mock_response)
        assert result is None


class TestGateSafeAdapter:
    """Every provider attempt must be admitted, and logs must be sanitized."""

    def test_transport_retries_are_disabled(self) -> None:
        """urllib3 must not retry under a single gate reservation."""
        session = create_limited_session()
        adapter = session.get_adapter("https://api.spotify.com")
        assert isinstance(adapter, RateLimitedHTTPAdapter)
        assert adapter.max_retries.total == 0
        assert not adapter.max_retries.status_forcelist

    def test_429_log_contains_no_query_or_path(self, caplog) -> None:
        import logging

        from downloader import spotify_gate as gate
        from downloader.spotipy_tasks import RateLimitedHTTPAdapter

        adapter = RateLimitedHTTPAdapter()
        request = MagicMock()
        request.url = "https://api.spotify.com/v1/search?q=secret+artist&type=track"
        response = MagicMock()
        response.status_code = 429
        response.headers = {"Retry-After": "60"}
        response.json.return_value = {"error": {"reason": "QUOTA_EXCEEDED"}}
        response.request = request

        with (
            caplog.at_level(logging.WARNING),
            patch.object(
                gate,
                "reserve",
                return_value=gate.Admission(0.0, "permit"),
            ),
            patch.object(gate, "finish"),
            patch(
                "downloader.spotipy_tasks.requests.adapters.HTTPAdapter.send",
                return_value=response,
            ),
        ):
            adapter.send(request)

        assert "secret" not in caplog.text
        assert "/v1/search" not in caplog.text
        assert "api.spotify.com" in caplog.text
        assert "QUOTA_EXCEEDED" in caplog.text
