"""Transfer a compile copy through the existing private fixer-compile release."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile

import adapters


TAG = "fixer-compile"
ASSET = "fixer-compile.tar"
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_READ_ONLY_TOKEN",
             "ROADMAP_SHADOW_PUBLISH_TOKEN", "ROADMAP_SORT_GITHUB_TOKEN")
REPO_PATTERN = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
JOURNAL_PATTERN = r"stewardship/([0-9a-f]{64})/journal\.jsonl"
RECOVERY = "Run dropbox push again on the sorter computer, or open its next fixer session."


def config_value(key, value):
    if key == "dropbox_repo" and isinstance(value, str) and re.fullmatch(REPO_PATTERN, value):
        return value
    if key == "dropbox_dir" and isinstance(value, str) and Path(value).is_absolute():
        return value
    requirement = "OWNER/REPO" if key == "dropbox_repo" else "an absolute path"
    raise ValueError(f"{key} must be {requirement}")


def _gh(runner, repo_root, *args, cwd=None):
    # All release operations use the stored gh login, including injected runners.
    return runner(adapters._prefix("gh") + list(args),
                  cwd=repo_root if cwd is None else cwd, timeout=600, env_remove=TOKEN_ENV)


def _reason(command):
    return command.error_message or command.stderr.strip() or command.error_code or "command failed"


def _require(command):
    if not command.ok:
        raise ValueError(_reason(command))
    return command.data


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _snapshot(data):
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) and data[key] for key in ("compiledAt", "snapshotSha256")
    ):
        raise ValueError("compile receipt is missing compiledAt or snapshotSha256")
    return {key: data[key] for key in ("compiledAt", "snapshotSha256")}


def _asset(data):
    assets = data.get("assets") if isinstance(data, dict) else None
    if not isinstance(assets, list) or len(assets) != 1 or not isinstance(assets[0], dict):
        raise ValueError(f"release must contain exactly one asset, {ASSET}")
    asset = assets[0]
    if asset.get("name") != ASSET:
        raise ValueError(f"release is missing asset {ASSET}")
    if type(asset.get("size")) is not int or asset["size"] < 0:
        raise ValueError("asset size is missing or invalid")
    if not isinstance(asset.get("digest"), str) or not re.fullmatch(
        r"sha256:[0-9a-fA-F]{64}", asset["digest"]
    ):
        raise ValueError("asset digest must be sha256:<64 hex>")
    return asset


def _check_members(members):
    # Match original names; normalizing first would hide traversal components.
    if len(members) != 2 or not all(member.isreg() for member in members):
        raise ValueError("archive must contain exactly two regular compile files")
    journals = [match for member in members
                if (match := re.fullmatch(JOURNAL_PATTERN, member.name))]
    if len(journals) != 1:
        raise ValueError("archive must contain exactly one compile journal with its original relative name")
    artifact_pattern = rf"stewardship/{journals[0].group(1)}/artifacts/[0-9a-f]{{64}}\.json"
    if sum(bool(re.fullmatch(artifact_pattern, member.name)) for member in members) != 1:
        raise ValueError("archive must contain the same compile's artifact with its original relative name")


def _pack(staging, destination):
    paths = []
    for path in sorted(staging.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("export contains a non-regular file")
        paths.append(path)
    with tarfile.open(destination, "w") as archive:
        members = [archive.gettarinfo(str(path), arcname=path.relative_to(staging).as_posix())
                   for path in paths]
        _check_members(members)
        for path, member in zip(paths, members):
            with path.open("rb") as stream:
                archive.addfile(member, stream)


def _delete_prev(prev, warnings):
    try:
        shutil.rmtree(prev)
    except OSError as exc:
        warnings.append(f"Could not delete {prev}: {exc}")


def _recover(current, prev, warnings):
    if prev.exists():
        if current.exists():
            _delete_prev(prev, warnings)
        else:
            prev.rename(current)


def _promote(staging, current, prev, warnings):
    if prev.exists():
        raise ValueError(f"Cannot promote while prev exists: {prev}")
    if not current.exists():
        staging.rename(current)
        return
    current.rename(prev)
    try:
        staging.rename(current)
    except OSError as exc:
        try:
            prev.rename(current)
        except OSError as restore_error:
            raise OSError(f"Promotion failed: {exc}; restoring prev also failed: {restore_error}") from exc
        raise
    _delete_prev(prev, warnings)


def _failure(state, step, reason, warnings=()):
    receipt = {"state": state, "step": step, "reason": str(reason)}
    if warnings:
        receipt["warnings"] = warnings
    return receipt


def push(config, repo_root, *, gh_runner=None, command_runner=None):
    gh_runner = gh_runner or adapters.run
    command_runner = command_runner or adapters.run
    step = "config"
    uploaded = False
    try:
        repo = config_value("dropbox_repo", config.get("dropbox_repo"))
        if repo_root is None:
            raise ValueError("primary checkout is unavailable")
        repo_root = Path(repo_root)
        step = "visibility"
        data = _require(_gh(gh_runner, repo_root, "repo", "view", repo, "--json", "visibility"))
        if not isinstance(data, dict) or data.get("visibility") != "PRIVATE":
            raise ValueError("dropbox_repo must have PRIVATE visibility")
        step = "export"
        with tempfile.TemporaryDirectory(prefix="herdr-dropbox-push-") as temporary:
            work = Path(temporary)
            staging = work / "compile"
            staging.mkdir()
            data = _require(command_runner(
                [shutil.which("npm") or "npm", "run", "--silent", "roadmap:start-command", "--",
                 f"--export-compile={staging}"], cwd=repo_root, timeout=600,
            ))
            if not isinstance(data, dict) or data.get("status") not in ("exported", "unchanged"):
                raise ValueError((data.get("reason") or "compile export is unavailable")
                                 if isinstance(data, dict) else "invalid compile export receipt")
            snapshot = _snapshot(data)
            step = "pack"
            archive = work / ASSET
            _pack(staging, archive)
            digest = "sha256:" + _sha256(archive)
            step = "upload"
            # --clobber can remove the old asset even when this command fails.
            uploaded = True
            _require(_gh(gh_runner, repo_root, "release", "upload", TAG, ASSET, "--clobber",
                         "-R", repo, cwd=work))
            step = "read-back"
            asset = _asset(_require(_gh(gh_runner, repo_root, "api", f"repos/{repo}/releases/tags/{TAG}")))
            if asset["digest"].lower() != digest:
                raise ValueError("uploaded asset digest differs from local SHA-256")
        return {"state": "pushed", **snapshot, "digest": digest}
    except (OSError, ValueError, tarfile.TarError, TimeoutError) as exc:
        reason = f"{exc}. {RECOVERY}" if uploaded else str(exc)
        return _failure("refused" if step in ("config", "visibility") else "failed", step, reason)


def pull(config, repo_root, *, gh_runner=None, command_runner=None):
    gh_runner = gh_runner or adapters.run
    command_runner = command_runner or adapters.run
    step = "config"
    warnings = []
    try:
        repo = config_value("dropbox_repo", config.get("dropbox_repo"))
        current = Path(config_value("dropbox_dir", config.get("dropbox_dir")))
        if repo_root is None:
            raise ValueError("primary checkout is unavailable")
        repo_root = Path(repo_root)
        prev = current.with_name(current.name + ".prev")
        step = "recovery"
        _recover(current, prev, warnings)
        step = "release"
        asset = _asset(_require(_gh(gh_runner, repo_root, "api", f"repos/{repo}/releases/tags/{TAG}")))
        step = "download"
        with tempfile.TemporaryDirectory(prefix="herdr-dropbox-download-") as download:
            _require(_gh(gh_runner, repo_root, "release", "download", TAG, "-p", ASSET,
                         "-D", download, "-R", repo))
            archive_path = Path(download) / ASSET
            step = "digest"
            if _sha256(archive_path) != asset["digest"][7:].lower():
                raise ValueError("download SHA-256 differs from the published digest")
            step = "members"
            with tarfile.open(archive_path, "r:") as archive:
                _check_members(archive.getmembers())
                step = "extract"
                current.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=f".{current.name}-", dir=current.parent) as temporary:
                    staging = Path(temporary)
                    archive.extractall(staging, filter="data")
                    step = "validation"
                    data = _require(command_runner(
                        [shutil.which("npm") or "npm", "run", "--silent", "roadmap:start-command", "--",
                         "--queue", f"--compile-root={staging}"], cwd=repo_root, timeout=600,
                    ))
                    if not isinstance(data, dict) or data.get("queueUnavailableReason") is not None:
                        raise ValueError((data.get("queueUnavailableReason") or "compile validation is unavailable")
                                         if isinstance(data, dict) else "invalid compile validation receipt")
                    snapshot = _snapshot(data.get("snapshot"))
                    step = "promotion"
                    _promote(staging, current, prev, warnings)
        receipt = {"state": "pulled", **snapshot, "digest": asset["digest"]}
        if warnings:
            receipt["warnings"] = warnings
        return receipt
    except (OSError, ValueError, tarfile.TarError, TimeoutError) as exc:
        return _failure("refused" if step == "config" else "failed", step, exc, warnings)
