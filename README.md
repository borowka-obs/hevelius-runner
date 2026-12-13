# Hevelius-Runner

Hevelius-Runner is an automation tool designed to execute planned astronomical observations in an observatory environment. It integrates with NINA (Nighttime Imaging 'N' Astronomy) software to automate the execution of observation sequences.

It is expected to be used with hevelius-backend, a central server that stores the observation tasks and provides the API for the runner to retrieve them.

It is a very early work in progress.

## Features

- Fetches the night plan (tasks and projects) from the Hevelius backend
- Generates a NINA 3.2 Advanced Sequencer file from it, using a per-site skeleton sequence
- Starts NINA unattended on it and reports each target's frames to the backend as it finishes
- Runs the night unattended: waits for the plan's sunset, starts NINA once, and records
  how the night ended (including NINA quitting early)
- Runs optional scripts before and after the NINA sequence
- Scans image volumes (FITS and XISF) and reconciles tasks and project subframe counts
- Configurable for different observatories

## Requirements

- Python 3.7+
- NINA (Nighttime Imaging 'N' Astronomy) software
- Windows operating system

## Documentation

For Installation, see [doc/install.md](doc/install.md).

For Usage, see [doc/usage.md](doc/usage.md).

For how an observing night runs, unattended or step by step, see
[doc/night-operation.md](doc/night-operation.md).

For trouble shooting, see [doc/troubleshooting.md](doc/troubleshooting.md).

For development details, see [doc/devel.md](doc/devel.md).



## The skeleton sequence

Each site keeps one NINA sequence as a skeleton: its Start and End areas are used as they
are, and its first target is copied once per plan item. See
[doc/nina-integration.md](doc/nina-integration.md#deployment-checklist) for how to make one;
`templates/nina-hevelius/hakos-skeleton.json` is an example.

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

## Acknowledgments

- NINA (Nighttime Imaging 'N' Astronomy) software
