# Getting started with tidal-sync on Windows

This walkthrough takes you from an empty folder to your first Tidal backup in PowerShell. It uses a normal PowerShell window and one copyable path. You do not need an elevated shell, a pre-installed Python, or virtual environment activation.

## Install Git and uv

1. Install [Git for Windows](https://git-scm.com/download/win). The default installer options are fine.
2. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) using the Windows instructions on that page.
3. Open a new, normal PowerShell window in a folder you own, such as `C:\Users\<you>\Documents`, and check both tools:

```powershell
git --version
uv --version
```

Each command must print a version number. If PowerShell reports that a command is not recognised, see [Troubleshooting](#troubleshooting).

`tidal-sync` requires Python 3.12 or newer. You can let uv provide a compatible interpreter: `uv sync` downloads and manages Python 3.12+ when your machine does not already have a suitable version. If you already have Python 3.12 or newer installed, uv uses it.

## First backup on Windows

Run these steps in the same PowerShell window, in order. Every command uses `uv run`, so you stay outside an activated virtual environment.

1. Clone the repository:

```powershell
git clone https://github.com/leonid-dalin/tidal-sync.git
```

Expect a clone progress report ending with `done.`. A `tidal-sync` folder appears in your working folder.

2. Enter the repository:

```powershell
cd tidal-sync
```

The prompt now shows the `tidal-sync` folder. Run every remaining command from here.

3. Install the project:

```powershell
uv sync
```

Expect uv to create `.venv`, download a compatible Python if needed, and install `tidal-sync` with its dependencies. It finishes with a summary of the installed packages.

4. Check the CLI:

```powershell
uv run tidal-sync --help
```

Expect the top-level help output to list the commands, including `login`, `logout`, `export`, `import`, `clear`, and `profiles`.

5. Log in:

```powershell
uv run tidal-sync login --profile default
```

On first login, the CLI prints a sign-in link in PowerShell. Open that link in your browser, sign in to Tidal, then come back to PowerShell and wait for the confirmation message that profile `default` was saved. The session is stored under your user profile in `%USERPROFILE%\.tidal_sync\default.json`.

6. Export your library:

```powershell
uv run tidal-sync export --out ./exports --profile default
```

Expect progress output as the CLI reads your library and writes CSV files into `.\exports` inside the repo folder, including a `Playlists` tree. To list the playlist CSVs:

```powershell
Get-ChildItem ./exports/Playlists -Recurse -Filter *.csv
```

Every export requires a new `--out` directory. `./exports` works for the first run; a repeat must use a different path, since an existing directory or file is refused before authentication. An interrupted or incomplete run is never removed or reclaimed automatically.

If a category is empty, `tidal-sync` writes no file for it.

7. Log out (optional):

```powershell
uv run tidal-sync logout --profile default
```

This removes the saved local session for `default` by wiping the token file before deleting it. Skip this step if you plan to run more exports later.

From the repo root, you can also call the installed launcher directly as `.\.venv\Scripts\tidal-sync.exe` instead of `uv run tidal-sync`. For example, `.\.venv\Scripts\tidal-sync.exe --help` prints the same command list.

## Return visit

1. Open a new, normal PowerShell window in the folder that holds `tidal-sync` and enter the existing clone:

```powershell
cd .\tidal-sync
```

Your `.venv` from the first visit stays in the clone. If you removed it, run `uv sync` once before the next step.

2. Check the saved local session:

```powershell
uv run tidal-sync profiles
```

`profiles` reads only the local token files under `%USERPROFILE%\.tidal_sync\` and makes no Tidal requests. If `default` appears in the list, skip logging in. Sign in again only if you ran `logout`, deleted the token file, moved to another computer, or the saved session stopped working:

```powershell
uv run tidal-sync login --profile default
```

3. Use a new folder for every backup, even when two runs happen on the same day. Set `$backup` once at the top of the snippet, check that the path does not exist, then export and list the CSVs under that same path:

```powershell
$backup = "./exports-2026-12-23"
if (Test-Path $backup) {
    throw "That folder already exists. Choose a new backup path."
}
uv run tidal-sync export --out $backup --profile default
Get-ChildItem "$backup/Playlists" -Recurse -Filter *.csv
```

For a second backup on the same day, change only `$backup` to `"./exports-2026-12-23_173000"` and rerun the same snippet.

Do not take a CSV in a reused folder as proof of the latest export. A reused folder can still contain files from an earlier backup, and a partial export can replace some CSVs while leaving others from the previous run. Use a fresh folder for every backup and inspect the CSVs under that exact folder.

## Contributor setup

Install the development extras from the repo root when you plan to work on the code:

```powershell
uv sync --extra dev
```

Then run the checks with `uv run pytest`, `uv run ruff check src tests`, `uv run ruff format --check src tests`, and `uv run mypy src`. See [CONTRIBUTING.md](../CONTRIBUTING.md) for the full gate.

If you already have Python 3.12 or newer on PATH, create your own virtual environment first and install the project with its development extras:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\tidal-sync.exe --help
```

That path keeps the development install inside `.venv`, with no global install or activation needed.

## Troubleshooting

### `'git' is not recognised` or `'uv' is not recognised`

This is an install error, before any Tidal request is made. Install the missing tool using the links in [Install Git and uv](#install-git-and-uv), close and reopen PowerShell so it picks up the updated PATH, then run `git --version` and `uv --version` again.

### `CERTIFICATE_VERIFY_FAILED` during login

This is a login error: PowerShell reached Tidal, but Requests could not verify the TLS certificate chain. Reinstalling Git or uv will not fix it. Read [Requests' SSL certificate verification documentation](https://requests.readthedocs.io/en/latest/user/advanced/#ssl-cert-verification) for how Requests locates CA bundles.

If your organisation supplies a trusted CA bundle, point `REQUESTS_CA_BUNDLE` at that bundle file before logging in:

```powershell
$env:REQUESTS_CA_BUNDLE = "C:\path\to\org-ca-bundle.pem"
uv run tidal-sync login --profile default
```

Keep certificate verification enabled. Do not switch verification off or ignore TLS errors. Changing `certifi` or installing `pip-system-certs` has been suggested as a workaround, but it is unverified here and is not part of these instructions.

## Going further

For import, clear, profiles, and cloning between accounts, read [CLI Reference](cli-reference.md) and [Data Flow](data-flow.md). The log format is in [Telemetry](telemetry.md), and the module layout is in [Architecture](architecture.md).
