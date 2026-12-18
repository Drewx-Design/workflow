"""Small platform helpers for coordinator state, locks, and process liveness."""

import calendar
import os
from pathlib import Path
import subprocess
import sys
import time

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


def lock_byte(fileno):
    if sys.platform == "win32":
        msvcrt.locking(fileno, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock_byte(fileno):
    if sys.platform == "win32":
        msvcrt.locking(fileno, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fileno, fcntl.LOCK_UN)


def process_identity(pid):
    """Return a live POSIX process's identity, or None when it has exited."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass  # It exists, but this user cannot signal it.
    if sys.platform.startswith("linux"):
        try:
            # comm may contain spaces and parentheses; fields after its final ')' start at state.
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if fields[0] in ("Z", "X"):
                return None
            return {"pid": pid, "created": int(fields[19])}
        except (FileNotFoundError, ProcessLookupError):
            return None
        except (IndexError, ValueError) as exc:
            raise OSError(f"Cannot parse start time for process {pid}") from exc
    try:
        result = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
            env={**os.environ, "LC_ALL": "C", "LANG": "C", "TZ": "UTC0"},
            capture_output=True, text=True, timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"Timed out reading process {pid}") from exc
    if result.returncode != 0 or not result.stdout.strip():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        raise OSError(f"Cannot read process {pid}: ps query failed")
    fields = result.stdout.split(maxsplit=1)
    if fields[0].startswith("Z"):
        return None
    try:
        created = calendar.timegm(time.strptime(fields[1].strip(), "%a %b %d %H:%M:%S %Y"))
    except (IndexError, ValueError, OverflowError) as exc:
        raise OSError(f"Cannot parse start time for process {pid}") from exc
    return {"pid": pid, "created": int(created)}


def detached_popen_kwargs():
    if sys.platform == "win32":
        return {"creationflags": (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                  | subprocess.CREATE_BREAKAWAY_FROM_JOB)}
    return {"start_new_session": True}


def default_state_base():
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) if local else Path.home() / "AppData" / "Local"
    if sys.platform == "darwin":
        # Drew 2026-11-18: keep the path the Mac's existing coordinator already uses.
        return Path.home() / "AppData" / "Local"
    state = os.environ.get("XDG_STATE_HOME")
    return Path(state) if state else Path.home() / ".local" / "state"
