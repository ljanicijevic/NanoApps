"""./start extension build|install|remove, driven with a stub transport over a
temporary directory standing in for the iPod's disk. No device is used."""
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime_compat import ABI
from test_extension_install import hrl1, slot
from wrap_resident_slot import fnv1a32

ROOT = Path(__file__).resolve().parents[1]


def load_start():
    loader = importlib.machinery.SourceFileLoader('nanoapps_start', str(ROOT / 'start'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    # start re-executes itself under the checkout's .venv when there is one and
    # sys.prefix is another interpreter's: make it see its own .venv as running.
    with patch.object(sys, 'prefix', str(ROOT / '.venv')), \
            patch.object(os, 'execv', side_effect=AssertionError('start tried to re-execute')), \
            patch.dict(os.environ):
        loader.exec_module(module)
    return module


start = load_start()


def boot_report(ready=True):
    report = bytearray(512)
    if ready:
        struct.pack_into('<I', report, 0x2c, 0x32505452)
        struct.pack_into('<3I', report, 0x160, ABI, 4, 0x4449534b)
    return bytes(report)


class StubTransport:
    """The parts of the transport cmd_extension uses, recording device calls."""
    mode = 'local'
    darwin = True

    def __init__(self, volume, ready=True):
        self.volume, self.ready, self.calls = volume, ready, []
        self.mac = self

    def peek(self, address, size):
        self.calls.append('peek')
        return boot_report(self.ready)[:size]

    def mount(self):
        self.calls.append('mount')
        return self.volume

    def eject(self):
        self.calls.append('eject')

    def restart(self, expected_version=None):
        self.calls.append('restart')


class ExtensionCommandTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.volume = self.root / 'ipod'
        self.volume.mkdir()
        self.folder = self.volume / 'Library/Extensions'
        self.slot = self.root / 'counter.hbapp'
        self.slot.write_bytes(slot())
        patcher = patch.object(start, 'ensure_device_deps', lambda tr: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.td.cleanup()

    def run_command(self, operation, target, tr=None, no_restart=False):
        tr = tr or StubTransport(self.volume)
        out = io.StringIO()
        args = argparse.Namespace(operation=operation, target=str(target), no_restart=no_restart)
        with contextlib.redirect_stdout(out):
            start.cmd_extension(args, tr)
        return tr, out.getvalue()

    def assert_exits(self, operation, target, tr=None):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stdout(io.StringIO()):
            self.run_command(operation, target, tr)
        self.assertIsInstance(raised.exception.code, str)  # a message, not a status
        return raised.exception.code

    def test_install_copies_the_slot_and_restarts(self):
        tr, out = self.run_command('install', self.slot)
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot())
        self.assertEqual(tr.calls, ['peek', 'mount', 'restart'])
        self.assertIn('Installed /Library/Extensions/counter.hbapp', out)

    def test_install_prints_the_name_with_its_suffix(self):
        plain = self.root / 'noext'
        plain.write_bytes(slot())
        tr, out = self.run_command('install', plain, no_restart=True)
        self.assertIn('Installed /Library/Extensions/noext.hbapp', out)
        self.assertEqual(tr.calls, ['peek', 'mount', 'eject'])

    def test_build_and_install_refuse_files_that_are_not_extensions(self):
        legacy = self.root / 'legacy.hbapp'
        legacy.write_bytes(hrl1() + struct.pack('<I', fnv1a32(hrl1())))
        image = self.root / 'image.hbapp'
        image.write_bytes(hrl1())
        hidden = self.root / '.hidden.hbapp'
        hidden.write_bytes(slot())
        for path in (ROOT / 'README.md', image, legacy, hidden):
            with self.subTest(path=path.name):
                with self.assertRaises(SystemExit) as raised, contextlib.redirect_stdout(io.StringIO()):
                    start._extension_slot(str(path))
                self.assertIsInstance(raised.exception.code, str)
                tr = StubTransport(self.volume)
                self.assert_exits('install', path, tr)
                self.assertEqual(tr.calls, [])
        self.assertEqual(list(self.volume.iterdir()), [])

    def test_ipod_without_the_runtime_is_left_alone(self):
        tr = StubTransport(self.volume, ready=False)
        self.assertIn('NanoApps runtime', self.assert_exits('install', self.slot, tr))
        self.assertEqual(tr.calls, ['peek'])
        tr = StubTransport(self.volume, ready=False)
        self.assert_exits('remove', 'counter', tr)
        self.assertEqual(tr.calls, ['peek'])
        self.assertEqual(list(self.volume.iterdir()), [])

    def test_disk_problems_are_messages_and_the_disk_is_ejected(self):
        cases = {
            'starting is a folder': lambda: (self.folder / 'starting').mkdir(parents=True),
            'Library is a file': lambda: (self.volume / 'Library').write_bytes(b''),
            'Extensions is a file': lambda: (self.volume / 'Library').mkdir() or self.folder.write_bytes(b''),
        }
        import shutil
        for label, make in cases.items():
            for operation, target in (('install', self.slot), ('remove', 'counter')):
                with self.subTest(label=label, operation=operation):
                    for child in self.volume.iterdir():
                        shutil.rmtree(child) if child.is_dir() else child.unlink()
                    make()
                    tr = StubTransport(self.volume)
                    self.assertIn(f'extension {operation} failed', self.assert_exits(operation, target, tr))
                    self.assertEqual(tr.calls, ['peek', 'mount', 'eject'])
                    self.assertFalse((self.folder / 'counter.hbapp').exists())

    def test_remove_deletes_and_restarts(self):
        self.run_command('install', self.slot)
        (self.folder / 'starting').write_bytes(b'')
        tr, out = self.run_command('remove', 'counter')
        self.assertEqual(tr.calls, ['peek', 'mount', 'restart'])
        self.assertIn('Removed /Library/Extensions/counter.hbapp', out)
        self.assertEqual(os.listdir(self.folder), [])

    def test_remove_of_only_the_guard_restarts(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'starting').write_bytes(b'')
        tr, out = self.run_command('remove', 'counter')
        self.assertEqual(tr.calls, ['peek', 'mount', 'restart'])
        self.assertIn('was not installed', out)

    def test_remove_with_nothing_to_remove_does_not_restart(self):
        tr, out = self.run_command('remove', 'counter')
        self.assertEqual(tr.calls, ['peek', 'mount', 'eject'])
        self.assertIn('was not installed', out)
        self.assertIn('not restarted', out)

    def test_remove_refuses_bad_names_before_touching_the_ipod(self):
        for name in ('', '../counter', '.hidden', 'x' * 42):
            with self.subTest(name=name):
                tr = StubTransport(self.volume)
                self.assert_exits('remove', name, tr)
                self.assertEqual(tr.calls, [])


if __name__ == '__main__':
    unittest.main()
