"""Regressions for the PR 7 review findings.

Covers interrupted manifest publication, failed optional reads, exact source
identity, partial restore retries and pre-write restore validation.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace as Record
from typing import Any

import pytest
from typer.testing import CliRunner

from tidal_sync import cli
from tidal_sync.engine.backup_manifest import MANIFEST_NAME

runner = CliRunner()


def track(tid: str) -> Record:
    return Record(
        id=tid,
        name=f"Track {tid}",
        artist=Record(name="Artist"),
        album=Record(name="Album"),
        isrc="",
    )


def playlist(pid: str, name: str, ids: list[str]) -> Record:
    return Record(id=pid, name=name, tracks=lambda: [track(i) for i in ids])


def empty() -> list[Any]:
    return []


def failed() -> Any:
    raise RuntimeError("fixture: read unavailable")


class Account:
    def __init__(
        self,
        playlists: list[Any] | None = None,
        songs: Any = empty,
        blocked: list[str] | None = None,
        folders: dict[str, tuple[str, list[str]]] | None = None,
        fail_blocked: bool = False,
        fail_folders: bool = False,
        fail_move: bool = False,
    ) -> None:
        self.id = 42
        self.playlist_list = list(playlists or [])
        self.blocked = list(blocked or [])
        self.folders = dict(folders or {})
        self.fail_blocked = fail_blocked
        self.fail_folders = fail_folders
        self.fail_move = fail_move
        self.writes: list[tuple[Any, ...]] = []
        self.likes: list[str] = []
        self.favorites = Record(tracks=songs, albums=empty, artists=empty, add_track=self.like)

    def as_session(self) -> Any:
        return Record(
            user=self,
            request=self,
            parse_artist=lambda row: row,
            config=Record(api_v2_location="fixture"),
            country_code="US",
        )

    def playlists(self) -> list[Any]:
        return self.playlist_list[:]

    def like(self, item: str) -> bool:
        self.writes.append(("like", item))
        self.likes.append(item)
        return True

    def map_request(self, endpoint: str, params: dict[str, Any], parse: Any) -> list[Any]:
        assert endpoint == "users/42/blocks/artists"
        if self.fail_blocked:
            failed()
        offset = params["offset"]
        return [
            Record(id=i, name=f"Artist {i}")
            for i in self.blocked[offset : offset + params["limit"]]
        ]

    def request(
        self, method: str, path: str, *, params: dict[str, Any], data: Any, base_url: Any
    ) -> Any:
        if method == "GET" and path.endswith("/flattened"):
            if self.fail_folders:
                failed()
            payload = {
                "items": [
                    {"data": {"uuid": key, "name": entry[0]}} for key, entry in self.folders.items()
                ]
            }
        elif method == "GET" and path == "my-collection/playlists/folders":
            payload = {"items": [{"id": key} for key in self.folders[params["folderId"]][1]]}
        elif method == "PUT" and path.endswith("/create-folder"):
            key = f"folder-{len(self.folders) + 1}"
            self.folders[key] = (params["name"], [])
            self.writes.append(("create-folder", params["name"]))
            payload = {"data": {"uuid": key}}
        elif method == "PUT" and path.endswith("/move"):
            pid = params["trns"].split(":")[-1]
            self.writes.append(("move", pid, params["folderId"]))
            if self.fail_move:
                raise RuntimeError("fixture: move refused")
            target = next(item for item in self.playlist_list if item.id == pid)
            target.folder = self.folders[params["folderId"]][0]
            payload = {}
        else:
            raise AssertionError((method, path, params))
        return Record(json=lambda: payload)

    def create_playlist(self, name: str, description: str) -> Any:
        pid = f"dst-{len(self.playlist_list) + 1}"
        saved = Record(id=pid, name=name, ids=[], description=description, folder=None)
        saved.tracks = lambda: [track(i) for i in saved.ids]

        def add(ids: list[str], *, allow_duplicates: bool) -> list[str]:
            assert allow_duplicates is True
            self.writes.append(("add", saved.name, tuple(ids)))
            saved.ids.extend(ids)
            return list(ids)

        saved.add = add
        self.playlist_list.append(saved)
        self.writes.append(("create", name, description))
        return saved

    def snapshot(self) -> list[tuple[str, str, list[str]]]:
        return sorted((p.name, p.folder or "-", p.ids) for p in self.playlist_list)


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def export(src: Account, where: Path) -> Any:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "get_session", lambda profile="default": src.as_session())
        return runner.invoke(cli.app, ["export", "--out", str(where)])


def restore(dest: Account, where: Path) -> Any:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "get_session", lambda profile="default": dest.as_session())
        return runner.invoke(cli.app, ["import", str(where)])


def manifest(where: Path) -> dict[str, Any]:
    return json.loads((where / MANIFEST_NAME).read_text(encoding="utf-8"))


def test_interrupted_publish_refuses_restore_before_account_writes(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = isolated / "original"
    assert export(Account([playlist("source-old", "Daily", ["71"])]), original).exit_code == 0
    old_manifest = (original / MANIFEST_NAME).read_bytes()
    old_csv = (original / "Playlists" / "Daily.csv").read_bytes()

    interrupted = isolated / "interrupted"
    real_replace = os.replace

    def fail_publish(src: Any, dest: Any) -> Any:
        if dest == interrupted / MANIFEST_NAME:
            raise OSError("fixture: manifest rename refused")
        return real_replace(src, dest)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_publish)
        incomplete = export(Account([playlist("source-new", "Daily", ["81"])]), interrupted)

    assert incomplete.exit_code == 1
    assert not (interrupted / MANIFEST_NAME).exists()
    assert (interrupted / "Playlists" / "Daily.csv").read_bytes() != old_csv
    (interrupted / MANIFEST_NAME).write_bytes(old_manifest)

    dest = Account()
    result = restore(dest, interrupted)
    assert result.exit_code == 1, result.output
    assert "do not match the run record" in " ".join(result.output.split())
    assert dest.writes == []
    assert (original / "Playlists" / "Daily.csv").read_bytes() == old_csv

    intact = Account()
    assert restore(intact, original).exit_code == 0
    assert intact.snapshot() == [("Daily", "-", ["71"])]


@pytest.mark.parametrize("subject", ["blocked", "folders"])
def test_failed_optional_reads_make_export_incomplete(isolated: Path, subject: str) -> None:
    where = isolated / f"failed-{subject}"
    src = Account(
        [playlist("src-101", "Daily", ["11"])],
        blocked=["41"],
        folders={"f1": ("A", ["src-101"])},
        fail_blocked=subject == "blocked",
        fail_folders=subject == "folders",
    )
    result = export(src, where)
    record = manifest(where)
    assert result.exit_code == 1, result.output
    assert record["status"] == "incomplete"
    assert any(
        ("Blocked Artists" if subject == "blocked" else "Playlists") in failure
        for failure in record["failed"]
    )
    if subject == "blocked":
        assert "Blocked Artists" not in record["empty"]


def test_genuinely_empty_categories_still_succeed(isolated: Path) -> None:
    where = isolated / "empty"
    result = export(Account(), where)
    record = manifest(where)
    assert result.exit_code == 0, result.output
    assert record["status"] == "complete"
    assert record["failed"] == []
    assert "Blocked Artists" in record["empty"]
    assert "Playlists" in record["empty"]


def test_exact_source_identity_ignores_unrelated_descriptions(isolated: Path) -> None:
    uuid = "fc176a87-83d9-4c75-9cd3-b2e9352d0bff"
    where = isolated / "unrelated"
    assert export(Account([playlist(uuid, "Daily", ["11"])]), where).exit_code == 0
    dest = Account()
    existing = dest.create_playlist(
        "Different", f"Notes: source:{uuid} is a reference, not this playlist."
    )
    existing.ids = ["71"]

    result = restore(dest, where)
    assert result.exit_code == 0, result.output
    assert dest.snapshot() == [("Daily", "-", ["11"]), ("Different", "-", ["71"])]


def test_prefix_source_description_never_matches(isolated: Path) -> None:
    where = isolated / "prefix"
    assert export(Account([playlist("src-100", "Daily", ["11"])]), where).exit_code == 0
    dest = Account()
    existing = dest.create_playlist("Different", "Imported via tidal-sync <3 | source:src-1000")
    existing.ids = ["71"]

    result = restore(dest, where)
    assert result.exit_code == 0, result.output
    assert dest.snapshot() == [("Daily", "-", ["11"]), ("Different", "-", ["71"])]


def test_partial_retry_fills_missing_positions_and_complete_repeat_is_noop(
    isolated: Path,
) -> None:
    where = isolated / "partial"
    assert export(Account([playlist("src-100", "Daily", ["11", "11", "12"])]), where).exit_code == 0
    dest = Account()
    existing = dest.create_playlist("Daily", "Imported via tidal-sync <3 | source:src-100")
    existing.ids = ["11"]

    first = restore(dest, where)
    assert first.exit_code == 0, first.output
    assert dest.snapshot() == [("Daily", "-", ["11", "11", "12"])]

    second = restore(dest, where)
    assert second.exit_code == 0, second.output
    assert dest.snapshot() == [("Daily", "-", ["11", "11", "12"])]


@pytest.mark.parametrize("mode", ["nonempty", "empty"])
def test_missing_listed_csvs_abort_before_account_writes(isolated: Path, mode: str) -> None:
    where = isolated / f"missing-{mode}"
    assert (
        export(
            Account([playlist("src-1", "Daily", [] if mode == "empty" else ["71"])]), where
        ).exit_code
        == 0
    )
    (where / "Playlists" / "Daily.csv").unlink()

    dest = Account()
    result = restore(dest, where)
    assert result.exit_code == 1, result.output
    assert "missing" in result.output
    assert dest.writes == []


def test_failed_folder_move_is_an_incomplete_restore(isolated: Path) -> None:
    where = isolated / "identity"
    src = Account(
        [playlist("src-100", "Daily", ["11"])],
        folders={"f1": ("A", ["src-100"])},
    )
    assert export(src, where).exit_code == 0

    healthy = Account()
    assert restore(healthy, where).exit_code == 0
    assert healthy.snapshot() == [("Daily", "A", ["11"])]

    dest = Account(fail_move=True)
    result = restore(dest, where)
    assert result.exit_code == 1, result.output
    assert "1 file(s) failed" in result.output
    assert any(entry[0] == "move" for entry in dest.writes)


def test_manifest_records_content_digest(isolated: Path) -> None:
    where = isolated / "digests"
    assert export(Account([playlist("src-1", "Daily", ["71"])]), where).exit_code == 0
    entry = manifest(where)["files"][0]
    expected = hashlib.sha256((where / entry["path"]).read_bytes()).hexdigest()
    assert entry["sha256"] == expected


def test_restore_refuses_when_a_second_export_lands_after_validation(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tidal_sync.engine import importer

    where = isolated / "concurrent"
    assert export(Account([playlist("source-old", "Daily", ["71"])]), where).exit_code == 0
    verify = importer._verify_manifest_files

    def verify_then_publish(base: Path, entries: list[Any]) -> list[str]:
        problems = verify(base, entries)
        assert not problems
        csv = base / "Playlists" / "Daily.csv"
        csv.write_bytes(
            b"\xef\xbb\xbftrack_name,artist_name,album_name,isrc,tidal_id\r\n"
            b"Track 81,Artist,Album,,81\r\n"
        )
        record = json.loads((base / MANIFEST_NAME).read_text(encoding="utf-8"))
        record["files"][0]["playlist_id"] = "source-new"
        record["files"][0]["sha256"] = hashlib.sha256(csv.read_bytes()).hexdigest()

        (base / MANIFEST_NAME).write_text(json.dumps(record), encoding="utf-8")
        return []

    dest = Account()
    with monkeypatch.context() as mp:
        mp.setattr(importer, "_verify_manifest_files", verify_then_publish)
        result = restore(dest, where)

    assert result.exit_code == 1, result.output
    assert "do not match the run record" in " ".join(result.output.split())
    assert dest.writes == []
    assert manifest(where)["files"][0]["playlist_id"] == "source-new"

    fresh_dir = isolated / "new-run"
    assert export(Account([playlist("source-new", "Daily", ["81"])]), fresh_dir).exit_code == 0
    fresh = Account()
    assert restore(fresh, fresh_dir).exit_code == 0
    assert fresh.snapshot() == [("Daily", "-", ["81"])]
    assert "source:source-new" in fresh.playlist_list[0].description


def test_retry_with_out_of_order_destination_is_refused(isolated: Path) -> None:
    where = isolated / "out-of-order"
    assert export(Account([playlist("src-100", "Daily", ["11", "11", "12"])]), where).exit_code == 0
    dest = Account()
    existing = dest.create_playlist("Daily", "Imported via tidal-sync <3 | source:src-100")
    existing.ids = ["11", "12"]

    result = restore(dest, where)
    assert result.exit_code == 1, result.output
    assert "cannot restore playlist" in result.output
    assert not any(entry[0] == "add" for entry in dest.writes)
    assert existing.ids == ["11", "12"]


def test_incomplete_export_message_names_only_this_runs_files(isolated: Path) -> None:
    where = isolated / "mixed"
    result = export(Account([playlist("source-new", "Daily", ["81"])], songs=failed), where)
    assert result.exit_code == 1, result.output
    assert "Playlists/Daily.csv" in result.output
    assert (where / "Playlists" / "Daily.csv").exists()
    assert "Earlier CSVs were left untouched." not in result.output
    assert "Files written by this run are listed above" in result.output


def test_export_refuses_existing_empty_directory_before_auth(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = isolated / "empty-dir"
    where.mkdir()
    calls: list[str] = []
    monkeypatch.setattr(cli, "get_session", lambda profile="default": calls.append(profile))

    result = runner.invoke(cli.app, ["export", "--out", str(where)])

    flat = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "Output directory already exists" in flat
    assert str(where) in flat.replace(" ", "")
    assert "Choose a new --out path." in flat
    assert calls == []
    assert list(where.iterdir()) == []


def test_export_refuses_existing_regular_file_before_auth(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = isolated / "regular-file"
    where.write_bytes(b"do not touch")
    calls: list[str] = []
    monkeypatch.setattr(cli, "get_session", lambda profile="default": calls.append(profile))

    result = runner.invoke(cli.app, ["export", "--out", str(where)])

    flat = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "Output directory already exists" in flat
    assert str(where) in flat.replace(" ", "")
    assert calls == []
    assert where.read_bytes() == b"do not touch"


def test_export_refuses_existing_backup_without_changing_bytes(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = isolated / "backup"
    assert export(Account([playlist("winner-src", "Daily", ["71"])]), where).exit_code == 0
    before = {p.relative_to(where): p.read_bytes() for p in where.rglob("*") if p.is_file()}
    calls: list[str] = []
    monkeypatch.setattr(cli, "get_session", lambda profile="default": calls.append(profile))

    result = runner.invoke(cli.app, ["export", "--out", str(where), "--profile", "default"])

    assert result.exit_code == 1, result.output
    assert "Choose a new --out path." in " ".join(result.output.split())
    assert calls == []
    assert before == {p.relative_to(where): p.read_bytes() for p in where.rglob("*") if p.is_file()}


_RACE_BOOTSTRAP = """
import sys, time
from pathlib import Path
from unittest.mock import patch
from typer.testing import CliRunner
from tidal_sync import cli
from test_backup_integrity_review import Account, playlist

role, out_arg, ready, resume, auth = sys.argv[1:6]
out, ready, resume, auth = Path(out_arg), Path(ready), Path(resume), Path(auth)
track = '71' if role == 'winner' else '81'
source = 'winner-src' if role == 'winner' else 'loser-src'
account = Account([playlist(source, 'Daily', [track])])

def get_session(profile='default'):
    if role == 'winner':
        ready.write_text('claimed')
        while not resume.exists():
            time.sleep(0.02)
    else:
        auth.write_text('authenticated')
    return account.as_session()

with patch.object(cli, 'get_session', get_session):
    result = CliRunner().invoke(cli.app, ['export', '--out', str(out)])
sys.stdout.write(result.output or '')
raise SystemExit(result.exit_code)
"""


def test_two_process_race_claims_output_once(isolated: Path) -> None:
    import subprocess
    import sys

    out = isolated / "race"
    ready = isolated / "claimed"
    resume = isolated / "resume"
    auth = isolated / "loser-auth"
    env = os.environ.copy()
    src = str(Path(__file__).resolve().parent.parent / "src")
    tests = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (src, tests, env.get("PYTHONPATH")) if part
    )

    winner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _RACE_BOOTSTRAP,
            "winner",
            str(out),
            str(ready),
            str(resume),
            str(auth),
        ],
        cwd=isolated,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    claim_failed = False
    loser: subprocess.CompletedProcess[str] | None = None
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and winner.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if not ready.exists():
            claim_failed = True
        else:
            loser = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    _RACE_BOOTSTRAP,
                    "loser",
                    str(out),
                    str(ready),
                    str(resume),
                    str(auth),
                ],
                cwd=isolated,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert loser.returncode == 1, loser.stdout + loser.stderr
            assert "Output directory already exists" in " ".join(loser.stdout.split())
            assert not auth.exists(), "loser reached authentication"
            assert not (out / MANIFEST_NAME).exists()
            assert list(out.rglob("*.csv")) == []
    finally:
        resume.write_text("go")
        winner_out, winner_err = winner.communicate(timeout=30)

    assert not claim_failed and loser is not None, (
        f"winner did not claim the directory (exit {winner.returncode}): {winner_out} {winner_err}"
    )
    assert ready.exists(), f"winner did not claim the directory: {winner_out} {winner_err}"
    assert winner.returncode == 0, winner_out + winner_err
    entries = [e for e in manifest(out)["files"] if e["kind"] == "playlist"]
    assert [e["playlist_id"] for e in entries] == ["winner-src"]
    assert "81" not in (out / "Playlists" / "Daily.csv").read_text(encoding="utf-8-sig")
    dest = Account()
    assert restore(dest, out).exit_code == 0
    assert dest.snapshot() == [("Daily", "-", ["71"])]
    assert "source:winner-src" in dest.playlist_list[0].description
