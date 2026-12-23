# tidal-sync: A high-performance tool for backing up and cloning Tidal libraries.
# Copyright (C) 2026 Leonid Dalin
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, version 3 or later of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
# Contact: infoLeonid@protonMail.com

"""
Data ingestion and metadata translation engine.

This module coordinates the bulk import of local CSV backups into a user's
Tidal library. It evaluates file paths to categorise the incoming data,
translates local text metadata into exact Tidal UUIDs using ISRC and text
fallbacks, and orchestrates the upload queues.
"""

import asyncio
import hashlib
from pathlib import Path
from typing import Any, cast

import tidalapi
from loguru import logger
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from ..domain.exceptions import TidalSyncError, TidalTransientError
from ..domain.models import AlbumRow, ArtistRow, TrackRow
from ..domain.protocols import TidalUser
from ..domain.results import UploadOutcome
from .backup_manifest import BackupEntry, load_manifest
from .folders import assign_playlist_to_v2_folder, ensure_v2_folder_exists
from .match_policy import decide
from .network import CHUNK_SIZE, execute_network, fetch_all_async
from .output import console
from .parser import normalises_playlist_id, parse_csv, parse_csv_bytes
from .upload_recovery import upload_batch_with_recovery
from .workers import ImportStats, run_matching_tasks_async

_EXPORT_ONLY_FILE = "Blocked Artists.csv"
_EXPORT_ONLY_KIND = "blocked_artists"
_MIX_FOLDERS = ("Mixes & Radios", "Mixes and Radios")
_SOURCE_MARKER_PREFIX = "Imported via tidal-sync <3 | source:"


def _source_description(source_id: str) -> str:
    return f"{_SOURCE_MARKER_PREFIX}{normalises_playlist_id(source_id)}"


def _read_verified_files(
    base: Path, entries: list[BackupEntry]
) -> tuple[list[str], dict[str, bytes]]:
    problems: list[str] = []
    payloads: dict[str, bytes] = {}
    for entry in entries:
        path = base / entry.path
        if not path.is_file():
            problems.append(f"{entry.path}: listed file is missing")
            continue
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != entry.sha256:
            problems.append(f"{entry.path}: file bytes do not match the run record")
            continue
        payloads[entry.path] = payload
    return problems, payloads


def _verify_manifest_files(base: Path, entries: list[BackupEntry]) -> list[str]:
    problems, _ = _read_verified_files(base, entries)
    return problems


def _legacy_folder_name(file_path: Path) -> str | None:
    if file_path.parent.name in _MIX_FOLDERS:
        return "Mixes & Radios"
    if file_path.parent.parent.name == "Playlists":
        return file_path.parent.name
    return None


def _legacy_kind(file_path: Path) -> str:
    if file_path.name == "Liked Songs.csv":
        return "liked_songs"
    if file_path.name == "Liked Albums.csv":
        return "liked_albums"
    if file_path.name == "Followed Artists.csv":
        return "followed_artists"
    if file_path.name == _EXPORT_ONLY_FILE:
        return _EXPORT_ONLY_KIND
    if file_path.parent.name in _MIX_FOLDERS:
        return "mix"
    return "playlist"


async def import_collection_from_disk(
    session: tidalapi.Session, target_path: Path, target_playlist_name: str | None = None
) -> list[str]:
    """
    Coordinates the bulk ingestion of metadata into the authenticated account.

    Evaluates whether the user has provided a single file or a directory,
    establishes the background telemetry audit sink, and prints the final
    statistical report upon completion.

    Args:
        session (tidalapi.Session): The authenticated Tidal session.
        target_path (Path): The file or directory path containing source CSVs.
        target_playlist_name (str | None): An optional override for the destination name.
    """
    stats = ImportStats()
    failed_files: list[str] = []
    logger.bind(audit=True).info("Import Job Started", target=str(target_path))

    if target_path.is_file():
        if target_path.suffix.lower() == ".csv":
            if _legacy_kind(target_path) == _EXPORT_ONLY_KIND:
                console.print("[yellow]Skipping export-only file: Blocked Artists.csv[/yellow]")
                return []
            await resolve_and_import_playlist(session, target_path, target_playlist_name, stats)
        else:
            logger.error("Skipped non-CSV file", path=str(target_path))

    elif target_path.is_dir():
        console.print(f"[bold cyan]Scanning directory:[/bold cyan] {target_path}\n")
        manifest = load_manifest(target_path)
        items: list[tuple[Path, BackupEntry | None, bytes | None]]

        if manifest is not None:
            entries = [BackupEntry.from_dict(item) for item in manifest["files"]]
            listed = {(target_path / entry.path).resolve() for entry in entries}
            for stale in sorted(target_path.rglob("*.csv")):
                if stale.resolve() not in listed:
                    rel = stale.relative_to(target_path)
                    console.print(f"[yellow]Skipping file from an earlier run: {rel}[/yellow]")
            problems = _verify_manifest_files(target_path, entries)
            payloads: dict[str, bytes] = {}
            if not problems:
                problems, payloads = _read_verified_files(target_path, entries)
            if problems:
                console.print(
                    f"\n[bold red]{len(problems)} listed file(s) are missing or changed:[/bold red]"
                )
                for detail in problems:
                    failed_files.append(detail)
                    console.print(f"  [red]{detail}[/red]")
                items = []
            else:
                items = [
                    (target_path / entry.path, entry, payloads[entry.path]) for entry in entries
                ]
        else:
            items = [(file_path, None, None) for file_path in sorted(target_path.rglob("*.csv"))]

        for file_path, entry, data in items:
            if (entry.kind if entry else _legacy_kind(file_path)) == _EXPORT_ONLY_KIND:
                rel = file_path.relative_to(target_path)
                console.print(f"[yellow]Skipping export-only file: {rel}[/yellow]")
                continue
            try:
                await resolve_and_import_playlist(
                    session, file_path, None, stats, entry=entry, data=data
                )
            except Exception as e:
                failed_files.append(f"{file_path.name}: {e}")
                logger.error("Import failed for {file}", file=file_path.name, error=repr(e))

        if failed_files:
            console.print(f"\n[bold red]{len(failed_files)} file(s) failed:[/bold red]")
            for detail in failed_files[:20]:
                console.print(f"  [dim]{detail}[/dim]")
    else:
        logger.error("Path not found", path=str(target_path))

    console.print("\n[bold yellow]Audit Report Generated:[/bold yellow]")
    console.print(f"  • {stats.added} items successfully imported")
    console.print(f"  • {stats.skipped} items skipped (already owned/duplicates)")
    console.print(f"  • {stats.failed} items failed (could not be found on Tidal)")
    console.print("  • Detailed machine-readable log: [underline]import_reports/[/underline]")

    return failed_files


async def resolve_and_import_playlist(
    session: tidalapi.Session,
    file_path: Path,
    fallback_name: str | None,
    stats: ImportStats,
    entry: BackupEntry | None = None,
    data: bytes | None = None,
) -> None:
    """
    Routes a specific CSV file to its appropriate category importer.

    A backup record entry supplies collection kind and identity directly.
    Without one, the file name and parent directory provide the legacy
    inference for older backups.

    Args:
        session (tidalapi.Session): The authenticated Tidal session.
        file_path (Path): The exact CSV file to process.
        fallback_name (str | None): The user-provided playlist name override, if any.
        stats (ImportStats): The shared session statistics counter.
        entry (BackupEntry | None): Collection record from the backup manifest.
    """
    kind = entry.kind if entry else _legacy_kind(file_path)
    if kind == _EXPORT_ONLY_KIND:
        console.print(f"[yellow]Skipping export-only file: {file_path.name}[/yellow]")
        return
    folder_name = entry.folder if entry else _legacy_folder_name(file_path)
    p_name = fallback_name or (entry.name if entry else file_path.stem)

    if kind == "liked_songs":
        await import_tracks_category_async(session, file_path, stats, is_favorites=True, data=data)
    elif kind == "liked_albums":
        await import_albums_async(session, file_path, stats, data=data)
    elif kind == "followed_artists":
        await import_artists_async(session, file_path, stats, data=data)
    else:
        await import_tracks_category_async(
            session,
            file_path,
            stats,
            is_favorites=False,
            playlist_name=p_name,
            folder_name=folder_name,
            source_playlist_id=entry.playlist_id if entry else None,
            empty_rows=bool(entry and entry.rows == 0),
            allow_duplicates=entry is not None,
            data=data,
        )


async def resolve_track_to_id(
    session: Any,
    track_name: str,
    artist_name: str,
    tidal_id: str | None = None,
    isrc: str | None = None,
) -> str | None:
    """Resolves one track to a Tidal id, or None when nothing matches.

    Session.search() returns a SearchResults TypedDict, which is a plain
    dict at runtime, so results must be read by key. Reading them with
    getattr() always fell through to the default and every track without
    a direct Tidal id was reported as not found.
    """
    if tidal_id:
        return str(tidal_id)

    if isrc:
        results = await execute_network(session.search, f"isrc:{isrc}")
        tracks = results.get("tracks") or []
        if tracks:
            return str(tracks[0].id)

    primary_artist = artist_name.split(", ")[0].strip() if artist_name else ""
    query = f"{track_name} {primary_artist}".strip()
    results = await execute_network(session.search, query)
    tracks = results.get("tracks") or []
    if tracks:
        return str(tracks[0].id)

    return None


def build_playlist_uploader(playlist: Any):
    """Builds a batch uploader that reports accepted and rejected ids.

    UserPlaylist.add() sends onArtifactNotFound=SKIP, so Tidal drops
    unavailable tracks server-side and returns a shortened addedItemIds
    list. Comparing that against the request is the only way to detect a
    region lock. allow_duplicates=True flips onDupes to ADD so a track
    already in the playlist is not mistaken for a refusal; the pre-scan
    owns dedup. add() also calls _reparse() internally, so no separate
    ETag refresh is needed here.
    """

    async def upload(batch: list[str]) -> UploadOutcome:
        added = await execute_network(playlist.add, batch, allow_duplicates=True)
        added_ids = {str(tid) for tid in (added or [])}
        applied = [tid for tid in batch if str(tid) in added_ids]
        rejected = [tid for tid in batch if str(tid) not in added_ids]
        return UploadOutcome(applied=applied, rejected=rejected)

    return upload


def _build_favorites_uploader(favorites: Any):
    """Builds a favorites uploader that stops at the first rejected track.

    Favorites are added one at a time and return no per-item result, so a
    failure means everything before it landed and nothing after it was
    attempted. Stopping there lets the caller resume from the failure
    instead of re-sending tracks that are already on the server.
    """

    async def upload(batch: list[str]) -> UploadOutcome:
        applied: list[str] = []
        for tid in batch:
            try:
                await execute_network(favorites.add_track, tid)
            except Exception as e:
                logger.warning("Favorites add failed for {id}: {error}", id=tid, error=str(e))
                return UploadOutcome(applied=applied, rejected=[tid])
            applied.append(tid)
        return UploadOutcome(applied=applied, rejected=[])

    return upload


async def import_tracks_category_async(
    session: tidalapi.Session,
    file_path: Path,
    stats: ImportStats,
    is_favorites: bool = False,
    playlist_name: str | None = None,
    folder_name: str | None = None,
    source_playlist_id: str | None = None,
    empty_rows: bool = False,
    allow_duplicates: bool = False,
    data: bytes | None = None,
) -> None:
    """
    Translates local track metadata into UUIDs and orchestrates batch uploads.

    Cross-references the incoming tracks against the user's existing library
    to prevent duplication. It then translates the local metadata into exact
    Tidal UUIDs, groups them into safe payload sizes, and hands them off to
    the fault recovery engine to manage the network uploads.
    """
    if empty_rows:
        tracks = []
    elif data is not None:
        tracks = parse_csv_bytes(data, TrackRow, file_path.name)
    else:
        tracks = await asyncio.to_thread(parse_csv, file_path, TrackRow)
    expected_description = _source_description(source_playlist_id) if source_playlist_id else None

    initial_added = stats.added
    initial_skipped = stats.skipped
    initial_failed = stats.failed
    user = cast(TidalUser, cast(object, session.user))

    dest_name = "Liked Songs" if is_favorites else playlist_name
    console.print(f"\n[cyan]Importing Tracks to:[/cyan] {dest_name}")

    existing_track_ids: set[str] = set()
    existing_order: list[str] = []
    playlist = None

    # 1. Deduplication and target acquisition
    with console.status(f"[cyan]Scanning existing items in '{dest_name}'...[/cyan]"):
        if is_favorites and hasattr(user, "favorites"):
            # favorites.tracks is a collection attribute on the real tidalapi
            # surface; the engine's narrow Favorites protocol only declares
            # the per-id verbs, so cast at the call site.
            favorites = cast(Any, user.favorites)
            existing_track_ids = {str(t.id) for t in await fetch_all_async(favorites.tracks)}
        elif not is_favorites and playlist_name:
            existing_playlists = await fetch_all_async(user.playlists)
            if expected_description:
                matches = [
                    p
                    for p in existing_playlists
                    if getattr(p, "description", "") == expected_description
                ]
                if len(matches) > 1:
                    raise TidalSyncError(
                        f"ambiguous source identity for '{playlist_name}': {expected_description}"
                    )
                playlist = matches[0] if matches else None
            else:
                playlist = next((p for p in existing_playlists if p.name == playlist_name), None)

            if playlist:
                existing_order = [str(t.id) for t in await fetch_all_async(playlist.tracks)]
                existing_track_ids = set(existing_order)
            else:
                description = expected_description or "Imported via tidal-sync <3"
                playlist = await execute_network(user.create_playlist, playlist_name, description)

            if folder_name and playlist:
                folder_id = await ensure_v2_folder_exists(session, folder_name)
                if folder_id is None or not await assign_playlist_to_v2_folder(
                    session, playlist.id, folder_id
                ):
                    raise TidalSyncError(
                        f"could not place playlist '{playlist_name}' in folder '{folder_name}'"
                    )

    track_ids_to_add: list[str] = []
    staged_tracks_map: dict[str, TrackRow] = {}

    # 2. Metadata translation
    resolved_by_index: list[str | None] = [None] * len(tracks)

    async def _resolve_track_metadata_to_id(indexed: tuple[int, TrackRow]) -> None:
        idx, track = indexed
        try:
            matched_id = await resolve_track_to_id(
                session,
                track_name=track.track_name,
                artist_name=track.artist_name,
                tidal_id=str(track.tidal_id) if track.tidal_id else None,
                isrc=str(track.isrc) if track.isrc else None,
            )
        except TidalTransientError as e:
            # execute_network raises once its retry budget is spent; an
            # unhandled exception here cancels every sibling task in the
            # TaskGroup, so one flaky match must not sink the whole run.
            # TidalPoisonError is never raised on the resolve path: a bad
            # track returns no search results and is counted by decide().
            await stats.add_failed()
            logger.bind(audit=True).error(
                "Track match failed", track=track.track_name, error=repr(e)
            )
            return

        failure_reason = (
            "ISRC mismatch & Text fallback failed" if track.isrc else "Text search failed"
        )
        if matched_id:
            staged_tracks_map[matched_id] = track

        if allow_duplicates:
            resolved_by_index[idx] = matched_id
            if not matched_id:
                await stats.add_failed()
                logger.bind(audit=True).warning(
                    "Failed to Match",
                    type="Track",
                    name=track.track_name,
                    artist=track.artist_name,
                    source=file_path.name,
                    reason=failure_reason,
                )
            return

        await decide(
            matched_id,
            "Track",
            track.track_name,
            track.artist_name,
            file_path.name,
            str(dest_name),
            existing_track_ids,
            stats,
            ids_to_add=track_ids_to_add,
            failure_reason=failure_reason,
        )

    await run_matching_tasks_async(
        f"Matching {len(tracks)} tracks...",
        list(enumerate(tracks)),
        _resolve_track_metadata_to_id,
    )

    if allow_duplicates:
        resolved = [tid for tid in resolved_by_index if tid is not None]
        if existing_order != resolved[: len(existing_order)]:
            raise TidalSyncError(
                f"cannot restore playlist '{playlist_name}' in source order: "
                "existing tracks do not match the backup prefix"
            )
        track_ids_to_add.extend(resolved[len(existing_order) :])

    # 3. Fault-tolerant batch uploading
    if track_ids_to_add:
        console.print(f"[cyan]Uploading {len(track_ids_to_add)} tracks to '{dest_name}'...[/cyan]")

        upload_chunk = (
            _build_favorites_uploader(user.favorites)
            if is_favorites and hasattr(user, "favorites")
            else build_playlist_uploader(playlist)
            if playlist
            else None
        )

        if upload_chunk is None:
            console.print(f"[yellow]No destination for '{dest_name}'; nothing uploaded.[/yellow]")
            return

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress_ui:
            add_task = progress_ui.add_task("Uploading...", total=len(track_ids_to_add))

            for i in range(0, len(track_ids_to_add), CHUNK_SIZE):
                chunk = track_ids_to_add[i : i + CHUNK_SIZE]

                await upload_batch_with_recovery(
                    chunk,
                    upload_chunk,
                    stats,
                    staged_tracks_map,
                    str(dest_name),
                    progress_ui,
                    add_task,
                )

    console.print(
        f"[green]✓ '{dest_name}' complete:[/green] "
        f"{stats.added - initial_added} uploaded | "
        f"{stats.skipped - initial_skipped} skipped | "
        f"{stats.failed - initial_failed} failed "
        f"[dim](Session Total: {stats.added})[/dim]\n"
    )


async def import_albums_async(
    session: tidalapi.Session, file_path: Path, stats: ImportStats, data: bytes | None = None
) -> None:
    """
    Matches and saves albums to the user's 'Liked Albums' collection.

    Parses the source file and cross-references it against the user's
    existing liked albums to prevent duplicate network calls. Executes
    the search and addition operations concurrently.
    """
    albums = (
        parse_csv_bytes(data, AlbumRow, file_path.name)
        if data is not None
        else await asyncio.to_thread(parse_csv, file_path, AlbumRow)
    )

    user = cast(TidalUser, cast(object, session.user))

    # Guard clause to ensure favorites exists
    if not hasattr(user, "favorites"):
        logger.error("User profile does not support favorites.")
        return

    console.print("[cyan]Importing Liked Albums...[/cyan]")
    with console.status("[cyan]Scanning existing albums...[/cyan]"):
        # favorites.albums is a collection attribute on the real tidalapi
        # surface; the engine's narrow Favorites protocol only declares the
        # per-id verbs, so cast at the call site.
        favorites = cast(Any, user.favorites)
        existing_albums = await fetch_all_async(favorites.albums)
        existing_album_ids = {str(a.id) for a in existing_albums}

    async def _match_and_add_album_async(album: AlbumRow) -> None:
        matched_id = str(album.tidal_id) if album.tidal_id else None

        if not matched_id:
            results = await execute_network(
                session.search, f"{album.album_name} {album.artist_name}"
            )
            res_albums = results.get("albums") or []
            if res_albums:
                matched_id = str(res_albums[0].id)

        async def _async_add(a_id: str) -> None:
            # execute_network handles the async.to_thread wrapping internally
            await execute_network(user.favorites.add_album, a_id)

        failure_reason = "Text search failed" if not matched_id else "N/A"

        await decide(
            matched_id,
            "Album",
            album.album_name,
            album.artist_name,
            file_path.name,
            "Liked Albums",
            existing_album_ids,
            stats,
            add_method=_async_add,
            failure_reason=failure_reason,
        )

    await run_matching_tasks_async(
        f"Matching & Adding {len(albums)} albums...", albums, _match_and_add_album_async
    )


async def import_artists_async(
    session: tidalapi.Session, file_path: Path, stats: ImportStats, data: bytes | None = None
) -> None:
    """Matches and saves artists to the user's followed artists.

    Blocked artists are not imported: an import path is not implemented.
    Tidal does expose a working unblock verb (DELETE
    users/{user_id}/blocks/artists/{artist_id}, see curation.unblock_artists),
    so a future import is in scope, just not built today.
    """
    artists = (
        parse_csv_bytes(data, ArtistRow, file_path.name)
        if data is not None
        else await asyncio.to_thread(parse_csv, file_path, ArtistRow)
    )

    user = cast(TidalUser, cast(object, session.user))

    if not hasattr(user, "favorites"):
        logger.error("User profile does not support favorites.")
        return

    console.print("[cyan]Importing Followed Artists...[/cyan]")
    with console.status("[cyan]Scanning existing artists...[/cyan]"):
        # favorites.artists is a collection attribute on the real tidalapi
        # surface; the engine's narrow Favorites protocol only declares the
        # per-id verbs, so cast at the call site.
        favorites = cast(Any, user.favorites)
        existing_artists = await fetch_all_async(favorites.artists)
        existing_artist_ids = {str(a.id) for a in existing_artists}

    async def _match_and_add_artist_async(artist: ArtistRow) -> None:
        matched_id = str(artist.tidal_id) if artist.tidal_id else None

        if not matched_id:
            results = await execute_network(session.search, artist.artist_name)
            res_artists = results.get("artists") or []
            if res_artists:
                matched_id = str(res_artists[0].id)

        async def _async_add(a_id: str) -> None:
            await execute_network(user.favorites.add_artist, a_id)

        failure_reason = "Text search failed" if not matched_id else "N/A"

        await decide(
            matched_id,
            "Artist",
            artist.artist_name,
            artist.artist_name,
            file_path.name,
            "Followed Artists",
            existing_artist_ids,
            stats,
            add_method=_async_add,
            failure_reason=failure_reason,
        )

    await run_matching_tasks_async(
        f"Matching & Adding {len(artists)} artists...", artists, _match_and_add_artist_async
    )
