# Hevelius Runner Changelog

0.4.0 (unreleased)

- `run` (OS-15) waits for the night plan's sunset (`run.start_after_sunset` minutes after it)
  instead of a fixed 18:00-06:00 window, fetches the plan again at start time, and runs the
  night as `nina run` does. NINA that doesn't start the sequence is retried
  `run.start_attempts` times, `run.retry_minutes` apart; NINA that quits early is not
  restarted that night. `run --once` handles one night and exits with its result (for Task
  Scheduler). Login is retried on each night-plan fetch (a failed start-up `connect` no
  longer leaves every later `GET /night-plan` unauthenticated). If sunrise arrives while
  `--once` is still retrying a NINA start, the process exits 1 instead of idling until the
  next night.
- Night record `paths.output_dir/night-<date>-scope<id>.json`: every `nina run` / `run` attempt
  with its outcome (`finished`, `ended_early`, `not_started`, `nothing_to_observe`, `missed`,
  `interrupted`), times, NINA log and frames per target; `after_sequence` gets
  `HEVELIUS_NIGHT_OUTCOME`; a restarted `run` doesn't start NINA again on a night it already ran
- `night-plan` shows when `run` would start NINA
- `hakos-skeleton.json`: the Start area waits for darkness (*Wait if Sun Altitude* -18°);
  `doctor` and `nina sequence` warn when a skeleton's targets have a Sun altitude condition
  but its Start area doesn't wait for darkness
- New doc `doc/night-operation.md`: the whole night, unattended and step by step
- `nina run`: Ctrl+C stops NINA and exits the `run` loop instead of treating the interrupt
  as a failed start and relaunching ~60s later; `nina run --sequence` without `--date`
  uses the NINA "local time - 12h" night date; `parse_target_name` takes the last
  `HEV-…` token so object names that already contain an id still match the appended one
- New `nina` command (OS-13): `nina sequence` writes a NINA 3.2 Advanced Sequencer file for
  the night plan from the site's skeleton sequence (`nina.skeleton_sequence`: Start/End kept,
  first target cloned per plan item as `<object> HEV-T<task>` / `<project name> HEV-P<project>`, one exposure block per
  filter, counters reset); `nina run` also starts NINA with `-p <nina.profile_id> -s -r -x`
  (refusing when NINA is already open, killing it if the sequence doesn't start), follows
  NINA's log and reports frames to the backend as each target finishes; `nina report LOG`
  does the reporting from a finished NINA log; `nina profiles` lists NINA profiles;
  `nina run --keep-open` leaves NINA open after the sequence for inspection
- `run` uses the new generator and launcher instead of `TaskManager.prepare_sequence_file`
  and the `-s`-only NINA start, which never ran the sequence
- Runner script hooks are now `scripts.before_sequence` and `scripts.after_sequence`
  (synchronous, info in `HEVELIUS_*` environment variables); `startup_script`,
  `night_start_script`, `night_end_script` and `post_task_script` are gone
- `volumes`: frames named `HEV-P<id>` / `HEV-T<id>` (OBJECT or file name) match that project
  or task directly (OS-14), and `--tasks` no longer overwrites a task's object with the id
- `doctor` checks the NINA profile, its file pattern and the skeleton sequence, and warns
  when NINA is already running
- `templates/nina-hevelius/hakos-skeleton.json`: the Start area now connects all equipment
- NINA 3.2 integration findings (OS-11 spike) in `doc/nina-integration.md`: how to start a
  sequence unattended (`-p <profile> -s <file> -r -x`; `-s` alone only loads it), the target
  name to `OBJECT` header path, condition semantics, and a NINA-written reference sequence in
  `templates/nina-hevelius/` plus the spike helper `tools/nina_os11_spike.py`
- New `night-plan` command (OS-12): fetches the plan for `api.scope_id` from
  `GET /api/night-plan`, caches it under `paths.night_plan_cache_dir` (default
  `cache/night-plan`, 14 days kept) and prints it; `--date`, `--strategy`, `--explain`,
  and `--offline` (print the cached plan without contacting the backend). If the backend
  can't be reached, the cached plan for that night is used instead
- Fixed `get_night_plan` for the current backend API: it read the `tasks` key, which the
  night plan API rewrite (backend OS-4) replaced with `items`; it now also sends the night
  `date`, which it previously ignored
- `run` fetches the night plan once per night (with the same cache fallback) instead of
  every minute, and labels nights by the NINA "local time - 12h" rule; a night is only
  marked done after an empty plan or a successful NINA start (failed prep/start retries)
- Night-plan cache also stores an alias under the local lookup date when the backend
  `night_date` differs, so dusk fallback still finds the plan
- `projects` command renamed to `project`; `project list` and `project view` now render
  compact, table-based, color-aware output with RA/Dec in sexagesimal notation and

0.3.0 (2026-07-29)

- Basic installation script that makes it easier to use
- Mass rename implemented (`hevelius-runner volumes rename "SUBSTRING1" "SUBSTRING2"`)
- Exclude patterns - specified files or directories can be excluded from the volumes handling.
- `projects` command renamed to `project`
- `project list` and `project view` now render compact, table-based, color-aware output
  with RA/Dec in sexagesimal notation and
  expanded scope name/ID for `project view`
- Volumes and file monitor support PixInsight/NINA XISF (``.xisf``) in addition to FITS
- Image discovery/header reading centralized in ``image_formats`` (extensible for future types)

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
