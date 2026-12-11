"""Build and run the host test of the resident's extension loader logic (tools/test_ext_registry.c)."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / 'system/silver_resident'
SANITIZE = ['-fsanitize=address,undefined', '-fno-sanitize-recover=undefined', '-fno-omit-frame-pointer']


def sanitizers_work():
    """Whether the host compiler can build and run a trivial program with SANITIZE."""
    with tempfile.TemporaryDirectory(prefix='ext-registry-probe-') as td:
        src = Path(td) / 'probe.c'
        exe = Path(td) / 'probe'
        src.write_text('int main(void) { return 0; }\n')
        built = subprocess.run(['cc', *SANITIZE, str(src), '-o', str(exe)], capture_output=True)
        return built.returncode == 0 and subprocess.run([str(exe)], capture_output=True).returncode == 0


@unittest.skipUnless(shutil.which('cc'), 'needs a host C compiler')
class ExtRegistryTests(unittest.TestCase):
    def build_and_run(self, extra):
        with tempfile.TemporaryDirectory(prefix='ext-registry-') as td:
            exe = Path(td) / 'test_ext_registry'
            build = subprocess.run([
                'cc', '-std=c99', '-Wall', '-Wextra', '-Werror', '-O1', '-g', *extra,
                f'-I{RES}', f'-I{ROOT / "sdk"}',
                str(ROOT / 'tools/test_ext_registry.c'), str(RES / 'ext_registry.c'), '-o', str(exe),
            ], capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr)
            result = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_registry_logic(self):
        self.build_and_run([])

    def test_registry_logic_sanitized(self):
        # Skip only when the toolchain has no sanitizer runtime; a compile error in the test
        # or the code under test still fails.
        if not sanitizers_work():
            self.skipTest('the host compiler cannot build with ' + ' '.join(SANITIZE))
        self.build_and_run(SANITIZE)


if __name__ == '__main__':
    unittest.main()
