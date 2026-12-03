# pylint: disable=R1705  # allow explicit elif after return for clarity
# pylint: disable=R0911  # allow many return statements for routing logic
import re
from typing import Optional

from downloader.utils import normalize_spotify_url

from ..graphql_types.models import MutationResult
from .album import AlbumService
from .artist import ArtistService
from .playlist import PlaylistService
from .spotify_validation import validate_spotify_resource_async

_DEEZER_URL_REGEX = re.compile(
    r"deezer\.com/(?:\w+/)?(playlist|album|artist|track)/(\d+)"
)


class DownloaderService:
    def __init__(self) -> None:
        self.playlist_service = PlaylistService()
        self.artist_service = ArtistService()
        self.album_service = AlbumService()

    async def download_url(
        self, url: str, auto_track_tier: Optional[int] = None
    ) -> MutationResult:
        """
        Download content from a Spotify or Deezer URL.
        Supports playlists, artists, albums, and tracks.
        """
        try:
            # Check for Deezer URLs first
            if "deezer.com" in url:
                return await self._handle_deezer_url(url, auto_track_tier)

            normalized_url = self._normalize_spotify_url(url)

            validation = await validate_spotify_resource_async(normalized_url)
            if not validation.valid:
                return MutationResult(
                    success=False,
                    message=validation.error_message or "Invalid Spotify URL",
                )

            content_type = self._get_content_type(normalized_url)

            if content_type == "playlist":
                return await self._handle_playlist_download(
                    normalized_url, auto_track_tier, validation.resource_name
                )
            elif content_type == "artist":
                return await self._handle_artist_download(normalized_url)
            elif content_type == "album":
                return await self._handle_album_download(
                    normalized_url, validation.resource_name
                )
            elif content_type == "track":
                return await self._handle_track_download(
                    normalized_url, validation.resource_name
                )
            else:
                return MutationResult(
                    success=False,
                    message=f"Unsupported content type: {content_type}",
                )

        except Exception as e:
            return MutationResult(
                success=False, message=f"Failed to download URL: {str(e)}"
            )

    async def _handle_deezer_url(
        self, url: str, auto_track_tier: Optional[int]
    ) -> MutationResult:
        """Route Deezer URLs to the appropriate handler."""
        match = _DEEZER_URL_REGEX.search(url)
        if not match:
            return MutationResult(
                success=False,
                message="Unrecognized Deezer URL format",
            )

        content_type, deezer_id = match.groups()

        if content_type == "playlist":
            playlist = await self.playlist_service.save_playlist_by_deezer_id(
                deezer_id=deezer_id, auto_track_tier=auto_track_tier
            )
            return MutationResult(
                success=True,
                message=f"Deezer playlist '{playlist.name}' saved and sync started",
                playlist=playlist,
            )
        elif content_type == "album":
            album = await self.album_service.import_from_deezer(
                deezer_id=int(deezer_id)
            )
            return album
        elif content_type == "artist":
            from asgiref.sync import sync_to_async

            from src.providers.deezer import DeezerMetadataProvider

            provider = DeezerMetadataProvider()
            artist_info = await sync_to_async(provider.get_artist)(int(deezer_id))
            if not artist_info:
                return MutationResult(success=False, message="Deezer artist not found")
            return await self.artist_service.import_from_deezer(
                deezer_id=int(deezer_id), name=artist_info.name
            )
        elif content_type == "track":
            from asgiref.sync import sync_to_async

            from library_manager.artist_credits import (
                create_song_with_credits,
                credits_for_song_release,
                ensure_song_credits,
            )
            from library_manager.models import Song
            from src.providers.deezer import DeezerMetadataProvider

            provider = DeezerMetadataProvider()
            track_info = await sync_to_async(provider.get_track)(int(deezer_id))
            if not track_info:
                return MutationResult(
                    success=False,
                    message=f"Deezer track {deezer_id} not found",
                )

            def _create_song_and_queue() -> int:
                from library_manager.helpers import enqueue_download_deezer_track
                from library_manager.task_priorities import TaskPriority

                song = Song.objects.filter(deezer_id=int(deezer_id)).first()
                if song is None:
                    song = create_song_with_credits(track_info)
                else:
                    ensure_song_credits(
                        song, credits_for_song_release(song, track_info)
                    )
                if song is None:
                    return 0
                enqueue_download_deezer_track(
                    song.pk, priority=TaskPriority.TRACK_DOWNLOAD, interactive=True
                )
                return int(song.pk)

            song_id = await sync_to_async(_create_song_and_queue)()
            if not song_id:
                return MutationResult(
                    success=False,
                    message=f"Deezer track {deezer_id} has no resolvable artist",
                )
            return MutationResult(
                success=True,
                message=f"Started downloading Deezer track: {track_info.name} (song {song_id})",
            )
        else:
            return MutationResult(
                success=False,
                message=f"Unsupported Deezer content type: {content_type}",
            )

    @staticmethod
    def _normalize_spotify_url(url: str) -> str:
        return normalize_spotify_url(url)

    def _get_content_type(self, url: str) -> str:
        """Determine the type of Spotify content from URL/URI."""
        if "playlist" in url:
            return "playlist"
        if "artist" in url:
            return "artist"
        if "album" in url:
            return "album"
        if "track" in url:
            return "track"
        return "unknown"

    async def _handle_playlist_download(
        self,
        playlist_url: str,
        auto_track_tier: Optional[int],
        playlist_name: str | None = None,
    ) -> MutationResult:
        """Handle one-time playlist download (without tracking)."""
        from asgiref.sync import sync_to_async

        from library_manager.tasks import download_playlist

        try:
            # Queue the download task directly - no need to save playlist to DB
            await sync_to_async(download_playlist.delay)(
                playlist_url=playlist_url,
                tracking_tier=auto_track_tier,
                force_playlist_resync=False,
            )

            if playlist_name:
                message = f"Started downloading playlist: {playlist_name}"
            else:
                message = "Started downloading playlist"

            return MutationResult(success=True, message=message)
        except Exception as e:
            return MutationResult(
                success=False, message=f"Failed to download playlist: {str(e)}"
            )

    async def _handle_artist_download(self, artist_url: str) -> MutationResult:
        """Handle artist download and tracking."""
        try:
            # Extract artist ID from URL
            artist_id = self._extract_id_from_url(artist_url)

            # Sync artist
            artist = await self.artist_service.sync_artist(artist_id)

            return MutationResult(
                success=True,
                message=f"Successfully synced artist: {artist.name}",
                artist=artist,
            )
        except Exception as e:
            return MutationResult(
                success=False, message=f"Failed to sync artist: {str(e)}"
            )

    async def _handle_album_download(
        self, album_url: str, album_name: str | None = None
    ) -> MutationResult:
        """Handle album download."""
        try:
            # Extract album ID from URL
            album_id = self._extract_id_from_url(album_url)

            # Download album
            album = await self.album_service.download_album(album_id)

            # Use validated name if album object has placeholder name
            display_name = (
                album_name if album.name == "Download queued..." else album.name
            )

            return MutationResult(
                success=True,
                message=f"Successfully started downloading album: {display_name}",
                album=album,
            )
        except Exception as e:
            return MutationResult(
                success=False, message=f"Failed to download album: {str(e)}"
            )

    async def _handle_track_download(
        self, track_url: str, track_name: str | None = None
    ) -> MutationResult:
        """Handle track download by queueing a Celery task."""
        try:
            from asgiref.sync import sync_to_async

            from library_manager.tasks import download_track_by_spotify_gid

            # Extract track ID from URL
            track_id = self._extract_id_from_url(track_url)

            await sync_to_async(download_track_by_spotify_gid.delay)(
                track_id, interactive=True
            )

            if track_name:
                message = f"Started downloading track: {track_name}"
            else:
                message = f"Started downloading track (ID: {track_id})"

            return MutationResult(success=True, message=message)
        except Exception as e:
            return MutationResult(
                success=False, message=f"Failed to download track: {str(e)}"
            )

    def _extract_id_from_url(self, url: str) -> str:
        """Extract the ID from a Spotify URL/URI."""
        # Handle spotify: URIs
        if url.startswith("spotify:"):
            parts = url.split(":")
            if len(parts) >= 3:
                return parts[-1]

        # Handle web URLs
        match = re.search(r"/([a-zA-Z0-9]+)(?:\?|$)", url)
        if match:
            return match.group(1)

        raise ValueError(f"Could not extract ID from URL: {url}")
