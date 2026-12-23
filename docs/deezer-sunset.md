# Deezer sunset checklist

Deezer plans to end anonymous access to its public API in January 2027.
TuneStash now uses YouTube Music as its catalog and keeps Deezer only as a
fallback for artists and albums not yet linked to YouTube Music.

## Already in place

- Per-item source choice: anything with a `youtube_id` uses YouTube Music.
- Deezer metadata (track durations, ISRCs, album UPCs, release dates,
  genres, covers) is archived locally (`Archive Deezer Metadata`,
  `Backfill Deezer Song Durations`); downloads use the stored values.
- The `deezer_enabled` setting (Settings > Discovery) gates every Deezer
  call. A daily health check (`check_deezer_health`) turns it off after three
  consecutive failed checks and sends a notification. It never turns Deezer
  back on by itself.
- Artists > Needs linking lists tracked artists without a YouTube Music link,
  with candidate channels to pick from.
- `Match Unlinked Albums to YouTube Music` gives wanted albums a release id
  by tracklist evidence so they stay downloadable.
- A daily YouTube Music canary (`check_ytmusic_canary`) alerts when reads
  start returning short or empty results.

## Before the API ends

1. Run `Match Unlinked Albums to YouTube Music` and review what remains
   unmatched (wanted albums with neither a YouTube Music release id nor a
   Spotify id cannot be downloaded afterwards).
2. Work through Artists > Needs linking, favourites first.

## Once Deezer is confirmed gone

Delete, with their tests and settings:

- `api/src/providers/deezer.py`, `deezer_pacer.py`, `deezer_health.py` and
  the `deezer_enabled` setting.
- Deezer branches in `tasks/artist.py` (`_fetch_albums_via_deezer`),
  `tasks/download.py` (`use_deezer`, `_resolve_album_to_deezer`,
  `_needs_deezer_resolution`), `tasks/maintenance.py` (Deezer enrichment,
  `_try_resolve_to_deezer`) and `tasks/periodic.py` (album metadata backfill,
  Deezer playlist sync, the unlinked-artist Deezer check,
  `_try_link_artist_to_deezer`).
- `tasks/deezer.py`, `tasks/deezer_archive.py` (archive and backfill tasks;
  the archived data stays), `tasks/migration.py` Deezer migration paths and
  their one-off task registrations.
- QueueTip Deezer link resolution (`queuetip/resolution/deezer.py`) and the
  Deezer branch of `resolve_link`.
- Management commands that only talk to Deezer (`link_artist`,
  `repair_stale_artist_ids` Deezer paths, `clean_missing_genre_tags`).

Keep the `deezer_id` columns and archived metadata: they remain identifiers
and reference data for existing songs and albums.
