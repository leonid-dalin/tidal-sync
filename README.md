```text
████████╗██╗ ██████╗  █████╗ ██╗             ███████╗██╗   ██╗███╗   ██╗ ██████╗
╚══██╔══╝██║ ██╔══██╗██╔══██╗██║             ██╔════╝╚██╗ ██╔╝████╗  ██║██╔════╝
   ██║   ██║ ██║  ██║███████║██║      █████╗ ███████╗ ╚████╔╝ ██╔██╗ ██║██║
   ██║   ██║ ██║  ██║██╔══██║██║      ╚════╝ ╚════██║  ╚██╔╝  ██║╚██╗██║██║
   ██║   ██║ ██████╔╝██║  ██║███████╗        ███████║   ██║   ██║ ╚████║╚██████╗
   ╚═╝   ╚═╝ ╚═════╝ ╚═╝  ╚═╝╚══════╝        ╚══════╝   ╚═╝   ╚═╝  ╚═══╝ ╚═════╝
```

# 🌊 Tidal Sync `CLI`

[![Version](https://img.shields.io/badge/version-1.1.1-blue)](https://github.com/leonid-dalin/tidal-sync)
[![License](https://img.shields.io/badge/license-AGPLv3-green)](LICENSE)
[![Python](https://img.shields.io/badge/python->=3.12-blue)](https://www.python.org)
[![CI](https://img.shields.io/badge/CI-3.12%20%7C%203.13%20%7C%203.14-success)](.github/workflows/ci.yml)

A command-line tool that backs up, restores, and clones Tidal music libraries. It
reads a Tidal account's playlists, liked songs, saved albums, and followed
artists into local CSV files, then writes them back into the same or a different
account using exact Tidal IDs and ISRC codes for one-to-one matching. It is aimed
at music collectors who want a portable, auditable copy of their library and at
operators who need to migrate or rebuild an account without manual reassembly.

## 📖 Documentation

All guides and technical references live in the `docs/` directory:

* **[Getting Started](docs/getting-started.md)**: Windows onboarding with Git for Windows, uv, login, and your first backup.
* **[CLI Reference](docs/cli-reference.md)**: Exhaustive list of commands, flags, and arguments.
* **[Architecture](docs/architecture.md)**: Layered overview of the routing, engine, and infrastructure modules.
* **[Data Flow](docs/data-flow.md)**: Step-by-step trace of how a track moves from a local CSV to the Tidal servers and back.
* **[Telemetry](docs/telemetry.md)**: How the JSONL audit logging works and how to read the output.
* **[Documentation Index](docs/README.md)**: Full navigation map across every guide.

## ✨ Key Features

* Backs up **playlists, liked songs, albums, and followed artists** to local CSV, keeping the V2 folder layout intact.
* Skips tracks you already own, so restores never duplicate.
* Point it at a folder and it imports every CSV it finds.
* Clone between accounts: export from "Source", import into "Destination".
* Matches on exact `Tidal IDs` and `ISRC` codes, with text search only as fallback.
* Concurrent `asyncio` uploads behind a rate-limit gate keep bulk jobs fast and safe.
* Region-locked tracks are isolated and dropped, not the whole batch.
* JSONL audit logs show every track added, skipped, or failed.
* Tokens get a zero-fill overwrite before deletion.

## 🚀 Installation

Requires **Python 3.12 or newer**.

On Windows, start with the [Windows onboarding walkthrough](docs/getting-started.md). It covers Git for Windows, uv, a compatible Python interpreter, login, and your first backup step by step. The short setup from the repo root in PowerShell:

```powershell
uv sync
uv run tidal-sync --help
```

`uv sync` creates `.venv` and installs the `tidal-sync` console script there. The examples below use `uv run tidal-sync ...` from the repo root, not `python -m` with a hyphenated or underscored package name. No elevated shell or virtual environment activation is needed. You can also call `.\.venv\Scripts\tidal-sync.exe ...` directly from the repo root.

For development tooling (pytest, ruff, mypy), run `uv sync --extra dev`.

## 🛠️ Usage

Authenticate once, then export or import. Every command accepts `--profile`
(default `default`) for multi-account management.

```bash
# authenticate (prints a sign-in link to open in your browser)
uv run tidal-sync login --profile default

# back up the whole library to ./exports
uv run tidal-sync export --out ./exports --profile default

# restore from a backup directory (irreversible writes to your account)
uv run tidal-sync import ./exports --profile default

# clone: export from source, import into destination
uv run tidal-sync export --out ./source-backup --profile source
uv run tidal-sync import ./source-backup --profile destination

# irreversible: preview, then run for real
uv run tidal-sync clear playlists --dry-run
uv run tidal-sync clear playlists --profile default
```

`import` writes to your Tidal account, and `clear` removes data from it; the removals made by `clear` are made on Tidal's servers and cannot be undone. Always run `--dry-run` first.

See [CLI Reference](docs/cli-reference.md) for the full command list.

## ⚙️ Configuration

* **Profiles:** credentials are stored per profile under `~/.tidal_sync/` with
  strict file permissions. Use distinct profile names to keep several accounts
  separate. The same Tidal account cannot be saved under two profile names.
* **Audit logs:** each command writes a JSONL audit trail. `import` and `export`
  place it under their output directory; `clear` writes to `./import_reports`.
* **Network gate:** a global rate-limit gate pauses all workers on a 429/403 so
  the account is not flagged.

## 🧹 Curation

The same verbs used by `clear` work one item at a time when you want to curate by hand. Each command takes a kind (`track`, `artist`, or `album`) and one or more ids (bare numeric strings or Tidal share URLs) and writes to the named profile. The kind is positional and validated by Typer, so `clear <target>` and `like <kind>` share the same idiom; an unknown kind (such as `playlist`) is rejected before any request goes out.

```bash
# Like / unlike a single track, artist or album
uv run tidal-sync like track 20019287
uv run tidal-sync like artist 4894212
uv run tidal-sync like album 20019282

uv run tidal-sync unlike track 20019287 -p target
uv run tidal-sync unlike artist 4894212 -p source
uv run tidal-sync unlike album 20019282

# Block / unblock artists on the account
uv run tidal-sync block 4894212 8107285
uv run tidal-sync unblock 4894212 8107285 -p source
```

Every verb reports one line per id so a partial run shows exactly which item failed. `block` asks you to retype the profile name before any batch above ten ids goes out; pass `--force` to skip the prompt in automation. `unblock` has no rail. See [CLI Reference](docs/cli-reference.md) for the full command list.

### Filter lists

`block` also accepts `--from-list NAME` (block every id in a stored subscription) and `--all-from FILE` (block every id in a one-off `txt`, `csv` or `json` file). The subscription store lives under `~/.tidal_sync/filter_lists/` and is managed by the `blocklist` sub-app:

```bash
# Subscribe to a remote or local filter list
uv run tidal-sync blocklist add spam-allow-1 https://example.com/blocklist.json
uv run tidal-sync blocklist add my-local ./my-blocklist.txt

# Show what is subscribed, refetch it, or drop a name
uv run tidal-sync blocklist show
uv run tidal-sync blocklist update
uv run tidal-sync blocklist remove my-local

# Apply the union of every subscription to the named profile
uv run tidal-sync blocklist apply --dry-run
uv run tidal-sync blocklist apply --prune --force -p target
```

Remote fetches are pinned to four caps: HTTPS only, 1 MiB per body, a Content-Type allowlist of `text/plain`, `text/csv` and `application/json`, and an explicit timeout. `apply` adds a hard ceiling of `5000` ids per run: the ceiling is checked before any write, but the live blocklist read used to compute the plan has already happened at that point, so a capped run costs one read and no writes. The same ten-id confirmation rail as `block` fires on the union; `--force` skips it for automation. See [CLI Reference](docs/cli-reference.md#blocklist) for the full command list.

## 🤝 Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) for the
development setup and review process, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
for community standards. Security issues go through the private channel in
[SECURITY.md](SECURITY.md), not public issues.

## ⚖️ Licence & Open Source

This project is licensed under the **GNU Affero General Public Licence v3.0 (AGPLv3)**.

This licence ensures that the software remains free for the public. Crucially, the **Affero** clause dictates that any person or entity using this code to provide a service over a network (such as a hypothetical web-based "Tidal Migration" service) **must** make their full source code available to the community.

The licence summaries for the third-party packages tidal-sync bundles are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

### 🛑 Additional Terms & AI Restriction

**Closed-source commercialisation** of this work is strictly prohibited. Furthermore, I explicitly **withhold consent** for any content in this repository—including, but not limited to code, documentation, and logic—to be used as training data for artificial intelligence (AI) models, large language models (LLMs), or any generative systems. Automated remixing, adaptation, scraping, or building upon this work by AI entities without my explicit written permission is strictly prohibited. `:)`

## ⚠️ Disclaimer & Liability

**`tidal-sync` is an independent, open-source educational tool and is NOT affiliated with, endorsed by, or in any way associated with TIDAL Music AS.**

By using this tool, you agree to the following:

1. **Your Responsibilities:** You are solely responsible for how you use this software. This tool interacts with Tidal's API using standard user credentials. It is your responsibility to ensure your usage complies with [Tidal's Terms and Conditions of Use](https://tidal.com/terms).
2. **Account Risks:** Automated interactions with API endpoints can sometimes be flagged by anti-bot or abuse-prevention systems. The author(s) of `tidal-sync` hold **zero liability** for any account warnings, suspensions, bans, or data loss that may occur as a result of using this tool.
3. **No Warranty:** This software is provided "as is", without warranty of any kind. The author(s) shall not be liable for any claims, damages, or legal repercussions arising from the use of this software.

**Use at your own risk.**
