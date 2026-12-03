"""
M3U playlist file generator.

Generates .m3u files from PlaylistSong records for media server import.
Navidrome, Jellyfin, Plex, and other servers auto-discover .m3u files
placed in the music directory.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from downloader.filesystem_safety import (
    UnsafePathError,
    assert_within,
    is_within,
    safe_join,
    sanitize_component,
    secure_write,
)

if TYPE_CHECKING:
    from library_manager.models import Song

logger = logging.getLogger(__name__)


def _sanitize_playlist_name(name: str) -> str:
    """Sanitize a playlist name for use as a filename.

    Original behavior is preserved (unsafe characters are removed, not
    replaced, so existing M3U files are not renamed); the shared
    sanitizer is applied afterwards only to reject dot-only/traversal
    results, with the "Untitled Playlist" fallback kept.
    """
    # Remove filesystem-unsafe characters (original behavior).
    sanitized = re.sub(r'[/\\:*?"<>|]', "", name)
    sanitized = sanitized.strip(". ")
    if not sanitized:
        sanitized = "Untitled Playlist"
    # Safety net: shared sanitizer rejects dot-only/traversal names.
    if not sanitize_component(sanitized):
        return "Untitled Playlist"
    return sanitized[:200]


def write_playlist_m3u(
    playlist_id: int,
    output_base_dir: Path,
    playlist_dir_name: str = "Playlists",
) -> Optional[Path]:
    """Generate an .m3u file for a playlist from PlaylistSong records.

    Args:
        playlist_id: ID of the TrackedPlaylist
        output_base_dir: Base music directory (OUTPUT_PATH)
        playlist_dir_name: Subdirectory for playlist files (relative to output_base_dir)

    Returns:
        Path to the generated .m3u file, or None if no tracks to write.
    """
    from library_manager.models import PlaylistSong, TrackedPlaylist

    try:
        playlist = TrackedPlaylist.objects.get(id=playlist_id)
    except TrackedPlaylist.DoesNotExist:
        logger.warning(f"Playlist {playlist_id} not found for M3U generation")
        return None

    playlist_songs = (
        PlaylistSong.objects.filter(playlist=playlist)
        .select_related("song", "song__file_path_ref", "song__primary_artist")
        .order_by("track_order")
    )

    if not playlist_songs.exists():
        return None

    root = output_base_dir.resolve()
    try:
        # A configured directory name or a symlinked directory must not send
        # playlist files outside the music library.
        playlist_dir = safe_join(root, playlist_dir_name, fallback="Playlists")
        if not is_within(playlist_dir, root):
            logger.warning("Playlist directory outside library root; skipping")
            return None
        playlist_dir.mkdir(parents=True, exist_ok=True)
        if not is_within(playlist_dir, root):
            logger.warning("Playlist directory escaped library root; skipping")
            return None

        safe_name = _sanitize_playlist_name(playlist.name)
        # The playlist name already has its 200-character limit applied; do not
        # truncate the composed filename again (which would lose the extension).
        m3u_path = assert_within(playlist_dir, f"TS - {safe_name}.m3u")
        if not is_within(m3u_path, root):
            logger.warning("Playlist target outside library root; skipping")
            return None
    except (UnsafePathError, OSError, ValueError) as exc:
        logger.warning("Unsafe playlist destination: %s", exc)
        return None

    lines = ["#EXTM3U", f"#PLAYLIST:TS | {playlist.name}"]

    for ps in playlist_songs:
        song = ps.song
        file_path = _resolve_song_file_path(song, output_base_dir)

        # Always write the EXTINF line (even if no file path — makes the entry visible)
        artist_name = song.primary_artist.name if song.primary_artist_id else "Unknown"
        lines.append(f"#EXTINF:-1,{artist_name} - {song.name}")

        if file_path:
            # Use path relative to the M3U file's directory (Playlists/)
            # so media servers resolve paths correctly
            try:
                rel_from_root = file_path.relative_to(output_base_dir)
                # Prepend ../ since the M3U lives in a subdirectory of the music root
                lines.append(str(Path("..") / rel_from_root))
            except ValueError:
                lines.append(str(file_path))

    secure_write(m3u_path, "\n".join(lines) + "\n")
    logger.debug(f"Wrote M3U playlist to {m3u_path}")
    return m3u_path


def _safe_song_path(path: Path, output_base_dir: Path) -> Optional[Path]:
    """Return ``path`` only when it resolves inside the music library."""
    root = output_base_dir.resolve()
    try:
        if is_within(path, root) and path.is_file() and not path.is_symlink():
            return path
    except (OSError, ValueError):
        return None
    return None


def _resolve_song_file_path(song: Song, output_base_dir: Path) -> Optional[Path]:
    """Resolve a song to a downloaded file path with cross-release fallback.

    Resolution chain:
    1. Direct: song has downloaded=True and file_path_ref
    2. ISRC fallback: another Song with same ISRC is downloaded
    3. Name+artist fallback: search by exact name and primary_artist
    """
    from library_manager.models import Song

    # Direct match
    if song.downloaded and song.file_path_ref:
        return _safe_song_path(Path(song.file_path_ref.path), output_base_dir)

    # ISRC fallback — prefer single > album > ep > compilation
    if song.isrc:
        from downloader.track_matcher import album_type_score

        isrc_matches = (
            Song.objects.filter(
                isrc=song.isrc,
                downloaded=True,
                file_path_ref__isnull=False,
            )
            .exclude(id=song.id)
            .select_related("file_path_ref", "album")
        )

        best_match = None
        best_rank = -1
        for candidate in isrc_matches:
            rank = album_type_score(
                candidate.album.album_type if candidate.album else None
            )
            if rank > best_rank:
                best_rank = rank
                best_match = candidate

        if best_match and best_match.file_path_ref:
            return _safe_song_path(Path(best_match.file_path_ref.path), output_base_dir)

    # Name+artist fallback — score candidates, use album type as tiebreaker
    if song.primary_artist_id:
        from downloader.track_matcher import album_type_score, score_track_match

        candidates = (
            Song.objects.filter(
                name__iexact=song.name,
                primary_artist_id=song.primary_artist_id,
                downloaded=True,
                file_path_ref__isnull=False,
            )
            .exclude(id=song.id)
            .select_related("file_path_ref", "primary_artist", "album")
        )

        best_path: Optional[Path] = None
        best_key = (0.0, -1)
        artist_name = song.primary_artist.name if song.primary_artist_id else ""

        for candidate in candidates:
            cand_artist = (
                candidate.primary_artist.name if candidate.primary_artist_id else ""
            )
            score = score_track_match(
                search_title=song.name,
                search_artist=artist_name,
                result_title=candidate.name,
                result_artist=cand_artist,
            )
            rank = album_type_score(
                candidate.album.album_type if candidate.album else None
            )
            key = (score, rank)
            if candidate.file_path_ref and key > best_key:
                best_key = key
                best_path = Path(candidate.file_path_ref.path)

        if best_path and best_key[0] >= 0.6:
            return _safe_song_path(best_path, output_base_dir)

    return None


def regenerate_m3u_for_song(song_id: int) -> None:
    """Regenerate M3U files for all m3u-enabled playlists that contain a given song.

    Called after a song finishes downloading to update M3U files
    with the newly available track.
    """
    from library_manager.models import PlaylistSong, TrackedPlaylist

    playlist_ids = (
        PlaylistSong.objects.filter(song_id=song_id)
        .values_list("playlist_id", flat=True)
        .distinct()
    )

    if not playlist_ids:
        return

    # Only regenerate for playlists with m3u_enabled=True
    enabled_ids = TrackedPlaylist.objects.filter(
        id__in=list(playlist_ids), m3u_enabled=True
    ).values_list("id", flat=True)

    if not enabled_ids:
        return

    from django.conf import settings as django_settings

    from src.app_settings.registry import get_setting

    output_dir = Path(getattr(django_settings, "OUTPUT_PATH", "/mnt/music_spotify"))
    playlist_dir = get_setting("m3u_playlists_directory")

    for playlist_id in enabled_ids:
        write_playlist_m3u(playlist_id, output_dir, playlist_dir)
