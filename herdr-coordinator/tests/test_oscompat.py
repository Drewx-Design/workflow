from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import calendar
import importlib
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock


class PlatformHelperTests(unittest.TestCase):
    def setUp(self):
        self.compat = importlib.import_module("oscompat")
        self.home = Path(tempfile.gettempdir()) / "portable-home"

    def test_windows_state_base_and_fallback(self):
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.home / "local")}, clear=True), \
                mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.compat.default_state_base(), self.home / "local")
            os.environ.pop("LOCALAPPDATA")
            self.assertEqual(self.compat.default_state_base(), self.home / "AppData" / "Local")
            os.environ["LOCALAPPDATA"] = ""
            self.assertEqual(self.compat.default_state_base(), self.home / "AppData" / "Local")

    def test_macos_state_base(self):
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": "ignored", "XDG_STATE_HOME": "ignored"}, clear=True), \
                mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.compat.default_state_base(), self.home / "AppData" / "Local")

    def test_linux_state_base_and_fallback(self):
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.home / "xdg"), "LOCALAPPDATA": "ignored"}, clear=True), \
                mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.compat.default_state_base(), self.home / "xdg")
            os.environ.pop("XDG_STATE_HOME")
            self.assertEqual(self.compat.default_state_base(), self.home / ".local" / "state")
            os.environ["XDG_STATE_HOME"] = ""
            self.assertEqual(self.compat.default_state_base(), self.home / ".local" / "state")

    def test_posix_identity_validates_pid_without_probing(self):
        with mock.patch.object(self.compat.os, "kill") as kill:
            for pid in (None, True, "1", 0, -1, 1.5):
                with self.subTest(pid=pid):
                    self.assertIsNone(self.compat.process_identity(pid))
            kill.assert_not_called()

    def test_posix_identity_permission_denied_still_queries_ps_in_c_locale(self):
        output = subprocess.CompletedProcess([], 0, "Ss  Wed Nov 18 12:34:56 2026\n", "")
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(self.compat.os, "kill", side_effect=PermissionError) as kill, \
                mock.patch.object(self.compat.subprocess, "run", return_value=output) as run:
            expected = calendar.timegm(time.strptime("Wed Nov 18 12:34:56 2026", "%a %b %d %H:%M:%S %Y"))
            self.assertEqual(self.compat.process_identity(123), {"pid": 123, "created": expected})
            kill.assert_called_once_with(123, 0)
            self.assertEqual(run.call_args.args[0], ["/bin/ps", "-o", "stat=", "-o", "lstart=", "-p", "123"])
            kwargs = run.call_args.kwargs
            self.assertTrue(kwargs["capture_output"])
            self.assertTrue(kwargs["text"])
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertEqual(kwargs["env"]["LANG"], "C")
            self.assertGreater(kwargs["timeout"], 0)
            self.assertLessEqual(kwargs["timeout"], 5)

    def test_posix_identity_gone_process_does_not_run_ps(self):
        with mock.patch.object(self.compat.os, "kill", side_effect=ProcessLookupError), \
                mock.patch.object(self.compat.subprocess, "run") as run:
            self.assertIsNone(self.compat.process_identity(123))
            run.assert_not_called()

    def test_posix_identity_zombie_ps_is_not_live(self):
        for code, output in ((0, "Z  Wed Nov 18 12:34:56 2026"),
                             (0, "Z+ Wed Nov 18 12:34:56 2026")):
            with self.subTest(code=code, output=output), \
                    mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(self.compat.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], code, output, "")):
                self.assertIsNone(self.compat.process_identity(123))

    def test_darwin_ps_uses_absolute_path_and_utc_for_any_caller_timezone(self):
        output = subprocess.CompletedProcess([], 0, "Ss  Wed Nov 18 12:34:56 2026\n", "")
        expected = calendar.timegm(time.strptime("Wed Nov 18 12:34:56 2026", "%a %b %d %H:%M:%S %Y"))
        for timezone in ("UTC", "America/New_York"):
            with self.subTest(timezone=timezone), mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.dict(os.environ, {"TZ": timezone}), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(self.compat.subprocess, "run", return_value=output) as run:
                self.assertEqual(self.compat.process_identity(123), {"pid": 123, "created": expected})
                kwargs = run.call_args.kwargs
                self.assertEqual(kwargs["env"].get("TZ"), "UTC0")
                self.assertEqual(kwargs["env"]["LC_ALL"], "C")
                self.assertEqual(kwargs["env"]["LANG"], "C")
                self.assertEqual(run.call_args.args[0][0], "/bin/ps")

    def test_darwin_failed_ps_returns_none_only_after_process_is_gone(self):
        for code, output in ((1, ""), (0, " \n"), (1, "Ss Wed Nov 18 12:34:56 2026")):
            with self.subTest(code=code, output=output), mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(self.compat.os, "kill", side_effect=[None, ProcessLookupError]) as kill, \
                    mock.patch.object(self.compat.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], code, output, "")):
                self.assertIsNone(self.compat.process_identity(123))
                self.assertEqual(kill.call_args_list, [mock.call(123, 0)] * 2)

    def test_darwin_failed_ps_raises_oserror_when_process_is_not_known_gone(self):
        for code, output in ((1, ""), (0, " \n"), (1, "Ss Wed Nov 18 12:34:56 2026")):
            for second_probe in (None, PermissionError("signal denied"), OSError("probe unreadable")):
                with self.subTest(code=code, output=output, second_probe=second_probe), \
                        mock.patch.object(sys, "platform", "darwin"), \
                        mock.patch.object(self.compat.os, "kill", side_effect=[None, second_probe]) as kill, \
                        mock.patch.object(self.compat.subprocess, "run",
                                          return_value=subprocess.CompletedProcess([], code, output, "")):
                    with self.assertRaises(OSError):
                        self.compat.process_identity(123)
                    self.assertEqual(kill.call_args_list, [mock.call(123, 0)] * 2)

    def test_claim_owner_alive_preserves_owner_when_darwin_ps_fails(self):
        import lanes
        import start

        owner = {"pid": 123, "created": 456}
        for code, output in ((1, ""), (0, " \n")):
            with self.subTest(code=code, output=output), mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(self.compat.os, "kill") as kill, \
                    mock.patch.object(self.compat.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], code, output, "")):
                self.assertTrue(lanes.claim_owner_alive(owner))
                self.assertEqual(kill.call_args_list, [mock.call(123, 0)] * 2)

    def test_posix_identity_unreadable_ps_raises_oserror(self):
        for error in (FileNotFoundError("ps missing"), subprocess.TimeoutExpired("ps", 5)):
            with self.subTest(error=error), mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(self.compat.subprocess, "run", side_effect=error):
                with self.assertRaises(OSError):
                    self.compat.process_identity(123)

    def test_posix_identity_malformed_ps_raises_oserror(self):
        for output in ("Ss", "Ss not a start time"):
            with self.subTest(output=output), mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(self.compat.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 0, output, "")):
                with self.assertRaises(OSError):
                    self.compat.process_identity(123)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc process identity")
    def test_linux_identity_is_stable_across_50_calls_without_ps(self):
        with mock.patch.object(self.compat.subprocess, "run", side_effect=AssertionError("Linux must not use ps")):
            owner = self.compat.process_identity(os.getpid())
            self.assertEqual(owner["pid"], os.getpid())
            self.assertIs(type(owner["created"]), int)
            for _ in range(50):
                self.assertEqual(self.compat.process_identity(os.getpid()), owner)

    def test_linux_stat_uses_last_parenthesis_and_start_ticks(self):
        stat = "123 (worker ) ( with spaces) R 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654 20\n"
        with mock.patch.object(sys, "platform", "linux2"), \
                mock.patch.object(self.compat.os, "kill", side_effect=PermissionError) as kill, \
                mock.patch.object(Path, "read_text", autospec=True, return_value=stat) as read, \
                mock.patch.object(self.compat.subprocess, "run", side_effect=AssertionError("Linux must not use ps")):
            self.assertEqual(self.compat.process_identity(123), {"pid": 123, "created": 987654})
            kill.assert_called_once_with(123, 0)
            read.assert_called_once_with(Path("/proc/123/stat"), encoding="utf-8")

    def test_linux_zombie_or_dead_stat_is_not_live(self):
        for state in ("Z", "X"):
            stat = f"123 (worker ) ( with spaces) {state} 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654\n"
            with self.subTest(state=state), mock.patch.object(sys, "platform", "linux"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(Path, "read_text", return_value=stat), \
                    mock.patch.object(self.compat.subprocess, "run", side_effect=AssertionError("Linux must not use ps")):
                self.assertIsNone(self.compat.process_identity(123))

    def test_linux_stat_disappearing_after_probe_is_not_live(self):
        for error in (FileNotFoundError("stat gone"), ProcessLookupError("process gone")):
            with self.subTest(error=error), mock.patch.object(sys, "platform", "linux"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(Path, "read_text", side_effect=error), \
                    mock.patch.object(self.compat.subprocess, "run", side_effect=AssertionError("Linux must not use ps")):
                self.assertIsNone(self.compat.process_identity(123))

    def test_linux_unreadable_stat_raises_oserror(self):
        for error in (PermissionError("stat denied"), OSError("stat unreadable"),
                      UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid stat")):
            with self.subTest(error=error), mock.patch.object(sys, "platform", "linux"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(Path, "read_text", side_effect=error), \
                    mock.patch.object(self.compat.subprocess, "run", side_effect=AssertionError("Linux must not use ps")):
                with self.assertRaises(OSError):
                    self.compat.process_identity(123)

    def test_linux_malformed_stat_raises_oserror(self):
        for stat in ("", "123 worker R", "123 (worker) R",
                     "123 (worker) R 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 invalid"):
            with self.subTest(stat=stat), mock.patch.object(sys, "platform", "linux"), \
                    mock.patch.object(self.compat.os, "kill"), \
                    mock.patch.object(Path, "read_text", return_value=stat), \
                    mock.patch.object(self.compat.subprocess, "run", side_effect=AssertionError("Linux must not use ps")):
                with self.assertRaises(OSError):
                    self.compat.process_identity(123)


@unittest.skipIf(sys.platform == "win32", "POSIX flock, process identity, and session launch")
class PosixConsumerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_COORD_HOME": str(self.home)}))

    def test_watcher_lock_contends_between_opens_and_releases(self):
        import watch
        with watch.watcher_lock() as acquired:
            self.assertTrue(acquired)
            self.assertTrue(watch.lock_held())
        self.assertFalse(watch.lock_held())

    def test_registry_lock_times_out_while_another_handle_holds_it(self):
        import fcntl
        import registry
        with (self.home / "registry.lock").open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(TimeoutError, "registry lock"):
                with registry.locked(timeout=0.02):
                    self.fail("contended lock acquired")
        with registry.locked(timeout=0.02):
            pass

    def test_process_identity_is_live_and_stable(self):
        import start
        owner = start._process_identity(os.getpid())
        self.assertEqual(owner["pid"], os.getpid())
        self.assertIs(type(owner["created"]), int)
        self.assertGreater(owner["created"], 0)
        self.assertEqual(start._process_identity(os.getpid()), owner)

    def test_process_identity_of_exited_child_is_none(self):
        import start
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            child.wait(timeout=10)
            self.assertIsNone(start._process_identity(child.pid))

    def test_launch_starts_a_new_session_with_existing_stream_options(self):
        import watch
        with mock.patch.object(watch.subprocess, "Popen", return_value=mock.Mock(pid=123)) as popen:
            self.assertEqual(watch.launch(), {"state": "launched", "pid": 123})
            self.assertEqual(popen.call_args.args[0],
                             [sys.executable, str(Path(watch.__file__).resolve()), "run"])
            kwargs = popen.call_args.kwargs
            self.assertTrue(kwargs["start_new_session"])
            self.assertNotIn("creationflags", kwargs)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(kwargs["stdout"], kwargs["stderr"])
            self.assertTrue(kwargs["close_fds"])
        with mock.patch.object(watch.subprocess, "Popen", side_effect=OSError("launch refused")):
            self.assertEqual(watch.launch()["state"], "launch_failed")
        with watch.watcher_lock(), mock.patch.object(watch.subprocess, "Popen") as popen:
            self.assertEqual(watch.launch()["state"], "already_running")
            popen.assert_not_called()

    def test_shared_reader_keeps_snapshot_across_replace_and_unlink(self):
        import registry
        path = self.home / "shared.txt"
        replacement = self.home / "replacement.txt"
        path.write_text("before", encoding="utf-8")
        replacement.write_text("after", encoding="utf-8")
        with registry._open_shared(path) as reader:
            os.replace(replacement, path)
            self.assertEqual(path.read_text(encoding="utf-8"), "after")
            path.unlink()
            self.assertEqual(reader.read(), "before")


if __name__ == "__main__":
    unittest.main()
