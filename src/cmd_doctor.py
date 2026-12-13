import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable

from api_client import APIClient
from config_manager import ConfigManager
from console_color import GREEN, RED, YELLOW, color_segment
from cmd_volumes import _monitor_volumes_from_config

logger = logging.getLogger(__name__)


def _ok() -> str:
    return color_segment(GREEN, "OK", sys.stdout)


def _fail() -> str:
    return color_segment(RED, "FAILED", sys.stdout)


def _warn() -> str:
    return color_segment(YELLOW, "WARNING", sys.stdout)


def _check_nina_setup(nina_cfg: dict) -> int:
    """NINA profile, file pattern and skeleton sequence (OS-13). Returns 1 on a hard failure."""
    from nina_profile import file_pattern_problems, load_profile
    from nina_sequence import SkeletonError, load_skeleton, skeleton_warnings

    code = 0
    profile_id = str(nina_cfg.get("profile_id") or "").strip()
    if not profile_id:
        logger.warning(
            f"NINA profile — nina.profile_id not set  {_warn()}\n"
            "     Run `hevelius-runner nina profiles` and put the profile id under `nina:` in the config:\n"
            "       nina:\n"
            "         profile_id: <Profile id>"
        )
    else:
        try:
            prof = load_profile(profile_id)
            filters = ", ".join(prof.filters) or "no filter wheel filters"
            logger.info(f"NINA profile — {prof.name!r} ({filters})  {_ok()}")
            for problem in file_pattern_problems(prof.file_pattern):
                logger.warning(f"NINA file pattern — {problem}  {_warn()}")
        except (OSError, ValueError) as e:
            code = 1
            logger.error(f"NINA profile — {e}  {_fail()}")

    skeleton = str(nina_cfg.get("skeleton_sequence") or "").strip()
    if not skeleton:
        logger.warning(
            f"NINA skeleton — nina.skeleton_sequence not set  {_warn()}\n"
            "     Set it to the site's skeleton sequence saved from NINA (see doc/nina-integration.md,\n"
            "     'Deployment checklist'), e.g. the example in the repo:\n"
            "       nina:\n"
            "         skeleton_sequence: templates/nina-hevelius/hakos-skeleton.json"
        )
    else:
        try:
            root = load_skeleton(skeleton)
            logger.info(f"NINA skeleton — {skeleton}  {_ok()}")
            for w in skeleton_warnings(root):
                logger.warning(f"NINA skeleton — {w}  {_warn()}")
        except SkeletonError as e:
            code = 1
            logger.error(f"NINA skeleton — {e}  {_fail()}")

    try:
        from nina_controller import running_nina_processes

        running = running_nina_processes()
        if running:
            pids = ", ".join(str(p.pid) for p in running)
            logger.warning(f"NINA — running now (pid {pids}); `nina run` will refuse to start  {_warn()}")
    except Exception:
        pass
    return code


def cmd_doctor(cm: ConfigManager, api_client_factory: Callable[[dict], Any] = APIClient) -> int:

    # The api_client_factory is used in tests, to override the actual APIClient class with a mock.

    exit_code = 0
    api_cfg = cm.get_api_config()
    required_api = ("base_url", "timeout", "username", "password")
    missing = [k for k in required_api if not str(api_cfg.get(k, "")).strip()]
    if missing:
        logger.error(f"API config — missing: {', '.join(missing)}  {_fail()}")
        return 1

    client = api_client_factory(api_cfg)
    version_ok = False
    try:
        version = client.get_version()
        logger.info(f"API reachable — {api_cfg['base_url'].rstrip('/')}/ (version {version})  {_ok()}")
        version_ok = True
    except Exception as e:
        exit_code = 1
        logger.error(f"API reachable — unreachable: {e}  {_fail()}")

    login_ok = False
    if version_ok:
        try:
            login = client.login()
            if not login.status or not login.token:
                exit_code = 1
                logger.error(f"Login — {login.msg or 'no JWT token in response'}  {_fail()}")
            else:
                login_ok = True
                logger.info(f"Login — authenticated as {api_cfg['username']!r} (user id {login.user_id})  {_ok()}")
        except Exception as e:
            exit_code = 1
            logger.error(f"Login — {e}  {_fail()}")
    else:
        logger.info("Login — skipped (API not reached)")

    if version_ok and login_ok:
        try:
            scopes = client.list_telescopes()
            sid = api_cfg.get("scope_id")
            if sid is None or not str(sid).strip():
                logger.info("Telescope — api.scope_id not set; use `telescope list` and `telescope set`")
            else:
                want = int(sid)
                ids = {int(t.get("scope_id")) for t in scopes if t.get("scope_id") is not None}
                if want not in ids:
                    exit_code = 1
                    logger.error(
                        f"Telescope — scope_id={want} not found in API list ({len(scopes)} telescope(s))  {_fail()}"
                    )
                else:
                    names = [t.get("name") for t in scopes if int(t.get("scope_id", -1)) == want]
                    label = names[0] if names else "?"
                    logger.info(
                        f"Telescope — scope_id={want} ({label!r}), {len(scopes)} telescope(s) available  {_ok()}"
                    )
        except Exception as e:
            exit_code = 1
            logger.error(f"Telescope — {e}  {_fail()}")
    elif version_ok:
        logger.info("Telescope — skipped (not authenticated)")
    else:
        logger.info("Telescope — skipped (API not reached)")

    nina_cfg = cm.get_nina_config()
    exe = nina_cfg.get("executable_path", "")
    nina_path = Path(str(exe)) if exe else None
    if not nina_path or not nina_path.is_file():
        exit_code = 1
        logger.error(f"NINA — executable not found: {exe!r}  {_fail()}")
    else:
        logger.info(f"NINA — {nina_path}  {_ok()}")
    if _check_nina_setup(nina_cfg):
        exit_code = 1

    volumes = _monitor_volumes_from_config(cm)
    if not volumes:
        logger.info("Volumes — none configured")
    else:
        for path, nickname in volumes:
            if not os.path.isdir(path):
                exit_code = 1
                logger.error(f"Volume '{nickname}' — {path}  {_fail()} (directory not found)")
            else:
                try:
                    os.listdir(path)
                    logger.info(f"Volume '{nickname}' — {path}  {_ok()}")
                except OSError as e:
                    exit_code = 1
                    logger.error(f"Volume '{nickname}' — {path}  {_fail()} ({e})")

    if exit_code == 0:
        logger.info(f"All checks passed  {_ok()}")
    else:
        logger.error(f"Doctor — one or more checks failed (see above)  {_fail()}")
    return exit_code
