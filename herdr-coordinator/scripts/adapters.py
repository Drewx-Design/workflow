"""Argument-list adapters for the coordinator's external commands."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from dataclasses import dataclass
from typing import Any


@dataclass
class CommandResult:
    ok: bool
    returncode: int | None
    stdout: str
    stderr: str
    data: Any = None
    error_code: str | None = None
    error_message: str | None = None


def _text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _json(stdout: str) -> Any:
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return None


def run(argv, *, cwd=None, timeout=60, env_remove=()) -> CommandResult:
    """Run a list of arguments without a shell; retain the full JSON envelope."""
    if not isinstance(argv, list):
        raise TypeError("argv must be a list")
    if not argv:
        raise ValueError("argv must contain an executable")

    child_env = os.environ.copy()
    for name in env_remove:
        child_env.pop(name, None)
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            timeout=timeout,
            env=child_env,
            shell=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            # The detached watcher has no console; without this flag every
            # console child (herdr, git, gh) opens and closes its own window.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = _text(exc.stdout)
        return CommandResult(
            False, None, stdout, _text(exc.stderr), _json(stdout),
            "timeout", f"Command timed out after {timeout} seconds",
        )
    except OSError as exc:
        code = "command_not_found" if isinstance(exc, FileNotFoundError) else "execution_error"
        return CommandResult(False, None, "", str(exc), None, code, str(exc))

    data = _json(completed.stdout)
    result = CommandResult(
        completed.returncode == 0, completed.returncode,
        completed.stdout, completed.stderr, data,
    )
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        result.ok = False
        result.error_code = data["error"].get("code", "command_failed")
        result.error_message = data["error"].get("message", "Command returned an error")
    elif not result.ok:
        result.error_code = "command_failed"
        result.error_message = completed.stderr.strip() or f"Command exited with {completed.returncode}"
    return result


def _prefix(name: str) -> list[str]:
    override = os.environ.get(f"HERDR_COORD_{name.upper()}")
    if override is not None:
        try:
            prefix = json.loads(override)
        except json.JSONDecodeError as exc:
            raise ValueError(f"HERDR_COORD_{name.upper()} must be a JSON argv list") from exc
        if not isinstance(prefix, list) or not prefix or not all(isinstance(arg, str) for arg in prefix):
            raise ValueError(f"HERDR_COORD_{name.upper()} must be a nonempty JSON argv list")
        return prefix
    return [shutil.which(name) or name]


def herdr(*args, **kw) -> CommandResult:
    return run(_prefix("herdr") + list(args), **kw)


def git(*args, cwd, **kw) -> CommandResult:
    return run(_prefix("git") + list(args), cwd=cwd, **kw)


def gh(*args, cwd=None, **kw) -> CommandResult:
    removed = tuple(kw.pop("env_remove", ())) + ("GITHUB_TOKEN", "GH_TOKEN")
    return run(_prefix("gh") + list(args), cwd=cwd, env_remove=removed, **kw)


def wyrd(*args, **kw) -> CommandResult:
    """Run Wyrd Connect CLI; checks ~/.local/bin/wyrd when detached watchers lack it on PATH."""
    prefix = _prefix("wyrd")
    if prefix == ["wyrd"]:
        local_bin = Path.home() / ".local" / "bin" / "wyrd"
        if local_bin.is_file():
            prefix = [str(local_bin)]
    return run(prefix + list(args), **kw)


SWEEP_DIR = Path.home() / ".claude" / "scripts" / "worktree-sweep"


def sweep(script: str, *args, **kw) -> CommandResult:
    """Run one of the worktree sweep's node scripts (record-hook.mjs, mark-done.mjs).
    A machine without the sweep installed gets a plain failure, not a crash."""
    if not (SWEEP_DIR / script).is_file():
        return CommandResult(False, None, "", "", None, "not_installed", f"worktree sweep not installed at {SWEEP_DIR}")
    return run(_prefix("node") + [str(SWEEP_DIR / script)] + list(args), **kw)


def install_packages(path, log_dir) -> bool:
    """Start `npm ci` in a new worktree that has a package-lock.json and no npm install yet.

    Detached and best effort: the start never waits on it or fails for it. Without packages a
    example-repo worktree's pre-push hook passes the push with no checks (C22 retro, 2026-12-14:
    four worker sessions pushed unchecked). Returns whether an install was started."""
    root = Path(path)
    import oscompat
    try:
        if not (root / "package-lock.json").is_file() or (root / "node_modules" / ".package-lock.json").exists():
            return False
        npm = shutil.which("npm")
        if not npm:
            return False
        log = Path(log_dir) / f"{root.name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            subprocess.Popen([npm, "ci", "--no-audit", "--no-fund"], cwd=root, stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, **oscompat.detached_popen_kwargs())
    except OSError:
        return False
    return True


def herdr_reachable() -> bool:
    result = herdr("workspace", "list")
    return result.ok and result.data is not None
