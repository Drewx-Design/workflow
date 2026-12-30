#!/usr/bin/env python3
"""Ask Gemini 4 Neon for one review and print its findings as JSON.

Usage: neon.py --role reviewer|premise|contradictions|debug FILE [FILE...]

Exit 0: findings printed (for contradictions, an empty list is a clean sweep).
1: Neon failed. 2: Neon unavailable (agy missing, signed out, or the model not
listed). 3: no findings from a reviewer, premise or debug call, which counts as a
failed review, never a clean one. 4: the organization-name scan matched a name;
nothing was sent. 5: the call itself is wrong (bad arguments, unreadable file, or
the scan could not run); nothing was sent. Stdout carries only the findings JSON.
Every call appends one line to ~/.local/share/neon/calls.log.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

SKILL = Path(__file__).resolve().parents[1]
ASK_NEON = SKILL / "scripts" / "ask-neon.sh"
SCHEMA = SKILL / "references" / "findings.schema.json"
ROLES = ("reviewer", "premise", "contradictions", "debug")
# glm-opinion's shared organization-name scan guards every outside model call.
ORG_NAME_SCAN = SKILL.parent / "glm-opinion" / "scripts" / "deny-scan.sh"
SCAN_MATCHED = 3  # deny-scan.sh: 0 clean, 2 usage, 3 a name matched, 4 list missing


class CallError(Exception):
    """A problem with the call, not with Neon; nothing was sent."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"neon.py: {message}", file=sys.stderr)
        sys.exit(5)


def home() -> Path:
    return Path(os.environ.get("NEON_HOME", Path.home() / ".local" / "share" / "neon")).expanduser()


def read_sources(paths: list[str]) -> dict[str, str]:
    # Files under the working directory keep their relative path; any other file
    # is named by its base name, so no home or machine path reaches the packet.
    cwd = Path.cwd()
    files = {}
    for given in paths:
        try:
            path = Path(given).resolve(strict=True)
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise CallError(f"cannot read {given}: {error}") from error
        name = path.relative_to(cwd).as_posix() if path.is_relative_to(cwd) else path.name
        if name in files:
            raise CallError(f"two files would share the packet name {name}")
        files[name] = text
    return files


def render(files: dict[str, str]) -> str:
    parts = []
    for name, text in sorted(files.items()):
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        parts.append(f"=== FILE: {name} ===\n")
        parts.extend(f"{number}: {line.removesuffix(chr(13))}\n" for number, line in enumerate(lines, 1))
        parts.append("\n")
    return "".join(parts)


def org_name_scan(files: dict[str, str], work: Path) -> int:
    scanner = Path(os.environ["NEON_DENY_SCAN"]) if os.environ.get("NEON_DENY_SCAN") else ORG_NAME_SCAN
    if not scanner.is_file():
        return 0
    args = []
    for index, (name, text) in enumerate(sorted(files.items()), 1):
        for label, data in ((f"file {index} name", name), (f"file {index}", text)):
            part = work / f"scan-{len(args)}"
            part.write_text(data, encoding="utf-8")
            args += ["--part", label, str(part)]
    try:
        result = subprocess.run(["bash", str(scanner), *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except OSError as error:
        raise CallError(f"organization-name scan could not run: {error}") from error
    if result.returncode not in (0, SCAN_MATCHED):
        raise CallError(f"organization-name scan could not run (exit {result.returncode}): {result.stderr.strip()}")
    if result.returncode == SCAN_MATCHED:
        print(f"SCAN_REFUSED: {result.stderr.strip()}", file=sys.stderr)
    return result.returncode


def answer(run: Path) -> dict | None:
    try:
        envelope = json.loads((run / "raw.json").read_text(encoding="utf-8"))
        output = envelope.get("structured_output")
        if not isinstance(output, dict):
            output = json.loads(envelope.get("response") or "null")
    except Exception:
        return None
    if not isinstance(output, dict) or not isinstance(output.get("findings"), list):
        return None
    return output


def log(role: str, outcome: str, run_id: str) -> None:
    home().mkdir(parents=True, exist_ok=True)
    with (home() / "calls.log").open("a", encoding="utf-8") as calls:
        calls.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')}\t{role}\t{outcome}\t{run_id}\n")


def ask(role: str, paths: list[str], run_id: str) -> tuple[int, str]:
    files = read_sources(paths)
    run = home() / "runs" / run_id
    run.mkdir(parents=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=run) as temporary:
        work = Path(temporary)
        if org_name_scan(files, work) == SCAN_MATCHED:
            return 4, "scan-refused"
        packet = run / "packet.txt"
        packet.write_text(render(files), encoding="utf-8")
        role_prompt = work / "role-prompt.txt"
        role_text = (SKILL / "references" / "roles" / f"{role}.md").read_text(encoding="utf-8")
        role_prompt.write_text(f"{role_text.rstrip()}\n\nUse this JSON schema for output fields. "
                               f"Set the top-level role to {role!r}.\n\n"
                               f"{SCHEMA.read_text(encoding='utf-8')}", encoding="utf-8")
        # ask-neon.sh writes only status lines; keep them off stdout.
        status = subprocess.run(["bash", str(ASK_NEON), "--packet", str(packet), "--role-prompt",
                                 str(role_prompt), "--schema", str(SCHEMA), "--run-dir", str(run)],
                                stdin=subprocess.DEVNULL, stdout=sys.stderr).returncode
    if status == 2:
        return 2, "unavailable"
    result = answer(run) if status == 0 else None
    if result is None:
        print(f"Neon failed. Run: {run}", file=sys.stderr)
        return 1, "failed"
    clean_reviewer = (
        role == "reviewer"
        and isinstance(result.get("clean_verdict"), str)
        and bool(result["clean_verdict"].strip())
    )
    if not result["findings"] and role != "contradictions" and not clean_reviewer:
        print(f"Neon returned no findings; treat it as a failed review. Run: {run}", file=sys.stderr)
        return 3, "empty"
    print(json.dumps(result, indent=2))
    return 0, "ok"


def main() -> int:
    parser = Parser(description="Ask Gemini 4 Neon for one review.")
    parser.add_argument("--role", required=True, choices=ROLES)
    parser.add_argument("files", nargs="+")
    args = parser.parse_args()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:6]
    try:
        code, outcome = ask(args.role, args.files, run_id)
    except CallError as error:
        print(f"neon.py: {error}; nothing was sent.", file=sys.stderr)
        code, outcome = 5, "call-error"
    log(args.role, outcome, run_id)
    return code


if __name__ == "__main__":
    sys.exit(main())
