import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import adapters
import herdr_coord
import registry


ASSET = "fixer-compile.tar"
REPO = "example-org/compile-dropbox"
JOURNAL = "stewardship/" + "a" * 64 + "/journal.jsonl"
ARTIFACT = "stewardship/" + "a" * 64 + "/artifacts/" + "b" * 64 + ".json"
TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_READ_ONLY_TOKEN",
          "ROADMAP_SHADOW_PUBLISH_TOKEN", "ROADMAP_SORT_GITHUB_TOKEN")


def result(data=None, *, ok=True, reason="command failed"):
    return adapters.CommandResult(ok, 0 if ok else 1, json.dumps(data),
                                  "" if ok else reason, data,
                                  None if ok else "command_failed",
                                  None if ok else reason)


def compile_files(label="new"):
    artifact = json.dumps({"payload": label}).encode()
    snapshot = {"compiledAt": "2026-11-18T12:00:00Z",
                "snapshotSha256": hashlib.sha256(artifact).hexdigest()}
    journal = (json.dumps({"at": snapshot["compiledAt"], "event": snapshot}) + "\n").encode()
    return {JOURNAL: journal, ARTIFACT: artifact}, snapshot


def archive_bytes(files=None, members=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        if members is None:
            members = []
            for name, content in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                members.append((member, content))
        for member, content in members:
            archive.addfile(member, io.BytesIO(content))
    return stream.getvalue()


def tree_bytes(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


class FakeGh:
    def __init__(self, events, archive):
        self.events = events
        self.archive = archive
        self.calls = []
        self.visibility = result({"visibility": "PRIVATE"})
        self.release = None
        self.upload_result = result()
        self.download_result = result()

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        args = argv[1:]
        if args[:2] == ["repo", "view"]:
            self.events.append("visibility")
            return self.visibility
        if args[:2] == ["release", "upload"]:
            self.events.append("upload")
            self.archive = (Path(kwargs["cwd"]) / args[3]).read_bytes()
            return self.upload_result
        if args[:2] == ["release", "download"]:
            self.events.append("download")
            if self.download_result.ok:
                (Path(args[args.index("-D") + 1]) / ASSET).write_bytes(self.archive)
            return self.download_result
        if args == ["api", f"repos/{REPO}/releases/tags/fixer-compile"]:
            self.events.append("release")
            return self.release if self.release is not None else result({"assets": [{
                "name": ASSET, "size": len(self.archive),
                "digest": "sha256:" + hashlib.sha256(self.archive).hexdigest(),
            }]})
        raise AssertionError(f"unexpected gh call: {argv}")


class FakeCommands:
    def __init__(self, events):
        self.events = events
        self.calls = []
        self.files, self.snapshot = compile_files()
        self.export_result = None
        self.validation_result = None
        self.staging_paths = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[-1].startswith("--export-compile="):
            self.events.append("export")
            staging = Path(argv[-1].split("=", 1)[1])
            self.staging_paths.append(staging)
            for name, content in self.files.items():
                path = staging / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            return self.export_result if self.export_result is not None else result({
                "status": "exported", **self.snapshot})
        if argv[-2] == "--queue" and argv[-1].startswith("--compile-root="):
            self.events.append("validation")
            staging = Path(argv[-1].split("=", 1)[1])
            self.staging_paths.append(staging)
            if self.validation_result is not None:
                return self.validation_result
            files = tree_bytes(staging)
            snapshot = json.loads(files[JOURNAL])["event"]
            if hashlib.sha256(files[ARTIFACT]).hexdigest() != snapshot["snapshotSha256"]:
                return result({"snapshot": None, "queue": None,
                               "queueUnavailableReason": "artifact hash mismatch"})
            return result({"snapshot": snapshot, "queue": []})
        raise AssertionError(f"unexpected compile command: {argv}")


class DropboxTest(unittest.TestCase):
    def setUp(self):
        self.dropbox = importlib.import_module("dropbox")
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.primary = self.root / "primary"
        self.primary.mkdir()
        self.current = self.root / "copy"
        self.prev = self.root / "copy.prev"
        self.config = {"dropbox_repo": REPO, "dropbox_dir": str(self.current)}
        self.events = []
        self.files, self.snapshot = compile_files()
        self.gh = FakeGh(self.events, archive_bytes(self.files))
        self.commands = FakeCommands(self.events)
        self.env = mock.patch.dict(os.environ, {"HERDR_COORD_GH": '["fake-gh"]'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def push(self, config=None, **kwargs):
        return self.dropbox.push(self.config if config is None else config, self.primary,
                                 gh_runner=kwargs.get("gh_runner", self.gh),
                                 command_runner=self.commands)

    def pull(self, config=None, **kwargs):
        return self.dropbox.pull(self.config if config is None else config, self.primary,
                                 gh_runner=kwargs.get("gh_runner", self.gh),
                                 command_runner=self.commands)

    def old_copy(self, path=None, label="old"):
        path = self.current if path is None else path
        path.mkdir()
        (path / "old.bin").write_bytes(label.encode())
        return tree_bytes(path)

    def assert_failed(self, receipt, step):
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["step"], step)
        self.assertTrue(receipt["reason"])

    def assert_temps_removed(self):
        for staging in self.commands.staging_paths:
            self.assertFalse(staging.exists())
        for argv, _ in self.gh.calls:
            if "-D" in argv:
                self.assertFalse(Path(argv[argv.index("-D") + 1]).exists())
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         sorted(name for name in ("primary", "copy", "copy.prev")
                                if (self.root / name).exists()))

    def test_push_refuses_nonprivate_and_failed_visibility_before_export(self):
        for visibility in ("PUBLIC", "INTERNAL", None):
            with self.subTest(visibility=visibility):
                self.events.clear()
                self.gh.visibility = result({"visibility": visibility}) if visibility else result(ok=False)
                receipt = self.push()
                self.assertEqual(receipt["state"], "refused")
                self.assertEqual(receipt["step"], "visibility")
                self.assertEqual(self.events, ["visibility"])
                self.assertEqual(self.commands.calls, [])

    def test_push_private_orders_commands_and_packs_exact_regular_files(self):
        receipt = self.push()
        self.assertEqual(receipt["state"], "pushed")
        self.assertEqual(self.events, ["visibility", "export", "upload", "release"])
        self.assertEqual(receipt["compiledAt"], self.snapshot["compiledAt"])
        self.assertEqual(receipt["snapshotSha256"], self.snapshot["snapshotSha256"])
        self.assertEqual(receipt["digest"], "sha256:" + hashlib.sha256(self.gh.archive).hexdigest())
        self.assertEqual(self.gh.calls[0][0][1:], ["repo", "view", REPO, "--json", "visibility"])
        self.assertEqual(self.gh.calls[1][0][1:],
                         ["release", "upload", "fixer-compile", ASSET, "--clobber", "-R", REPO])
        with tarfile.open(fileobj=io.BytesIO(self.gh.archive), mode="r:") as archive:
            self.assertEqual({member.name for member in archive}, set(self.files))
            self.assertTrue(all(member.isreg() for member in archive.getmembers()))
            for member in archive.getmembers():
                self.assertEqual(archive.extractfile(member).read(), self.files[member.name])
        argv, options = self.commands.calls[0]
        self.assertEqual(argv[1:-1], ["run", "--silent", "roadmap:start-command", "--"])
        self.assertEqual(options, {"cwd": self.primary, "timeout": 600})
        self.assert_temps_removed()

    def test_push_checks_visibility_every_time(self):
        self.assertEqual(self.push()["state"], "pushed")
        self.gh.visibility = result({"visibility": "PUBLIC"})
        self.events.clear()
        self.assertEqual(self.push()["state"], "refused")
        self.assertEqual(self.events, ["visibility"])

    def test_push_unavailable_and_malformed_exports_do_not_upload(self):
        for exported in (result({"status": "unavailable", "reason": "no compile"}),
                         result({"status": "exported", "compiledAt": "at"}),
                         result({"status": "unknown", **self.snapshot}), result(ok=False)):
            with self.subTest(exported=exported.data):
                self.events.clear()
                self.commands.export_result = exported
                self.assert_failed(self.push(), "export")
                self.assertEqual(self.events, ["visibility", "export"])
                self.assert_temps_removed()

    def test_push_accepts_unchanged_export(self):
        self.commands.export_result = result({"status": "unchanged", **self.snapshot})
        self.assertEqual(self.push()["state"], "pushed")

    def test_push_rejects_export_with_extra_file_before_upload(self):
        self.commands.files["extra"] = b"extra"
        self.assert_failed(self.push(), "pack")
        self.assertNotIn("upload", self.events)

    def test_push_readback_mismatch_and_postupload_failures_name_recovery(self):
        failures = (("read-back", result({"assets": [{"name": ASSET, "size": 1,
                                                      "digest": "sha256:" + "0" * 64}]})),
                    ("read-back", result(ok=False, reason="404 release not found")),
                    ("upload", None))
        for step, release in failures:
            with self.subTest(step=step, release=release):
                self.gh.release = release
                self.gh.upload_result = result(ok=step != "upload", reason="404 release not found")
                receipt = self.push()
                self.assert_failed(receipt, step)
                self.assertIn("dropbox push", receipt["reason"])
                self.assertIn("sorter computer", receipt["reason"])
                self.assertIn("next fixer session", receipt["reason"])
                self.assert_temps_removed()

    def test_all_gh_child_environments_strip_five_tokens(self):
        child_envs = []

        def subprocess_run(argv, **kwargs):
            child_envs.append(kwargs["env"])
            fake = self.gh(argv, cwd=kwargs["cwd"])
            return subprocess.CompletedProcess(argv, fake.returncode, fake.stdout, fake.stderr)

        with mock.patch.dict(os.environ, {key: "parent-token" for key in TOKENS}), \
                mock.patch.object(adapters.subprocess, "run", side_effect=subprocess_run):
            self.assertEqual(self.push(gh_runner=adapters.run)["state"], "pushed")
            self.assertEqual(self.pull(gh_runner=adapters.run)["state"], "pulled")
            self.assertTrue(all(os.environ[key] == "parent-token" for key in TOKENS))
        self.assertEqual(len(child_envs), 5)
        for environment in child_envs:
            self.assertTrue(all(key not in environment for key in TOKENS))

    def test_pull_roundtrip_validates_before_replacing_current(self):
        old = self.old_copy()

        def validate(argv, **kwargs):
            self.assertEqual(tree_bytes(self.current), old)
            return FakeCommands.__call__(self.commands, argv, **kwargs)

        receipt = self.dropbox.pull(self.config, self.primary,
                                    gh_runner=self.gh, command_runner=validate)
        self.assertEqual(receipt["state"], "pulled")
        self.assertEqual(tree_bytes(self.current), self.files)
        self.assertEqual({key: receipt[key] for key in self.snapshot}, self.snapshot)
        self.assertEqual(self.events, ["release", "download", "validation"])
        argv, options = self.commands.calls[0]
        self.assertEqual(argv[1:-1], ["run", "--silent", "roadmap:start-command", "--", "--queue"])
        self.assertEqual(options, {"cwd": self.primary, "timeout": 600})
        self.assertEqual(self.commands.staging_paths[0].parent, self.current.parent)
        self.assertFalse(self.prev.exists())
        self.assert_temps_removed()

    def test_two_successive_pulls_leave_no_prev(self):
        for label in ("first", "second"):
            self.files, self.snapshot = compile_files(label)
            self.gh.archive = archive_bytes(self.files)
            self.assertEqual(self.pull()["state"], "pulled")
            self.assertEqual(tree_bytes(self.current), self.files)
            self.assertFalse(self.prev.exists())
            self.assert_temps_removed()

    def test_pull_release_metadata_failures_preserve_current(self):
        old = self.old_copy()
        valid = {"name": ASSET, "size": len(self.gh.archive), "digest": "sha256:" + "0" * 64}
        for release in (result(ok=False, reason="404 release not found"),
                        result({"assets": []}), result({"assets": [{**valid, "digest": None}]}),
                        result({"assets": [{**valid, "digest": "0" * 64}]}),
                        result({"assets": [{**valid, "digest": "sha256:bad"}]}),
                        result({"assets": [{**valid, "size": None}]})):
            with self.subTest(release=release.data):
                self.gh.release = release
                self.events.clear()
                self.assert_failed(self.pull(), "release")
                self.assertEqual(self.events, ["release"])
                self.assertEqual(tree_bytes(self.current), old)

    def test_pull_digest_mismatch_preserves_current(self):
        old = self.old_copy()
        self.gh.release = result({"assets": [{"name": ASSET, "size": len(self.gh.archive),
                                             "digest": "sha256:" + "0" * 64}]})
        self.assert_failed(self.pull(), "digest")
        self.assertEqual(tree_bytes(self.current), old)
        self.assertNotIn("validation", self.events)
        self.assert_temps_removed()

    def test_pull_download_failure_preserves_previous_or_absent_copy(self):
        self.gh.download_result = result(ok=False)
        self.assert_failed(self.pull(), "download")
        self.assertFalse(self.current.exists())
        old = self.old_copy()
        self.assert_failed(self.pull(), "download")
        self.assertEqual(tree_bytes(self.current), old)
        self.assert_temps_removed()

    def test_pull_failed_extraction_preserves_current_and_cleans_staging(self):
        old = self.old_copy()
        extract = tarfile.TarFile.extractall

        def interrupted(archive, path, **kwargs):
            self.assertEqual(kwargs, {"filter": "data"})
            extract(archive, path, **kwargs)
            raise OSError("extraction interrupted")

        with mock.patch.object(tarfile.TarFile, "extractall", interrupted):
            self.assert_failed(self.pull(), "extract")
        self.assertEqual(tree_bytes(self.current), old)
        self.assert_temps_removed()

    def test_pull_truncated_or_inconsistent_artifact_fails_validation(self):
        old = self.old_copy()
        for artifact in (self.files[ARTIFACT][:2], b'{"payload":"different"}'):
            with self.subTest(artifact=artifact):
                self.gh.archive = archive_bytes({**self.files, ARTIFACT: artifact})
                self.assert_failed(self.pull(), "validation")
                self.assertEqual(tree_bytes(self.current), old)
                self.assert_temps_removed()

    def test_pull_requires_snapshot_and_no_unavailable_reason(self):
        old = self.old_copy()
        for validation in (result({"snapshot": None}), result(ok=False),
                           result({"snapshot": self.snapshot, "queueUnavailableReason": "unavailable"}),
                           result({"snapshot": self.snapshot, "queueUnavailableReason": ""}),
                           result({"snapshot": {"compiledAt": "at"}})):
            with self.subTest(validation=validation.data):
                self.commands.validation_result = validation
                self.assert_failed(self.pull(), "validation")
                self.assertEqual(tree_bytes(self.current), old)
                self.assert_temps_removed()

    def test_pull_accepts_null_unavailable_reason(self):
        self.commands.validation_result = result({"snapshot": self.snapshot,
                                                  "queueUnavailableReason": None})
        self.assertEqual(self.pull()["state"], "pulled")

    def test_member_policy_rejects_names_counts_and_links_before_extraction(self):
        old = self.old_copy()
        invalid_names = ["/" + JOURNAL, "C:/" + JOURNAL, "C:" + JOURNAL,
                         "../" + JOURNAL, "./" + JOURNAL,
                         "nested/../journal.jsonl", JOURNAL.replace("/journal", "/./journal"),
                         JOURNAL.replace("a" * 64, "c" * 64),
                         JOURNAL.replace("/", "\\")]
        cases = []
        for name in invalid_names:
            cases.append([(tarfile.TarInfo(name), b""), (tarfile.TarInfo(ARTIFACT), b"")])
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE):
            member = tarfile.TarInfo(JOURNAL)
            member.type = kind
            member.linkname = "outside"
            cases.append([(member, b""), (tarfile.TarInfo(ARTIFACT), b"")])
        cases.extend([[(tarfile.TarInfo(JOURNAL), b"")],
                      [(tarfile.TarInfo(name), b"") for name in (JOURNAL, ARTIFACT, "extra")],
                      [(tarfile.TarInfo(JOURNAL), b""), (tarfile.TarInfo(JOURNAL), b"")]])
        for members in cases:
            with self.subTest(names=[(member.name, member.type) for member, _ in members]):
                self.gh.archive = archive_bytes(members=members)
                with mock.patch.object(tarfile.TarFile, "extractall") as extract:
                    self.assert_failed(self.pull(), "members")
                extract.assert_not_called()
                self.assertEqual(tree_bytes(self.current), old)
                self.assert_temps_removed()

    def test_step0_absent_current_restores_prev_before_download(self):
        old = self.old_copy(self.prev)
        self.gh.download_result = result(ok=False)
        self.assert_failed(self.pull(), "download")
        self.assertEqual(tree_bytes(self.current), old)
        self.assertFalse(self.prev.exists())

    def test_step0_present_current_deletes_prev_before_download(self):
        old = self.old_copy()
        self.old_copy(self.prev, "older")
        self.gh.download_result = result(ok=False)
        self.assert_failed(self.pull(), "download")
        self.assertEqual(tree_bytes(self.current), old)
        self.assertFalse(self.prev.exists())

    def test_step0_absent_prev_changes_nothing(self):
        for has_current in (False, True):
            with self.subTest(has_current=has_current):
                old = self.old_copy() if has_current else None
                warnings = []
                self.dropbox._recover(self.current, self.prev, warnings)
                self.assertEqual(self.current.exists(), has_current)
                if old is not None:
                    self.assertEqual(tree_bytes(self.current), old)
                self.assertEqual(warnings, [])

    def test_step6_first_install_renames_staging_to_current(self):
        self.assertEqual(self.pull()["state"], "pulled")
        self.assertEqual(tree_bytes(self.current), self.files)
        self.assertFalse(self.prev.exists())
        self.assert_temps_removed()

    def test_step6_existing_current_steps_aside_then_promotes(self):
        self.old_copy()
        renames = []
        rename = Path.rename

        def record(source, destination):
            renames.append((source, Path(destination)))
            return rename(source, destination)

        with mock.patch.object(Path, "rename", record):
            self.assertEqual(self.pull()["state"], "pulled")
        self.assertEqual(renames[0], (self.current, self.prev))
        self.assertEqual(renames[1], (self.commands.staging_paths[0], self.current))
        self.assertEqual(tree_bytes(self.current), self.files)
        self.assertFalse(self.prev.exists())

    def test_step6_present_prev_refuses_before_any_rename(self):
        for has_current in (False, True):
            with self.subTest(has_current=has_current):
                if has_current:
                    old = self.old_copy()
                if not self.prev.exists():
                    self.old_copy(self.prev)
                staging = self.root / "staging"
                staging.mkdir(exist_ok=True)
                with mock.patch.object(Path, "rename") as rename:
                    with self.assertRaisesRegex((OSError, ValueError), "prev"):
                        self.dropbox._promote(staging, self.current, self.prev, [])
                rename.assert_not_called()
                self.assertEqual(self.current.exists(), has_current)
                if has_current:
                    self.assertEqual(tree_bytes(self.current), old)

    def test_second_rename_failure_restores_current(self):
        old = self.old_copy()
        rename = Path.rename

        def fail_staging(source, destination):
            if source not in (self.current, self.prev):
                raise OSError("second rename failed")
            return rename(source, destination)

        with mock.patch.object(Path, "rename", fail_staging):
            self.assert_failed(self.pull(), "promotion")
        self.assertEqual(tree_bytes(self.current), old)
        self.assertFalse(self.prev.exists())
        self.assert_temps_removed()

    def test_undeletable_prev_reports_and_continues_until_promotion_refuses(self):
        old = self.old_copy()
        older = self.old_copy(self.prev, "older")
        rmtree = self.dropbox.shutil.rmtree

        def fail_prev(path, *args, **kwargs):
            if Path(path) == self.prev:
                raise PermissionError("prev is busy")
            return rmtree(path, *args, **kwargs)

        with mock.patch.object(self.dropbox.shutil, "rmtree", fail_prev), \
                mock.patch.object(Path, "rename") as rename:
            receipt = self.pull()
        self.assert_failed(receipt, "promotion")
        self.assertIn("prev is busy", " ".join(receipt["warnings"]))
        self.assertEqual(self.events, ["release", "download", "validation"])
        rename.assert_not_called()
        self.assertEqual(tree_bytes(self.current), old)
        self.assertEqual(tree_bytes(self.prev), older)
        self.assert_temps_removed()

    def test_failed_postpromotion_cleanup_is_recovered_next_pull(self):
        self.old_copy()
        rmtree = self.dropbox.shutil.rmtree

        def fail_prev(path, *args, **kwargs):
            if Path(path) == self.prev:
                raise PermissionError("cleanup busy")
            return rmtree(path, *args, **kwargs)

        with mock.patch.object(self.dropbox.shutil, "rmtree", fail_prev):
            receipt = self.pull()
        self.assertEqual(receipt["state"], "pulled")
        self.assertTrue(receipt["warnings"])
        self.assertTrue(self.prev.exists())
        self.assertEqual(tree_bytes(self.current), self.files)
        self.assertEqual(self.pull()["state"], "pulled")
        self.assertFalse(self.prev.exists())

    def test_missing_config_names_key_and_runs_no_commands(self):
        for method, config, key in ((self.push, {}, "dropbox_repo"),
                                     (self.pull, {}, "dropbox_repo"),
                                     (self.pull, {"dropbox_repo": REPO}, "dropbox_dir")):
            with self.subTest(key=key, method=method.__name__):
                receipt = method(config)
                self.assertEqual(receipt["state"], "refused")
                self.assertIn(key, receipt["reason"])
                self.assertEqual(self.events, [])


class DropboxCliTest(unittest.TestCase):
    def test_config_keys_validate_repo_and_absolute_directory(self):
        self.assertEqual(herdr_coord._config_value("dropbox_repo", REPO), REPO)
        for repo in ("repo", "a/b/c", "/repo", "owner/", "owner/repo\n", "owner/a b"):
            with self.subTest(repo=repo), self.assertRaisesRegex(ValueError, "dropbox_repo"):
                herdr_coord._config_value("dropbox_repo", repo)
        absolute = str(Path(tempfile.gettempdir()).resolve() / "compile")
        self.assertEqual(herdr_coord._config_value("dropbox_dir", absolute), absolute)
        with self.assertRaisesRegex(ValueError, "dropbox_dir"):
            herdr_coord._config_value("dropbox_dir", "relative/path")

    def test_cli_dispatches_primary_checkout_and_prints_one_receipt(self):
        dropbox = importlib.import_module("dropbox")
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as home:
            primary = Path(home) / "primary"

            def select(args):
                args.resolved_repo = primary

            for action in ("push", "pull"):
                for state in ("pushed" if action == "push" else "pulled", "refused", "failed"):
                    with self.subTest(action=action, state=state):
                        output = io.StringIO()
                        with mock.patch.dict(os.environ, {"HERDR_COORD_HOME": home}), \
                                mock.patch.object(herdr_coord, "_select_state_root", side_effect=select), \
                                mock.patch.object(herdr_coord.lanes, "resolve_context") as lane, \
                                mock.patch.object(registry, "load", return_value={"config": {"dropbox_repo": REPO}}), \
                                mock.patch.object(dropbox, action, return_value={"state": state}) as operation, \
                                mock.patch("sys.stdout", output):
                            code = herdr_coord.main(["dropbox", action, "--repo", str(primary)])
                        self.assertEqual(code, 1 if state in ("refused", "failed") else 0)
                        self.assertEqual(output.getvalue().splitlines(), [json.dumps({"state": state})])
                        operation.assert_called_once_with({"dropbox_repo": REPO}, primary)
                        lane.assert_not_called()

    def test_cli_unset_config_refuses_with_one_json_receipt(self):
        importlib.import_module("dropbox")
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as home:
            for action, config, key in (("push", {}, "dropbox_repo"),
                                         ("pull", {"dropbox_repo": REPO}, "dropbox_dir")):
                output = io.StringIO()
                with mock.patch.dict(os.environ, {"HERDR_COORD_HOME": home, "HERDR_COORD_REPO": home}), \
                        mock.patch.object(registry, "load", return_value={"config": config}), \
                        mock.patch("sys.stdout", output):
                    self.assertEqual(herdr_coord.main(["dropbox", action]), 1)
                receipt = json.loads(output.getvalue())
                self.assertEqual(receipt["state"], "refused")
                self.assertIn(key, receipt["reason"])
