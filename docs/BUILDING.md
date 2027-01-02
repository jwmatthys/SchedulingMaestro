# Building

**AI assistant workflow:** The maintainer handles desktop application builds and
bundling personally. Do not build the desktop application or run bundling
commands; use targeted tests and checks instead.

## Prerequisites

- Node.js and npm.
- Python matching the backend requirements. The build scripts use `webapp/backend/.venv` when present; set `PYTHON` to override the interpreter.
- Rust stable with Cargo for Tauri development and builds.
- On Linux, the Tauri system dependencies for the distribution in use, including a C toolchain, `pkg-config`, GTK3, WebKit2GTK 4.1, librsvg, and appindicator development packages. Consult the current Tauri 2 Linux prerequisites for the specific distribution.
- Development builds do not require signing credentials. Build macOS and Windows installers on their native platform for release validation.

Install frontend dependencies and prepare the Python environment from the repository root:

```sh
cd webapp/backend
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cd ../frontend
npm install
```

On Windows, activate the backend environment with `.venv\\Scripts\\activate` and use `python` where the examples use `python3`.

## Development Commands

From `webapp/frontend`:

- `npm run dev` runs the browser/Vite frontend at `http://127.0.0.1:5173`. For backend functionality, separately run `uvicorn app.main:app --host 127.0.0.1 --port 8123` from `webapp/backend` with its virtual environment active. Override the API URL with `VITE_API_BASE` if needed.
- `npm run electron:dev` builds the packaged Python API executable and starts the retained Electron shell.
- `npm run tauri:dev` starts the Tauri shell plus Vite development server; Rust launches `backend/.venv`'s `desktop_server.py` directly (or the configured Python interpreter if the virtualenv is absent).
- `npm run build` typechecks and builds the React frontend.
- `npm test` runs the Python `unittest` suites, including schema migrations, Accompanist behavior/revision paths, Jury identities/results/input/readiness/generation/API/staleness, and `.mpsession` round trips. The script selects `webapp/backend/.venv` when available or uses `PYTHON`/the platform's Python command.

Tauri starts its development or packaged API process itself on an ephemeral loopback port; do not start Uvicorn separately for `npm run tauri:dev`.

The license generation and inspection tools are developer-only and are not
shipped in application builds. Private signing keys must never be shipped;
the application embeds only trusted public keys for verification.

`npm run tauri:dev` also prints `[STARTUP]` timing lines (Rust, backend, and frontend phases plus a `Total startup time` summary) to the terminal. To profile any other build, set `SCHEDULING_MAESTRO_STARTUP_PROFILE=1` and run it from a terminal; `=0` disables it. See "Startup Profiling" in [ARCHITECTURE.md](ARCHITECTURE.md).

## License Issuance Workflow

From the repository root, using the backend Python environment:

```sh
python tools/generate_license.py \
  --private-key ~/SchedulingMaestroKeys/scheduling-maestro-ed25519-private.pem \
  --licensed-to "University of Wisconsin-Whitewater"

python tools/inspect_license.py --file scheduling-maestro.license
```

The explicit private-key path is required and should be outside the repository.
Use `--key-id` to select a trusted key other than the default `v1`. See
[Generating Licenses](LICENSE-SPEC.md#generating-licenses) for output,
inspection, rotation, and key-backup guidance.

## Tauri Production Build

From `webapp/frontend`:

```sh
npm run tauri:build
```

The Tauri `beforeBuildCommand` builds the frontend and PyInstaller executable, then Tauri bundles both. The build hook produces `pianist-scheduling-api-<Rust-target-triple>` (`.exe` is added on Windows) under `webapp/backend/dist`, matching the `externalBin` source path in `src-tauri/tauri.conf.json`. Tauri strips the target suffix when staging the executable beside the app binary. The build hook reads `TAURI_ENV_TARGET_TRIPLE` when Tauri supplies it, verifies it matches the local Rust host triple, and rejects cross-target PyInstaller builds. Build natively for each target: Windows x86_64 (`x86_64-pc-windows-msvc`), macOS Apple Silicon (`aarch64-apple-darwin`), macOS Intel (`x86_64-apple-darwin`), and Linux (for this host, `x86_64-unknown-linux-gnu`). End users do not need Python, Node, Rust, or a separately installed server. Native targets currently include Linux `.deb`/AppImage, macOS `.dmg`, and Windows NSIS. No signing or notarization is configured.

The Tauri bundle identifier is `com.matthysmusic.schedulingmaestro`. It is permanent: it keys the app's data directory, OS signing/notarization, and Microsoft Store/macOS registrations, so do not change it after release. A provisional Scheduling Maestro icon is generated from `src-tauri/icons/source.svg`; it is separate from the Vite favicon and should receive product-design review before public beta.

## GitHub Actions Desktop Builds

The `Build desktop apps` workflow builds the application natively on Linux,
macOS, and Windows for pull requests and pushes to `main`, version tags, and
manual runs. Each run uploads a Linux artifact containing the AppImage and
`.deb`, a macOS `.dmg`, and a Windows NSIS executable. When the workflow is
triggered by a pushed version tag, it also creates a GitHub Release named for
the tag and attaches all platform installers. Rerunning a tagged workflow
replaces assets with matching filenames but does not remove differently named
assets. The workflow builds unsigned development artifacts; release signing
and notarization must be added separately before commercial distribution.

### Release versions

Before creating and pushing a release tag, set the same version in
`webapp/frontend/src-tauri/tauri.conf.json` and
`webapp/frontend/package.json`, update `webapp/frontend/package-lock.json`,
and commit those changes. For example, version `0.3.1` corresponds to tag
`v0.3.1`. Verify the tag points to the commit containing those versions.

Tauri uses the version in `tauri.conf.json` for its installer filenames and
application bundle; the workflow uses the tag for the GitHub Release name and
uploads the generated files without renaming them. Changing only `package.json`
or the tag therefore does not change the Tauri installer version. The workflow
does not currently check that these versions match.

If a tag already produced installers with the wrong version, the safest
correction is to commit the version fix and create a new release with a new
tag. Rerunning the original workflow builds the original tagged commit and
will not pick up a later fix. Replacing an existing tag instead requires
moving it to the corrected commit and running a new build from that commit;
coordinate this carefully because others may already have fetched the old tag.
Remove incorrectly named assets from the release after uploading replacements.

### Updating the Tauri app icon

Edit `src-tauri/icons/source.svg` for the app icon artwork. Keep the source square and at least 512 × 512 pixels. From `webapp/frontend`, regenerate the platform icon files with the Tauri CLI:

```sh
npx tauri icon src-tauri/icons/source.svg --output src-tauri/icons
```

This generates the PNG, ICNS, and ICO assets in `src-tauri/icons`. The Tauri bundle currently uses `32x32.png`, `128x128.png`, `128x128@2x.png`, `icon.png`, `icon.icns`, and `icon.ico`, as listed in `src-tauri/tauri.conf.json`; keep those filenames unless updating the bundle configuration as well. The browser/Vite favicon is independent: update `public/favicon.svg` separately if it should match the new app icon.

## Local Data and Network

Tauri stores `pianist_scheduling.db` and the separate `scheduling_maestro_license.sqlite3` under its per-user application-data directory. License activation is independent of the active session database and is not included in session archives. Electron continues to use Electron's `userData` directory, so test data and database changes are not shared between the two shells. Recovery archives live in the session database directory's `recovery/` subdirectory; only the latest three are retained. The temporary backend binds only to `127.0.0.1`; its selected endpoint is passed to React through a Rust command. Tauri's official dialog and filesystem plugins are limited to open/save dialogs and file operations on dialog-selected paths. No external services are configured.

`.mpsession` archives are unencrypted and can include student educational information. Exported archives should be stored and transferred according to institutional policy. Export creates a portable copy; normal application edits are persisted automatically to the active local SQLite database.

Every spreadsheet import dialog (Accompanist lessons, Pianist Availability, Jury Panels, Clinical Sites, Clinical Student Roster, and the Lesson and Tutor student and instructor/tutor rosters) offers Download CSV template and Download XLSX template. Templates list every importable field (including a single semicolon-separated Tags column for the Lesson instructor, Tutor, and Clinical Sites imports) as a column header plus one synthetic sample row, are defined in `webapp/frontend/src/lib/importTemplates.ts`, and are generated locally from synthetic examples. Tauri opens a native Save dialog and writes only to the chosen destination; canceling does not save elsewhere. Browser mode uses a local save picker when available and otherwise a conventional download.

## Schema Migration Tests

Run `npm test` before and after persistence/schema changes. The suite includes synthetic fixtures for the unversioned Accompanist schema, fresh/current database initialization, session metadata migration, `.mpsession` round trips, WAL snapshots, staged migrations, recovery behavior, and hostile/invalid archives. Do not use local production databases as test fixtures. The schema version and procedure for registering the next migration are documented in [ARCHITECTURE.md](ARCHITECTURE.md#sqlite-schema-migrations).
