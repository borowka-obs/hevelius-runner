
# This is the entry point for the hevelius-runner code: the CLI (argparse
# subcommands) and the `run` automation loop.
#
# Once per night the loop fetches the night plan (OS-12), waits until the plan's
# sunset (+ run.start_after_sunset), writes the NINA sequence from the site
# skeleton and runs NINA on it with the before/after_sequence hooks, reporting
# frames per target as they come in (OS-13, see cmd_nina.py), and records the
# outcome, including a NINA that quit early (OS-15, see night_loop.py).

import argparse
import copy
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import List, Dict, Optional

import yaml

from console_color import init_windows_console, color_segment, RED, YELLOW
from config_manager import ConfigManager
from api_client import APIClient, resolve_scope_id_from_identifier
from version import get_version
from cmd_volumes import cmd_volumes
from cmd_telescope import cmd_telescope_list, cmd_telescope_set
from cmd_doctor import cmd_doctor
from cmd_projects import cmd_projects, _scope_id_from_config
from cmd_night_plan import add_night_plan_parser, cmd_night_plan, night_plan_cache_dir
from cmd_nina import NinaSettings, add_nina_parser, cmd_nina, generate, run_sequence
from night_loop import NightLoop
from night_schedule import RunSettings

_LEVEL_ABBREV = {
    "DEBUG":    "DEBG",
    "INFO":     "INFO",
    "WARNING":  "WARN",
    "ERROR":    "ERRO",
    "CRITICAL": "CRIT",
}

_LEVEL_COLOR = {
    "WARNING":  YELLOW,
    "ERROR":    RED,
    "CRITICAL": RED,
}


class _ShortLevelFormatter(logging.Formatter):
    """Formats the log level as a fixed 4-letter abbreviation."""

    def format(self, record: logging.LogRecord) -> str:
        record = copy.copy(record)
        record.levelname = _LEVEL_ABBREV.get(record.levelname, record.levelname[:4].upper())
        return super().format(record)


class _ColoredShortLevelFormatter(logging.Formatter):
    """Like _ShortLevelFormatter but colorizes WARN/ERRO/CRIT on color-capable streams."""

    def __init__(self, fmt: str, stream) -> None:
        super().__init__(fmt)
        self._stream = stream

    def format(self, record: logging.LogRecord) -> str:
        record = copy.copy(record)
        color = _LEVEL_COLOR.get(record.levelname)
        abbrev = _LEVEL_ABBREV.get(record.levelname, record.levelname[:4].upper())
        record.levelname = color_segment(color, abbrev, self._stream) if color else abbrev
        return super().format(record)


def setup_logging():
    """Configure logging for the application."""
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)

    fmt = "%(levelname)s %(message)s"
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(_ColoredShortLevelFormatter(fmt, sys.stdout))

    file_handler = RotatingFileHandler(
        log_dir / 'observatory.log',
        maxBytes=1024*1024,
        backupCount=5,
    )
    file_handler.setFormatter(_ShortLevelFormatter(fmt))

    logging.basicConfig(level=logging.INFO, handlers=[file_handler, stdout_handler])


class ObservatoryAutomation:
    def __init__(self, config: ConfigManager, once: bool = False):
        """The `run` command: the unattended night loop (see night_loop.py)."""
        setup_logging()
        self.logger = logging.getLogger(__name__)

        self.config = config
        self.api_client = APIClient(self.config.get_api_config())
        self.nina_settings = NinaSettings(self.config)

        scope_id = _scope_id_from_config(self.config)
        if scope_id is None:
            raise ValueError(
                "api.scope_id is not set. Run: hevelius-runner telescope list\n"
                "Then: hevelius-runner telescope set <id_or_name>"
            )
        self.scope_id = scope_id
        self.loop = NightLoop(
            client=self.api_client,
            scope_id=scope_id,
            cache_dir=night_plan_cache_dir(self.config),
            output_dir=self.nina_settings.output_dir,
            settings=RunSettings.from_config(self.config),
            generate=lambda plan: generate(self.nina_settings, plan),
            run_sequence=lambda path, night, window=None, attempt=None: run_sequence(
                self.config, self.nina_settings, path, night, client=self.api_client, window=window, attempt=attempt
            ),
            once=once,
        )

    def run(self) -> int:
        """Run nights until stopped (with once: until one night is handled). Returns an exit code."""
        try:
            self.logger.info(f"Starting hevelius-runner {get_version()}")
            try:
                self.api_client.connect()
            except Exception as e:
                # NightLoop._fetch retries login; a cached plan can still cover dusk.
                self.logger.error(f"Cannot log in to the backend: {e}")
            return self.loop.run()
        finally:
            self.logger.info("Shutdown complete")


def _require_loaded_config(cm: ConfigManager) -> int:
    if cm.loaded:
        return 0
    print("Cannot continue without a valid configuration file.", file=sys.stderr)
    return 1


def cmd_config(cm: ConfigManager) -> int:
    if not cm.loaded:
        return 1
    print(f"# hevelius-runner configuration file: {cm.config_path.resolve()}")
    redacted = cm.redacted_copy()
    print(yaml.dump(redacted, default_flow_style=False, sort_keys=False, allow_unicode=True).rstrip())
    return 0




def cmd_run(cm: ConfigManager, once: bool = False) -> int:
    code = _require_loaded_config(cm)
    if code != 0:
        return code
    if _scope_id_from_config(cm) is None:
        print(
            "api.scope_id is not set. Run: hevelius-runner telescope list\n"
            "Then: hevelius-runner telescope set <id_or_name>",
            file=sys.stderr,
        )
        return 1
    app = ObservatoryAutomation(cm, once=once)
    code = app.run()
    return code if isinstance(code, int) else 0


def cmd_version(args: argparse.Namespace, cm: ConfigManager) -> int:
    print(f"hevelius-runner {get_version()}")
    if not getattr(args, "backend", False):
        return 0
    if not cm.loaded:
        print(
            "Cannot query backend version: configuration file is missing or invalid.",
            file=sys.stderr,
        )
        return 1
    api = cm.get_api_config()
    if not str(api.get("base_url", "")).strip():
        print("api.base_url is missing; cannot query backend version.", file=sys.stderr)
        return 1
    merged = {
        **api,
        "username": api.get("username") or "_",
        "password": api.get("password") or "_",
        "timeout": int(api.get("timeout", 30)),
    }
    client = APIClient(merged)
    try:
        ver = client.get_version()
        print(f"Hevelius API version: {ver} ({api['base_url']})")
    except Exception as e:
        print(f"Could not reach API version endpoint: {e}", file=sys.stderr)
        return 1
    return 0


def _add_volumes_path_args(parser: argparse.ArgumentParser) -> None:
    """File-selection switches shared by ``volumes rename`` and sanity scan."""
    parser.add_argument(
        "-f",
        "--file",
        help="Rename one specific file (any extension).",
        type=str,
    )
    parser.add_argument(
        "-l",
        "--list",
        help="Rename files listed in a text file (one path per line).",
        type=str,
    )
    parser.add_argument(
        "-d",
        "--dir",
        help="Rename all supported image files (FITS/XISF) recursively under this directory.",
        type=str,
    )
    parser.add_argument(
        "-a",
        "--all-files",
        help="Rename supported image files in all configured paths.volumes (default when no -f/-l/-d).",
        action="store_true",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Hevelius observatory runner - NINA integration and API client.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config/config.yaml",
        help="Path to YAML configuration; place this option before COMMAND (default: config/config.yaml)",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    run_parser = sub.add_parser(
        "run",
        help="Run the nights unattended: wait for sunset, then night plan + NINA sequence + NINA + reporting.",
    )
    run_parser.add_argument(
        "--once",
        action="store_true",
        help="Handle one night (tonight, or the next one if tonight is over), then exit with its result.",
    )
    sub.add_parser("config", help="Print effective configuration (password redacted).")
    sub.add_parser(
        "doctor",
        help="Diagnoses if the setup is right (verify YAML config, API reachability, JWT login, telescopes, and NINA executable path...)",
    )
    version_parser = sub.add_parser("version", help="Print hevelius-runner version.")
    version_parser.add_argument(
        "--backend",
        action="store_true",
        help="Also query the Hevelius API /version endpoint (uses api.base_url from config).",
    )
    tel = sub.add_parser("telescope", help="List telescopes or set api.scope_id in the config file.")
    tel_sub = tel.add_subparsers(dest="telescope_cmd", metavar="SUBCOMMAND", required=True)
    tel_sub.add_parser(
        "list",
        help="Print scope_id and name for each telescope (JWT required).",
    )
    p_set = tel_sub.add_parser(
        "set",
        help="Resolve id or name and write api.scope_id to config.yaml.",
    )
    p_set.add_argument(
        "identifier",
        help="Numeric scope_id or exact telescope name (see telescope list).",
    )

    project = sub.add_parser("project", help="List telescope projects or view a project in detail.")
    project_sub = project.add_subparsers(dest="project_cmd", metavar="SUBCOMMAND", required=True)
    project_sub.add_parser(
        "list",
        help="Print projects for configured api.scope_id.",
    )
    p_view = project_sub.add_parser(
        "view",
        help="Print all details for a project (including subframes).",
    )
    p_view.add_argument("--name", help="Exact project name.")
    p_view.add_argument("--project-id", type=int, help="Numeric project_id.")

    add_night_plan_parser(sub)
    add_nina_parser(sub)

    repo_parser = sub.add_parser('volumes', help="Manages files repository (volumes)on local storage.")
    volumes_sub = repo_parser.add_subparsers(dest="volumes_cmd", metavar="SUBCOMMAND")
    rename_parser = volumes_sub.add_parser(
        "rename",
        help="Replace a substring in filenames (basename only) for selected image files.",
    )
    rename_parser.add_argument(
        "old_string",
        help="Substring to find in each file basename (literal match, not a regex).",
    )
    rename_parser.add_argument(
        "new_string",
        help="Replacement text for each match in the basename.",
    )
    _add_volumes_path_args(rename_parser)
    repo_parser.add_argument('-f', "--file", help="Check one specific image file (FITS or XISF)", type=str)
    repo_parser.add_argument("-l", "--list", help="Check image files listed in a text file (one path per line)", type=str)
    repo_parser.add_argument("-d", "--dir",   help="Check all supported image files (FITS/XISF) recursively in this directory", type=str)
    repo_parser.add_argument("-s", "--show-header", help="Displays all header entries for each file", action='store_true')
    repo_parser.add_argument("--tasks", help="Enable API task add/update while scanning files", action='store_true')
    repo_parser.add_argument("--projects", help="Enable project assignment/statistics while scanning files", action='store_true')
    repo_parser.add_argument("--orphans", help="With --projects, print unmatched filenames after project statistics", action='store_true')
    repo_parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase verbosity (-v with --projects: list projects and regexps; -vv: also show per-file regexp match details).",
    )
    repo_parser.add_argument("-a", "--all-files", help="Check files against tasks; defaults to scanning all configured paths.volumes when no --file/--list/--dir is given", action='store_true')
    repo_parser.add_argument("--sanity-db", help="Goes through the list of tasks in a database and checks if all files are present", action='store_true')
    repo_parser.add_argument("--min-task-id", help="Minimum task ID to check (for sanity-db)", type=int)
    repo_parser.add_argument("--max-task-id", help="Maximum task ID to check (for sanity-db)", type=int)
    repo_parser.add_argument("--delete-invalid", help="Delete invalid tasks (no filename or missing file) when using sanity-db", action='store_true')

    return parser

def main(argv: Optional[List[str]] = None) -> int:
    init_windows_console()

    #logging.basicConfig(level=logging.INFO, format="%(levelname)s - %(message)s")
    setup_logging()

    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command

    if command is None:
        parser.print_help()
        return 0

    cm = ConfigManager(args.config)

    if command == "run":
        return cmd_run(cm, once=bool(getattr(args, "once", False)))
    if command == "config":
        return cmd_config(cm)
    if command == "doctor":
        return cmd_doctor(cm, api_client_factory=APIClient)
    if command == "version":
        return cmd_version(args, cm)
    if command == "telescope":
        if args.telescope_cmd == "list":
            return cmd_telescope_list(cm)
        if args.telescope_cmd == "set":
            return cmd_telescope_set(cm, args.identifier)
    if command == "project":
        return cmd_projects(cm, args)
    if command == "night-plan":
        return cmd_night_plan(cm, args)
    if command == "nina":
        return cmd_nina(cm, args)
    if args.command == "volumes":
        return cmd_volumes(cm, args)  # see cmd_volumes.py

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
