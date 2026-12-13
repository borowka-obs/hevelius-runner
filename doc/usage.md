# Hevelius-runner usage

Global options (such as `-c` / `--config`) must come **before** the subcommand.

If you run the program with **no subcommand**, usage and the list of commands are printed.

## Config

Print effective configuration (password redacted):

```bash
python src/hevelius-runner.py config
```

## Doctor

```bash
python src/hevelius-runner.py doctor
```

This will verify the configuration, API reachability, login, and NINA executable path.
It will attempt to ping the server and retrieve its version
to make sure the API is reachable.

## Telescopes

List of available telescopes can be listed with

```bash
python src/hevelius-runner.py telescope list
```

This will get you a list of scopes, including thier IDs. You can set the scope available locally:

```bash
python src/hevelius-runner.py telescope set 4
```

## Projects

The list of available projects can be listed with:

```bash
python src/hevelius-runner.py project list
```

Details of a specific project can be viewed with:

```bash
python src/hevelius-runner.py project view --name tarantula
```

or

```bash
python src/hevelius-runner.py project view --project-id 2
```

## Night plan

Fetch tonight's observing plan for the configured telescope (`api.scope_id`) and print it:

```bash
python src/hevelius-runner.py night-plan
```

The backend decides what is observable (altitude, sun, moon, mount limits) and in which
order; the runner only fetches and shows it. Options:

- `--date 2026-12-12` - a specific night, labelled by the NINA "local time - 12h" rule
  (so 01:30 on the 13th belongs to the night of the 12th). Default: tonight.
- `--strategy priority|setting_first` - order by priority (default) or west to east.
- `--explain` - also list what was left out and why (e.g. `moon_too_close`).
- `--offline` - don't contact the backend; print the cached plan for that night.

The last line says when `run` would start NINA that night (sunset + `run.start_after_sunset`).

Every successful fetch is saved to `paths.night_plan_cache_dir` (default `cache/night-plan`),
keyed by the backend `night_date`, e.g. `cache\night-plan\scope-3\2026-12-12.json`; files
older than 14 days are removed. If that date differs from the local "tonight" label (PC vs
telescope time zone), a second alias file is written under the local lookup date so offline
fallback still finds it. If the backend is unreachable, the cached plan for that night is
used and the output says so. To have the plan ready before dusk even if the network drops
later, schedule `night-plan` in Windows Task Scheduler for the afternoon.

## NINA: tonight's sequence

`nina` turns the night plan into a NINA 3.2 Advanced Sequencer file and runs NINA on it.
Setup (once per observatory) is in [NINA setup](nina-integration.md#deployment-checklist);
`doctor` checks it.

```powershell
python src\hevelius-runner.py nina sequence
```

writes the sequence for tonight's plan to `paths.output_dir` (e.g.
`output\nina-2026-12-12-scope3.json`) and lists the targets, without starting NINA. Each
plan item becomes one NINA target, a copy of the first target in the site's skeleton
sequence (`nina.skeleton_sequence`):

- a task becomes target `<object> HEV-T<task_id>` (e.g. `M31 HEV-T512`) with one frame in
  its filter, exposure and binning;
- a project becomes target `<project name> HEV-P<project_id>` (e.g. `omega centauri HEV-P2`)
  with one exposure block per pending subframe (`goal_count - count` frames, or
  `nina.open_ended_frames` without a goal).

The target name is what NINA writes into the FITS `OBJECT` header and, through
`$$TARGETNAME$$` in the file pattern, into the folder and file names. So a project keeps one
readable folder for all its nights, and the `HEV-…` id in it lets the runner and `volumes`
match frames back without guessing. The name is cut to 48 characters and folded to ASCII,
with characters such as `\ / : * ?` replaced by `-`. In NINA's sequencer the container is
labelled `omega centauri (project 2)`. Plan items in filters the NINA
profile's filter wheel doesn't have are left out (and listed). Options: `--date`,
`--offline` (use the cached plan), `-o FILE`.

```powershell
python src\hevelius-runner.py nina run
```

does the same and then runs the night:

1. refuses to start if any NINA is already running (close it first: a second NINA can't
   use the same profile and would drop the sequence);
2. runs the `scripts.before_sequence` hook, if configured; if it fails, NINA is not started;
3. starts `NINA.exe -p <nina.profile_id> -s <sequence> -r -x` and follows NINA's log; if
   the sequence hasn't started within `nina.start_timeout` seconds, NINA is killed;
4. prints each target as it starts and finishes, and each frame saved, and reports to the
   backend as targets finish: a task gets its image name and state DONE, a project
   subframe its count raised by the frames taken;
5. after NINA exits, runs the `scripts.after_sequence` hook.

Exit code 0 when the sequence finished, 2 when NINA quit before the end, 1 on errors. Each run
is added to the night record `paths.output_dir\night-<date>-scope<id>.json` (outcome, times,
frames per target; see [the night record](night-operation.md#the-night-record)), and the
`after_sequence` hook gets the outcome in `HEVELIUS_NIGHT_OUTCOME`.
`--dry-run` runs NINA but only prints what would be reported; `--sequence FILE` runs an
existing file instead of generating one; `--always` starts NINA even with nothing to
observe (Start and End areas only); `--keep-open` starts NINA without `-x`, so it stays
open when the sequence ends and you can look at the sequence, images and logs: the runner
waits 15 s for the last images, reports, runs `after_sequence` and exits, leaving NINA
running (close it before the next run, or `nina run` refuses to start).

If the runner stopped during the night, report the frames from NINA's log afterwards:

```powershell
python src\hevelius-runner.py nina report 20261212-201502-3.2.0.9001.1234-202612.log
```

(a path, or a file name in `%LOCALAPPDATA%\NINA\Logs`; `--dry-run` to only list).
`volumes --tasks --projects` also recognises the `HEV-T…` / `HEV-P…` names, so a later
rescan counts these frames for the right task and project.

`nina profiles` lists the NINA profiles with their id, filters and file pattern.

`min_interval` on tasks and projects is not enforced: the backend doesn't use it when
planning, and nothing records when a target was last shot precisely enough to.

## Volumes

Currently, the most useful command is volumes. It scan selected files and attempts to do
certain things with them, should as assign them to projects or register them as tasks.
The easiest way is to configure specified volume or volumes. A volume is simply a directory
where subframes are or will be stored. Assuming volume is configured to y:\astro, you can run

```bash
python src/hevelius-runner.py volumes -a
```

to scan all supported image files (FITS: ``*.fit`` / ``*.fits`` / ``*.fts``, and
PixInsight/NINA XISF: ``*.xisf``) in the y:\astro directory. You can use
`-f filename` to scan for a single file, `-d dirname` to scan all files in a
specific directory, `-l list` to scan all files listed in a file, or `-a` to
scan all files in all volumes configured.

Optionally, you can add `--tasks` to attempt to find tasks for each found file. If missing, a
task will be created. Files can be assigned to one of known projects and then the
project's statistics will be updated, if `--projects` option is specified. Finally,
there's `--orphans` option to list all files that were not able to assign to any project.

## Excluding files from volumes scan

`hevelius-runner volumes` can skip files based on full-path patterns from
`config/config.yaml`:

```yaml
paths:
  exclude_patterns:
    - '*FLAT*'
    - '*shit*'
```

If a discovered file path matches any pattern, that file is ignored completely
and is not processed (no header read, no task/project updates).

## Run

Run the nights unattended:

```powershell
python src\hevelius-runner.py run
```

For each night it fetches the plan, waits until the plan's sunset (plus
`run.start_after_sunset` minutes), and then does what `nina run` does. If NINA can't be
started it tries again `run.retry_minutes` later, at most `run.start_attempts` times; once
NINA has started the sequence it is not started again that night, even if it quit early.
`run --once` handles one night and exits with its result, for Windows Task Scheduler.
Login is retried when fetching the night plan; if sunrise arrives while NINA still
hasn't started, `--once` exits 1 rather than waiting for the next night.

The whole night, automatic and step by step, with what happens when something goes wrong:
[A night with hevelius-runner](night-operation.md).
