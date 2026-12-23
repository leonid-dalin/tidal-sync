"""Offline export completeness and restore identity probes.

Drives the shipped CLI with controlled Tidal fakes so a failed category read
or a same-name playlist reproduces the same behaviour as a live account.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from types import SimpleNamespace as Record
from typing import Any

import pytest
from typer.testing import CliRunner

from tidal_sync import cli
from tidal_sync.engine import exporter, importer
from tidal_sync.engine.backup_manifest import MANIFEST_NAME

runner = CliRunner()


def track(track_id: str) -> Record:
    return Record(
        id=track_id,
        name=f"Track {track_id}",
        artist=Record(name="Artist"),
        album=Record(name="Album"),
        isrc="",
    )


def read_ids(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return [row["tidal_id"] for row in csv.DictReader(stream)]


class Destination:
    def __init__(self) -> None:
        self.id = 42
        self.playlist_list: list[Any] = []
        self.favorite_ids: list[str] = []
        self.favorites = Record(tracks=lambda: [], add_track=self.add_track)

    def playlists(self) -> list[Any]:
        return self.playlist_list[:]

    def create_playlist(self, name: str, description: str) -> Any:
        saved = Record(
            id=str(len(self.playlist_list) + 1),
            name=name,
            description=description,
            ids=[],
            folder=None,
        )
        saved.tracks = lambda: [track(tid) for tid in saved.ids]

        def add(ids: list[str], *, allow_duplicates: bool) -> list[str]:
            assert allow_duplicates is True
            saved.ids.extend(ids)
            return list(ids)

        saved.add = add
        self.playlist_list.append(saved)
        return saved

    def add_track(self, tid: str) -> bool:
        self.favorite_ids.append(tid)
        return True


def source_session(playlists: Any, songs: Any = lambda: [], blocked: Any = lambda: []) -> Any:
    def map_request(endpoint: str, params: dict[str, Any], parse: Any) -> list[Any]:
        assert endpoint == "users/42/blocks/artists"
        start = params["offset"]
        chunk = blocked()[start : start + params["limit"]]
        return [Record(id=tid, name=f"Artist {tid}") for tid in chunk]

    request = Record(map_request=map_request)
    favorites = Record(
        tracks=songs,
        albums=lambda: [],
        artists=lambda: [],
    )
    user = Record(id=42, playlists=playlists, favorites=favorites)
    return Record(user=user, request=request, parse_artist=lambda row: row, country_code="US")


@pytest.fixture
def io_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def export(src: Any, where: Path, folders: Any = None) -> Any:
    async def no_folders(_: Any) -> dict[str, str]:
        return {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "get_session", lambda profile="default": src)
        mp.setattr(exporter, "build_playlist_folder_map", folders or no_folders)
        return runner.invoke(cli.app, ["export", "--out", str(where)])


def restore(dest: Destination, where: Path) -> Any:
    async def ensure_folder(_: Any, name: str) -> str:
        return name

    async def assign(_: Any, pid: str, folder: str) -> bool:
        next(p for p in dest.playlist_list if p.id == pid).folder = folder
        return True

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "get_session", lambda profile="default": Record(user=dest))
        mp.setattr(importer, "ensure_v2_folder_exists", ensure_folder)
        mp.setattr(importer, "assign_playlist_to_v2_folder", assign)
        return runner.invoke(cli.app, ["import", str(where)])


def manifest_for(where: Path) -> dict[str, Any]:
    return json.loads((where / MANIFEST_NAME).read_text(encoding="utf-8"))


def test_failed_category_exits_one_and_keeps_earlier_backup(io_setup: Path) -> None:
    first_dir = io_setup / "first"
    second_dir = io_setup / "second"
    pl = Record(id="100", name="Daily", tracks=lambda: [track("11")])
    first = export(source_session(lambda: [pl], songs=lambda: [track("21")]), first_dir)
    assert first.exit_code == 0, first.output
    assert read_ids(first_dir / "Liked Songs.csv") == ["21"]
    assert read_ids(first_dir / "Playlists" / "Daily.csv") == ["11"]
    first_manifest = manifest_for(first_dir)
    assert first_manifest["status"] == "complete"
    assert sorted(entry["path"] for entry in first_manifest["files"]) == [
        "Liked Songs.csv",
        "Playlists/Daily.csv",
    ]
    first_bytes = {p.relative_to(first_dir): p.read_bytes() for p in first_dir.rglob("*.csv")}

    def fail_listing() -> Any:
        raise RuntimeError("fixture: read unavailable")

    second = export(source_session(lambda: [], songs=fail_listing), second_dir)
    assert second.exit_code == 1, second.output
    assert "Export incomplete" in second.output
    assert "Liked Songs: fixture: read unavailable" in second.output
    assert first_bytes == {
        p.relative_to(first_dir): p.read_bytes() for p in first_dir.rglob("*.csv")
    }
    assert manifest_for(first_dir)["status"] == "complete"
    second_manifest = manifest_for(second_dir)
    assert second_manifest["status"] == "incomplete"
    assert second_manifest["files"] == []
    assert "Liked Songs" not in second_manifest["empty"]
    assert "Playlists" in second_manifest["empty"]


def test_failed_export_into_fresh_destination_exits_one_with_no_csvs(io_setup: Path) -> None:
    fresh = io_setup / "fresh"

    def fail_listing() -> Any:
        raise RuntimeError("fixture: read unavailable")

    result = export(source_session(lambda: [], songs=fail_listing), fresh)
    assert result.exit_code == 1, result.output
    assert list(fresh.rglob("*.csv")) == []
    assert manifest_for(fresh)["status"] == "incomplete"


def test_restore_preserves_playlist_identity_and_reserved_names(io_setup: Path) -> None:
    where = io_setup / "identity"
    pl_a = Record(id="100", name="Daily", tracks=lambda: [track("11"), track("11"), track("12")])
    pl_b = Record(id="101", name="Daily", tracks=lambda: [track("21")])
    pl_c = Record(id="102", name="Liked Songs", tracks=lambda: [track("31")])
    pl_d = Record(id="103", name="Empty", tracks=lambda: [])

    async def folders(_: Any) -> dict[str, str]:
        return {"100": "A", "101": "B"}

    exported = export(
        source_session(
            lambda: [pl_a, pl_b, pl_c, pl_d],
            songs=lambda: [],
            blocked=lambda: ["41"],
        ),
        where,
        folders,
    )
    assert exported.exit_code == 0, exported.output
    assert read_ids(where / "Playlists" / "Empty.csv") == []
    assert (where / "Blocked Artists.csv").exists()
    entries = {entry["path"]: entry for entry in manifest_for(where)["files"]}
    assert entries["Playlists/A/Daily.csv"]["kind"] == "playlist"
    assert entries["Playlists/A/Daily.csv"]["playlist_id"] == "100"
    assert entries["Playlists/A/Daily.csv"]["folder"] == "A"
    assert entries["Playlists/Liked Songs.csv"]["kind"] == "playlist"
    assert entries["Playlists/Empty.csv"]["rows"] == 0
    assert entries["Blocked Artists.csv"]["kind"] == "blocked_artists"

    dest = Destination()
    restored = restore(dest, where)
    assert restored.exit_code == 0, restored.output
    assert "Skipping export-only file" in restored.output
    assert "file(s) failed" not in restored.output
    actual = sorted(
        [(p.name, p.folder or "", p.ids) for p in dest.playlist_list],
        key=lambda row: (row[0], row[1]),
    )
    assert actual == [
        ("Daily", "A", ["11", "11", "12"]),
        ("Daily", "B", ["21"]),
        ("Empty", "", []),
        ("Liked Songs", "", ["31"]),
    ]
    assert dest.favorite_ids == []


def test_repeated_restore_reuses_source_identity(io_setup: Path) -> None:
    where = io_setup / "identity"
    pl = Record(id="100", name="Daily", tracks=lambda: [track("11")])
    assert export(source_session(lambda: [pl]), where).exit_code == 0

    dest = Destination()
    assert restore(dest, where).exit_code == 0
    assert restore(dest, where).exit_code == 0
    assert [(p.name, p.ids) for p in dest.playlist_list] == [("Daily", ["11"])]


def test_legacy_directory_skips_export_only_file(io_setup: Path) -> None:
    where = io_setup / "legacy"
    (where / "Playlists").mkdir(parents=True)
    (where / "Liked Songs.csv").write_text(
        "track_name,artist_name,album_name,isrc,tidal_id\nSong,Artist,Album,,51\n",
        encoding="utf-8",
    )
    (where / "Playlists" / "Daily.csv").write_text(
        "track_name,artist_name,album_name,isrc,tidal_id\nSong,Artist,Album,,11\n",
        encoding="utf-8",
    )
    (where / "Blocked Artists.csv").write_text(
        "artist_name,tidal_id\nArtist 41,41\n",
        encoding="utf-8",
    )

    dest = Destination()
    result = restore(dest, where)
    assert result.exit_code == 0, result.output
    assert "Skipping export-only file" in result.output
    assert "file(s) failed" not in result.output
    assert dest.favorite_ids == ["51"]
    assert [(p.name, p.ids) for p in dest.playlist_list] == [("Daily", ["11"])]


def test_stale_files_are_not_restored_with_a_manifest(io_setup: Path) -> None:
    where = io_setup / "stale"
    pl = Record(id="100", name="Daily", tracks=lambda: [track("11")])
    assert export(source_session(lambda: [pl]), where).exit_code == 0
    (where / "Playlists" / "Old.csv").write_text(
        "track_name,artist_name,album_name,isrc,tidal_id\nOld,Artist,Album,,99\n",
        encoding="utf-8",
    )

    dest = Destination()
    result = restore(dest, where)
    assert result.exit_code == 0, result.output
    assert "Skipping file from an earlier run" in result.output
    assert [(p.name, p.ids) for p in dest.playlist_list] == [("Daily", ["11"])]
