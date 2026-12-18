from pathlib import Path
import subprocess
import sys
import unittest


class PortableImportTests(unittest.TestCase):
    def test_every_script_imports_on_current_platform(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        code = '''import importlib
from pathlib import Path
import sys

scripts = Path(sys.argv[1])
modules = sorted(path.stem for path in scripts.glob("*.py"))
assert modules, "no scripts found"
sys.path.insert(0, str(scripts))
for name in modules:
    importlib.import_module(name)
'''
        result = subprocess.run([sys.executable, "-c", code, str(scripts)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_every_script_imports_without_windows_apis(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        code = '''import ctypes
import importlib
from pathlib import Path
import subprocess
import sys
import types

scripts = Path(sys.argv[1])
modules = sorted(path.stem for path in scripts.glob("*.py"))
assert modules, "no scripts found"
sys.path.insert(0, str(scripts))
windows_host = sys.platform == "win32"
sys.platform = "darwin"
sys.modules["msvcrt"] = None
def forbidden(*args, **kwargs):
    raise AssertionError("ctypes.WinDLL called on POSIX")
ctypes.WinDLL = forbidden
try:
    import fcntl
except ImportError:
    if not windows_host:
        raise
    fcntl = types.ModuleType("fcntl")
    fcntl.LOCK_EX, fcntl.LOCK_NB, fcntl.LOCK_UN = 2, 4, 8
    fcntl.flock = forbidden
    sys.modules["fcntl"] = fcntl
for name in modules:
    importlib.import_module(name)
'''
        result = subprocess.run([sys.executable, "-c", code, str(scripts)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
