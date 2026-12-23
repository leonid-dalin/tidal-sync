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
Data extraction and local backup engine.

This module orchestrates the extraction of a user's Tidal library and
serialises it into local CSV files. It manages point-in-time snapshots
of dynamic content (like algorithmic radios) and faithfully reconstructs
the user's cloud-based folder hierarchy on their local filesystem.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import tidalapi
from loguru import logger

from ..domain.protocols import TidalUser
from .backup_manifest import ExportReport
from .folders import build_playlist_folder_map
from .network import execute_network, fetch_all_async, fetch_blocked_artists_strict
from .output import console
from .parser import (
    UniquePathAllocator,
    normalises_playlist_id,
    write_albums_csv_sync,
    write_artists_csv_sync,
    write_tracks_csv_sync,
)
from .workers import run_headless_tasks_async


async def fetch_and_serialise_tracks(
    name: str,
    target_dir: Path,
    fetch_items_coro: Any,
    log_type: str,
    allocator: "UniquePathAllocator",
    *,
    report: ExportReport | None = None,
    kind: str = "mix",
    playlist_id: str | None = None,
    folder: str | None = None,
) -> int:
    """
    Retrieves track metadata from the network and offloads file writing to the disk.

    To maintain high performance, this function resolves the network payload
    and immediately passes the blocking I/O write operation to a background
    thread, preventing the async event loop from freezing during large backups.

    Args:
        name (str): Human-readable label for the collection being exported,
            used in log lines.
        target_dir (Path): Directory the serialised JSONL files are written to.
        fetch_items_coro (Awaitable[list[Any]]): Coroutine that returns the
            track items to serialise.
        log_type (str): Tag recorded in the telemetry line for this export.
        allocator (UniquePathAllocator): Hands out non-colliding paths for
            this export run. Two collections sharing a name must not open
            the same file.
        report (ExportReport | None): Records the written file and its identity.
        kind (str): Collection kind stored in the backup record.
        playlist_id (str | None): Normalised source playlist id for identity.
        folder (str | None): V2 folder name for the collection.
    Returns:
        int: The number of rows written.
    """
    tracks = await fetch_all_async(fetch_items_coro)
    file_path = allocator.allocate(target_dir, name)
    rows = await asyncio.to_thread(write_tracks_csv_sync, file_path, tracks)
    logger.bind(audit=True).debug("Snapshot Saved", type=log_type, name=name, rows=rows)
    if report is not None:
        report.add(
            file_path,
            kind=kind,
            name=name,
            rows=rows,
            playlist_id=playlist_id,
            folder=folder,
        )
    return rows


async def export_user_favourites_to_disk(
    session: tidalapi.Session, base_dir: Path, report: ExportReport | None = None
) -> None:
    """
    Backs up the user's core static library components.

    Extracts Liked Songs, Liked Albums, Followed Artists, and the user's
    internal artist blocklist, saving them to the root of the backup directory.
    An empty collection leaves any previous CSV untouched and is reported as
    empty; a failed read is recorded on the report.
    """
    user = cast(TidalUser, cast(object, session.user))
    if not hasattr(user, "favorites"):
        if report is not None:
            report.failed.append("Favourites: no favourites on session")
        return

    async def _export_songs():
        try:
            songs = await fetch_all_async(user.favorites.tracks)
            if not songs:
                if report is not None:
                    report.empty.append("Liked Songs")
                return
            console.print(f"[cyan]Exporting {len(songs)} Liked Songs...[/cyan]")
            file_path = base_dir / "Liked Songs.csv"
            rows = await asyncio.to_thread(write_tracks_csv_sync, file_path, songs)
            if report is not None:
                report.add(file_path, kind="liked_songs", name="Liked Songs", rows=rows)
        except Exception as e:
            logger.error("Failed to export Liked Songs", error=str(e))
            if report is not None:
                report.failed.append(f"Liked Songs: {e}")

    async def _export_albums():
        try:
            albums = await fetch_all_async(user.favorites.albums)
            if not albums:
                if report is not None:
                    report.empty.append("Liked Albums")
                return
            console.print(f"[cyan]Exporting {len(albums)} Liked Albums...[/cyan]")
            file_path = base_dir / "Liked Albums.csv"
            rows = await asyncio.to_thread(write_albums_csv_sync, file_path, albums)
            if report is not None:
                report.add(file_path, kind="liked_albums", name="Liked Albums", rows=rows)
        except Exception as e:
            logger.error("Failed to export Liked Albums", error=str(e))
            if report is not None:
                report.failed.append(f"Liked Albums: {e}")

    async def _export_artists():
        try:
            artists = await fetch_all_async(user.favorites.artists)
            if not artists:
                if report is not None:
                    report.empty.append("Followed Artists")
                return
            console.print(f"[cyan]Exporting {len(artists)} Followed Artists...[/cyan]")
            file_path = base_dir / "Followed Artists.csv"
            rows = await asyncio.to_thread(write_artists_csv_sync, file_path, artists)
            if report is not None:
                report.add(file_path, kind="followed_artists", name="Followed Artists", rows=rows)
        except Exception as e:
            logger.error("Failed to export Followed Artists", error=str(e))
            if report is not None:
                report.failed.append(f"Followed Artists: {e}")

    async def _export_blocked():
        try:
            blocked = await execute_network(fetch_blocked_artists_strict, session)
            if not blocked:
                if report is not None:
                    report.empty.append("Blocked Artists")
                return
            console.print(f"[cyan]Exporting {len(blocked)} Blocked Artists...[/cyan]")
            file_path = base_dir / "Blocked Artists.csv"
            rows = await asyncio.to_thread(write_artists_csv_sync, file_path, blocked)
            if report is not None:
                report.add(file_path, kind="blocked_artists", name="Blocked Artists", rows=rows)
        except Exception as e:
            logger.error("Failed to export Blocked Artists", error=str(e))
            if report is not None:
                report.failed.append(f"Blocked Artists: {e}")

    async with asyncio.TaskGroup() as tg:
        tg.create_task(_export_songs())
        tg.create_task(_export_albums())
        tg.create_task(_export_artists())
        tg.create_task(_export_blocked())


async def export_user_playlists_to_disk(
    session: tidalapi.Session, base_dir: Path, report: ExportReport | None = None
) -> None:
    """
    Backs up user-created playlists and maps them into physical directories.

    Args:
        session (tidalapi.Session): The active, authenticated Tidal session.
        base_dir (Path): The root output directory for the backup.
        report (ExportReport | None): Records each written playlist and failures.
    """
    try:
        user = cast(TidalUser, cast(object, session.user))
        if user is None:
            logger.error("No authenticated user on the session; cannot export playlists")
            if report is not None:
                report.failed.append("Playlists: no authenticated user")
            return
        playlists = await fetch_all_async(user.playlists)

        # Deduplicate V1 playlists (Tidal API yields folder contents twice)
        unique_playlists = {}
        for pl in playlists:
            if pl.id not in unique_playlists:
                unique_playlists[pl.id] = pl
        playlists = list(unique_playlists.values())

        folder_map = await build_playlist_folder_map(session)
        console.print(f"[cyan]Exporting {len(playlists)} Playlists...[/cyan]")
        if not playlists and report is not None:
            report.empty.append("Playlists")

        allocator = UniquePathAllocator()
        failures: list[str] = []

        async def _export_one(pl: Any) -> None:
            normalized_pl_id = normalises_playlist_id(pl.id)
            folder_name = folder_map.get(normalized_pl_id)

            if folder_name:
                target_dir = base_dir / "Playlists" / folder_name
            else:
                target_dir = base_dir / "Playlists"

            try:
                await fetch_and_serialise_tracks(
                    pl.name,
                    target_dir,
                    pl.tracks,
                    "Playlist",
                    allocator,
                    report=report,
                    kind="playlist",
                    playlist_id=normalized_pl_id,
                    folder=folder_name,
                )
            except Exception as e:
                # TaskGroup cancels every sibling on the first unhandled
                # exception, so one bad playlist must not escape here.
                failures.append(f"{pl.name}: {e}")
                if report is not None:
                    report.failed.append(f"Playlist {pl.name}: {e}")
                logger.error("Export failed for {name}", name=pl.name, error=repr(e))

        await run_headless_tasks_async(playlists, _export_one)

        if failures:
            console.print(f"\n[bold red]{len(failures)} playlist(s) failed:[/bold red]")
            for detail in failures[:20]:
                console.print(f"  [dim]{detail}[/dim]")
    except Exception as e:
        logger.error("Failed to export playlists", error=str(e))
        if report is not None:
            report.failed.append(f"Playlists: {e}")


async def export_algorithmic_mixes_to_disk(
    session: tidalapi.Session, base_dir: Path, report: ExportReport | None = None
) -> None:
    """
    Captures a point-in-time snapshot of Tidal's dynamic radio stations.

    Algorithmic stations (like 'My Daily Discovery') shift constantly. This
    function polyfills missing endpoints in the `tidalapi` wrapper to capture
    the current state of these MixV2 objects, serialising them as standard
    static playlists for future restoration.

    Args:
        session (tidalapi.Session): The active, authenticated Tidal session.
        base_dir (Path): The root output directory for the backup.
    """
    target_dir = base_dir / "Mixes & Radios"
    user = cast(TidalUser, cast(object, session.user))

    try:
        all_stations = []

        if hasattr(user, "favorites"):
            if hasattr(user.favorites, "mixes"):
                mixes = await execute_network(user.favorites.mixes)
                if isinstance(mixes, list):
                    all_stations.extend(mixes)

            if hasattr(user.favorites, "radios"):
                radios = await execute_network(user.favorites.radios)
                if isinstance(radios, list):
                    all_stations.extend(radios)

        if not all_stations and hasattr(session, "mixes"):
            mixes_func = session.mixes
            mixes = await execute_network(mixes_func)
            if isinstance(mixes, list):
                all_stations.extend(mixes)

        if not all_stations:
            if report is not None:
                report.empty.append("Mixes & Radios")
            return

        console.print(f"[cyan]Snapshotting {len(all_stations)} Mixes & Radios...[/cyan]")

        allocator = UniquePathAllocator()
        failures: list[str] = []

        async def _export_station(station: Any) -> None:
            station_name = next(
                (
                    getattr(station, attr)
                    for attr in ("title", "name", "id")
                    if hasattr(station, attr)
                ),
                "Unknown Station",
            )
            fetch_target = None

            for attr in ("get_items", "get_tracks", "items", "tracks"):
                if hasattr(station, attr):
                    fetch_target = getattr(station, attr)
                    break

            if fetch_target is None and type(station).__name__ == "MixV2":

                def _get_v2_items(st=station):
                    try:
                        if not getattr(st, "_retrieved", False):
                            st.get()
                        return getattr(st, "_items", []) or []
                    except AttributeError:
                        # tidalapi stopped exposing these private attributes;
                        # skip rather than crash the whole export.
                        logger.debug(
                            "MixV2 station {name} missing private state", name=station_name
                        )
                        return []

                fetch_target = _get_v2_items

            if fetch_target is None:
                logger.warning(f"Station '{station_name}' has no track parsing function available.")
                if report is not None:
                    report.empty.append(f"Mix/Radio {station_name}")
                return

            if isinstance(fetch_target, list):

                def _wrap_list(items: list[Any]) -> Callable[..., list[Any]]:
                    return lambda **kwargs: items

                safe_fetch = _wrap_list(fetch_target)
            else:
                safe_fetch = fetch_target

            try:
                await fetch_and_serialise_tracks(
                    str(station_name),
                    target_dir,
                    safe_fetch,
                    "Mix/Radio",
                    allocator,
                    report=report,
                    kind="mix",
                    playlist_id=str(getattr(station, "id", "")) or None,
                    folder="Mixes & Radios",
                )
            except Exception as e:
                # TaskGroup cancels every sibling on the first unhandled
                # exception, so one bad station must not escape here.
                failures.append(f"{station_name}: {e}")
                if report is not None:
                    report.failed.append(f"Mix/Radio {station_name}: {e}")
                logger.error("Export failed for {name}", name=station_name, error=repr(e))

        await run_headless_tasks_async(all_stations, _export_station)

        if failures:
            console.print(f"\n[bold red]{len(failures)} mix(es)/radio(s) failed:[/bold red]")
            for detail in failures[:20]:
                console.print(f"  [dim]{detail}[/dim]")

    except Exception as e:
        logger.error("Failed to fetch algorithmic stations", error=str(e))
        if report is not None:
            report.failed.append(f"Mixes & Radios: {e}")
