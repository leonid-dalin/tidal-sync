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

"""Backup record and per-run export outcome.

Export writes one record listing the files produced by that run, the empty
collections and the failures. Import uses the record to restore collection
type and identity without guessing them from CSV filenames, while still
supporting older directories written before the record existed.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import orjson

from ..domain.exceptions import BackupFileError

MANIFEST_NAME = ".tidal-sync-manifest.json"
_MANIFEST_VERSION = 2


@dataclass
class BackupEntry:
    path: str
    kind: str
    name: str
    rows: int
    sha256: str
    playlist_id: str | None = None
    folder: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackupEntry:
        try:
            raw_path = str(data["path"])
            path = Path(raw_path)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("path must stay inside the backup directory")
            digest = str(data["sha256"])
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
                raise ValueError("invalid content digest")
            return cls(
                path=raw_path,
                kind=str(data["kind"]),
                name=str(data["name"]),
                rows=int(data["rows"]),
                sha256=digest.lower(),
                playlist_id=(
                    str(data["playlist_id"]) if data.get("playlist_id") is not None else None
                ),
                folder=str(data["folder"]) if data.get("folder") is not None else None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BackupFileError(f"{MANIFEST_NAME}: invalid entry {data!r}: {exc}") from exc


@dataclass
class ExportReport:
    written: list[BackupEntry] = field(default_factory=list)
    empty: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    root: Path = Path(".")

    @property
    def incomplete(self) -> bool:
        return bool(self.failed)

    def merge(self, other: ExportReport) -> None:
        self.written.extend(other.written)
        self.empty.extend(other.empty)
        self.failed.extend(other.failed)

    def add(
        self,
        path: Path,
        *,
        kind: str,
        name: str,
        rows: int,
        playlist_id: str | None = None,
        folder: str | None = None,
    ) -> None:
        self.written.append(
            BackupEntry(
                path=path.relative_to(self.root).as_posix(),
                kind=kind,
                name=name,
                rows=rows,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                playlist_id=playlist_id,
                folder=folder,
            )
        )
        if rows == 0:
            self.empty.append(name)

    def save(self, base_dir: Path) -> Path:
        base_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": _MANIFEST_VERSION,
            "run_id": self.run_id,
            "created_at": datetime.now(UTC).isoformat(),
            "status": "incomplete" if self.incomplete else "complete",
            "files": [entry.to_dict() for entry in self.written],
            "empty": self.empty,
            "failed": self.failed,
        }
        target = base_dir / MANIFEST_NAME
        temp = target.with_name(target.name + ".part")
        try:
            with open(temp, "wb") as f:
                f.write(orjson.dumps(payload, option=orjson.OPT_INDENT_2))
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, target)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return target


def load_manifest(base_dir: Path) -> dict[str, Any] | None:
    path = base_dir / MANIFEST_NAME
    if not path.exists():
        return None
    try:
        data = orjson.loads(path.read_bytes())
    except (orjson.JSONDecodeError, OSError) as exc:
        raise BackupFileError(f"{MANIFEST_NAME}: could not read backup record: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != _MANIFEST_VERSION:
        raise BackupFileError(f"{MANIFEST_NAME}: unsupported backup record")
    if not isinstance(data.get("files"), list):
        raise BackupFileError(f"{MANIFEST_NAME}: missing file list")
    return data
