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

## Processing frames (calibrate, plate solve, extract sources)

`volumes process` turns light frames into source catalogues. It is the first step of
the asteroid search pipeline.

```
hevelius-runner volumes process -d y:\astro\2026-06-12       # one night
hevelius-runner volumes process -f y:\astro\M31_L_0001.fits  # one frame
hevelius-runner volumes process -a                            # all configured volumes
hevelius-runner volumes process -d y:\astro\x --no-upload    # offline, catalogues only
```

For each frame it:

1. skips the frame if its catalogue already exists (`--force` re-processes it) or, when
   uploading, if the backend has no task for it (run `volumes -a --tasks` first);
2. subtracts the matching master dark (or bias + scaled dark) and divides by the matching
   master flat from `processing.calibration.masters_dir`. Masters are matched by size,
   binning, gain, offset, temperature, exposure (darks) and filter (flats). Frame types come
   from `IMAGETYP` (NINA, PixInsight WBPP) or `bias`/`dark`/`flat` in the file name;
3. plate solves: a WCS already in the header is used as is; otherwise ASTAP (default) or
   astrometry.net `solve-field` is run with the header RA/DEC and pixel scale as hints
   (`--solver` overrides the engine; `--allow-unsolved` keeps going without RA/Dec);
4. extracts sources with SEP: position, RA/Dec with centroid errors (arcsec), aperture flux
   and instrumental magnitude, FWHM, elongation, shape, peak, SNR and flags (`0x1000` marks
   saturated sources);
5. writes `<frame>.cat.fits` next to the image (or under `processing.catalog_dir`): the WCS
   and frame summary in the primary header, one table row per source in the `SOURCES`
   extension;
6. uploads the frame summary (mid-exposure time from `DATE-AVG`, or `DATE-OBS` +
   exposure/2; solution; FWHM; source count) to the backend. The catalogue itself stays
   on the observatory PC, where the moving-object linker reads it; `--catalog-upload`
   (or `processing.upload_catalog: true`) also sends a gzipped copy.

Master frames from Siril or PixInsight saved as 32-bit float in the [0, 1] range are
rescaled to 16-bit ADU automatically, so they match NINA's lights.

See the `processing:` section of `config/config.yaml.example` for all settings.

## Run

**WARNING**: This command is outdated and likely no longer works.


Run the automation loop:

```bash
python src/hevelius-runner.py run
```

The `run` command will:
1. Load configuration
2. Execute startup scripts
3. Monitor for nighttime
4. Retrieve and execute observation tasks
5. Update task status upon completion
