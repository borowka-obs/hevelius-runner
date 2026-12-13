# A night with hevelius-runner

How one observing night runs on the observatory PC, either unattended (`run`) or one step at a
time. Both use the same steps and the same configuration; `run` only adds the waiting for sunset
and the decision of what to do when something goes wrong.

Before the first night, set up NINA and the skeleton sequence as in the
[deployment checklist](nina-integration.md#deployment-checklist), and check it with `doctor`.

## What happens in a night

1. **Night plan.** The runner asks the backend for tonight's plan for `api.scope_id`
   (`GET /api/night-plan`). The backend decides what is observable (altitude, Sun, Moon, mount
   limits) and in which order, and gives the night's sunset and sunrise for the telescope's
   site. The plan is cached in `paths.night_plan_cache_dir`, so a network problem at dusk
   doesn't stop the night.
2. **Sequence.** The plan becomes a NINA 3.2 Advanced Sequencer file, built from the site's
   skeleton sequence (`nina.skeleton_sequence`): its Start and End areas as they are, and one
   copy of its template target per plan item (`M31 HEV-T512`, `omega centauri HEV-P2`). It is
   written to `paths.output_dir`, e.g. `output\nina-2026-12-12-scope3.json`.
3. **`before_sequence` hook** (optional script, e.g. power on the gear). If it fails, NINA is not
   started.
4. **NINA** is started with `-p <nina.profile_id> -s <sequence> -r -x`: it loads the profile,
   runs the sequence and quits at the end. The runner follows NINA's log.
   The Start area connects the gear and **waits for darkness** (*Wait if Sun Altitude*), then
   NINA works through the targets; each target is skipped or stopped by its own conditions
   (altitude, Sun, safety monitor). The End area parks and closes.
5. **Reporting**, as each target finishes: a task gets its image name and state DONE, a project
   subframe its count raised by the frames taken tonight.
6. **`after_sequence` hook** (optional), after NINA has exited. It gets
   `HEVELIUS_NIGHT_OUTCOME` (see below), `HEVELIUS_NINA_LOG` and `HEVELIUS_NINA_FINISHED`.
7. **Night record.** What happened is added to `paths.output_dir\night-<date>-scope<id>.json`.

Nights are labelled by NINA's "local time − 12 h" rule: 01:30 on the 13th belongs to the night
of the 12th, and the label changes at noon.

## Automatic: `run`

```powershell
python src\hevelius-runner.py run
```

runs night after night until stopped (Ctrl+C). For each night it:

- fetches the plan in the afternoon to learn sunset and sunrise, and logs when NINA will start;
- waits until **sunset + `run.start_after_sunset`** minutes (default 0: at sunset, so the Start
  area has time to connect and cool the camera before its wait for darkness ends);
- fetches the plan again (tasks added during the afternoon get in; the earlier copy is used if
  the backend can't be reached), and does steps 2 to 7 above.

```powershell
python src\hevelius-runner.py run --once
```

does the same for one night, then exits with that night's result: 0 finished or nothing to
observe, 2 NINA quit early, 1 NINA could not be started. If tonight is already over (started
after sunrise, before noon), it waits for the next night. This is the form to start from
Windows Task Scheduler every day, after noon:

```powershell
$dir = "C:\devel\hevelius-runner"
$action = New-ScheduledTaskAction -Execute "$dir\venv\Scripts\python.exe" -Argument "src\hevelius-runner.py run --once" -WorkingDirectory $dir
Register-ScheduledTask -TaskName "Hevelius night" -Action $action -Trigger (New-ScheduledTaskTrigger -Daily -At 13:00)
```

The working directory matters: relative paths in `config.yaml` (cache, output, skeleton) and
the default `config\config.yaml` are relative to it. Keep the task running as the logged-on
user (the default here): NINA is a desktop application and needs the user's session.

### When something goes wrong

| Situation | What `run` does | Recorded as |
|---|---|---|
| Plan has nothing observable, or no item fits the NINA profile's filters | NINA is not started | `nothing_to_observe` |
| Backend unreachable or login fails at start | retries login on each plan fetch (every 5 min with no cache); uses the cached plan when one exists | — |
| Sunrise while NINA still hasn't started (retries in progress) | gives up for the night; `run --once` exits 1 | `not_started` |
| NINA won't start (already open, wrong profile, sequence not started within `nina.start_timeout`), `before_sequence` fails, or the sequence can't be written | tries again `run.retry_minutes` later, at most `run.start_attempts` times, then gives up for the night | `not_started` |
| NINA quits before the end of the sequence (crash, hardware fault, killed) | reports the frames taken, runs `after_sequence`, and **does not start NINA again that night** (no crash loop); warns how long before sunrise it happened | `ended_early` |
| NINA ran the whole sequence | | `finished` |
| The runner wasn't running before sunrise | nothing | `missed` |
| Ctrl+C | stops NINA, reports, runs `after_sequence`, exits | `interrupted` |
| The runner is restarted after NINA already ran tonight | NINA is not started again (it reads the night record) | — |

Weather is NINA's job: a safety monitor or weather device in the profile, with the
*Loop while safe* condition on the template target, skips and interrupts targets while unsafe.

### Settings

```yaml
run:
  start_after_sunset: 0   # minutes after the plan's sunset to start NINA (negative: before)
  start_attempts: 3       # tries to get NINA to start the sequence, per night
  retry_minutes: 5        # between those tries
```

`night-plan` prints when `run` would start NINA for that night.

## Step by step

Every step of the night is a command of its own, so a night can be run, or repeated, by hand.
Only the first is needed every time; the others are for checking, re-running and recovery.

1. Look at the plan (optional; `nina` fetches it itself):

   ```powershell
   python src\hevelius-runner.py night-plan
   ```

   `--explain` lists what was left out and why; `--offline` shows the cached plan.

2. Write the sequence without starting NINA (optional), to check the targets or open the file in
   NINA:

   ```powershell
   python src\hevelius-runner.py nina sequence
   ```

3. Run the night now: steps 2 to 7 above, without waiting for sunset (the skeleton's wait for
   darkness still applies):

   ```powershell
   python src\hevelius-runner.py nina run
   ```

   or run the file from step 2 (also after editing it in NINA) instead of a fresh one:

   ```powershell
   python src\hevelius-runner.py nina run --sequence output\nina-2026-12-12-scope3.json
   ```

   `--dry-run` runs NINA but only prints what would be reported (and its record doesn't count
   as tonight's run for `run`); `--keep-open` leaves NINA open at the end; `--offline` uses the
   cached plan.

4. If the runner stopped while NINA kept going, report the frames from NINA's log afterwards:

   ```powershell
   python src\hevelius-runner.py nina report 20261212-201502-3.2.0.9001.1234-202612.log
   ```

5. To recount everything on disk (after a failed report, or for older frames):

   ```powershell
   python src\hevelius-runner.py volumes -a --tasks --projects
   ```

   It recognises the `HEV-T…` / `HEV-P…` target names, and sets each project subframe count to
   the number of frames found, so running it again does no harm.

A `nina run` started by hand is recorded in the night record like one started by `run`, so if
it ran the sequence, a `run` loop started later that night won't start NINA again.

## The night record

`output\night-2026-12-12-scope3.json` holds one entry per attempt:

```json
{
  "night_date": "2026-12-12",
  "scope_id": 3,
  "runs": [
    {
      "outcome": "ended_early",
      "sequence": "C:\\hevelius-runner\\output\\nina-2026-12-12-scope3.json",
      "sunset": "2026-12-12T14:31:00+00:00",
      "sunrise": "2026-12-13T06:41:00+00:00",
      "started_at": "2026-12-12T14:31:05+00:00",
      "ended_at": "2026-12-12T22:10:40+00:00",
      "nina_log": "C:\\Users\\obs\\AppData\\Local\\NINA\\Logs\\20261212-153105-3.2.0.9001.1234-202612.log",
      "targets": [
        {"target": "HEV-P2", "status": "finished", "frames": 24},
        {"target": "HEV-T512", "status": "unfinished", "frames": 3}
      ],
      "report_failures": 0,
      "exit_code": 2,
      "dry_run": false
    }
  ]
}
```

It stays on the observatory PC; nothing is sent to the backend beyond the frame reports.
