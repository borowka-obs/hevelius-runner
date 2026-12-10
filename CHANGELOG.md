# Hevelius Runner Changelog

0.3.0 (unreleased)

- New `volumes process` command (first step of the asteroid search pipeline): applies
  matching master bias/dark/flat from `processing.calibration.masters_dir`, plate solves
  (WCS already in the header, ASTAP, or astrometry.net `solve-field`), extracts sources
  with SEP and writes the full source list with the WCS to `<frame>.cat.fits` next to the
  image (or under `processing.catalog_dir`). Only the frame summary goes to
  `POST /api/tasks/{task_id}/analysis` (backend schema v28); `--catalog-upload` also sends
  the gzipped catalogue. `--no-upload` runs it offline. Siril/PixInsight float masters
  normalized to [0, 1] are rescaled to 16-bit ADU. New `processing:` config section; new dependencies `numpy`, `sep`.
- `projects` command renamed to `project`; `project list` and `project view` now render
  compact, table-based, color-aware output with RA/Dec in sexagesimal notation and
  expanded scope name/ID for `project view`
- Volumes and file monitor support PixInsight/NINA XISF (``.xisf``) in addition to FITS
- Image discovery/header reading centralized in ``image_formats`` (extensible for future types)
- Exclude patterns - specified files or directories can be excluded from the volumes handling.
- Mass rename implemented (`hevelius-runner volumes rename "SUBSTRING1" "SUBSTRING2"`)
- Fixed `FileNotFoundError` in `volumes --sanity-files` / `-d` / `-l` on case-sensitive
  filesystems (e.g. some network/NAS mounts): file paths used for FITS/XISF header
  reads are no longer lowercased via `normcase` before opening the file
- `volumes` file scanning (`-d`, `-l`, `--sanity-files`) no longer aborts the whole run
  if a single file fails to process (e.g. unreadable/corrupt FITS/XISF file): the file
  is now marked `[failed]` and processing continues with the remaining files, with a
  summary warning printed once the batch is done

0.2.0 (2026-04-28)

- YAML configuration with `run`, `config`, and `doctor` subcommands; redacted `config` output
- Added `version` command; optional `--backend` queries the Hevelius API `/version` endpoint
- Login uses plaintext password over HTTPS and JWT; `LoginResponse` accepts partial JSON from the server
- Added `telescope list` (`GET /api/scopes`) and `telescope set <id_or_name>` to write `api.scope_id`
- `run` requires `scope_id`; `check` validates JWT login and telescope list (and configured `scope_id` when set)
- Fixed API URL joining for `task-update` and `task-get`
- OpenAPI: documented plaintext password for `/api/login`
- Unit tests for config, CLI, login parsing, scope resolution, and URL helpers
- `check` command renamed to `doctor`
- `repo` command renamed to `volumes`
- the `volumes` command can now scan files in multiple modes: file (-f, or --file), file-list (-l, or --list),
  directory (-d, or --dir) or all volumes (--sanity-files)
- the `volumes` command now take optional `--tasks` argument. If specified, it will insert or update tasks
  for each found file.
- the `volumes` command now take optional `--projects` argument. If specified, it will try to match files
  to projects, and then update the projects statistics.
- the `volumes` command now have optional `--orphans` argument. If specified, it will list all files
  there it was unable to match to any project.

0.0.1 (never released)

- Initial automation prototype (INI config, NINA integration, API client)
