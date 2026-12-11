"""Installing and removing resident extensions on a stand-in for the iPod's disk."""
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import app_install as app
from wrap_resident_slot import wrap_slot


def slot(marker=0):
    """A minimal valid slot: an HRL1 image of one word and no relocations."""
    hrl1 = struct.pack('<6I', 0x314C5248, 0, 4, 4, 0, 4) + struct.pack('<I', marker)
    return wrap_slot(hrl1, version=1)


class ExtensionInstallTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.volume = self.root / 'ipod'
        self.volume.mkdir()
        self.folder = self.volume / 'Library/Extensions'
        self.build = self.root / 'build'
        self.build.mkdir()

    def tearDown(self):
        self.td.cleanup()

    def built(self, name='counter.hbapp', marker=0):
        path = self.build / name
        path.write_bytes(slot(marker))
        return path

    def files(self):
        return sorted(p.name for p in self.folder.iterdir())

    def test_install_creates_the_folder_and_publishes_the_slot(self):
        names = app.install_extension(self.built(), self.volume)
        self.assertEqual(names, ['counter.hbapp'])
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot())
        self.assertEqual(self.files(), ['counter.hbapp'])  # no temporary file left

    def test_install_replaces_the_same_name_and_keeps_the_others(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').write_bytes(slot(1))
        (self.folder / 'airpods.hbapp').write_bytes(slot(2))
        (self.folder / 'disabled').write_bytes(b'')
        app.install_extension(self.built(marker=3), self.volume)
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot(3))
        self.assertEqual((self.folder / 'airpods.hbapp').read_bytes(), slot(2))
        # The user's off switch is theirs to remove.
        self.assertTrue((self.folder / 'disabled').exists())

    def test_install_and_remove_clear_the_guard_file(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'starting').write_bytes(b'')
        app.install_extension(self.built(), self.volume)
        self.assertFalse((self.folder / 'starting').exists())
        (self.folder / 'starting').write_bytes(b'')
        self.assertTrue(app.remove_extension(self.volume, 'counter'))
        self.assertFalse((self.folder / 'starting').exists())
        # Removing a missing extension still clears a guard left by a failed boot.
        (self.folder / 'starting').write_bytes(b'')
        self.assertFalse(app.remove_extension(self.volume, 'counter.hbapp'))
        self.assertFalse((self.folder / 'starting').exists())

    def test_install_takes_an_explicit_name(self):
        app.install_extension(self.built(), self.volume, name='renamed')
        self.assertEqual(self.files(), ['renamed.hbapp'])

    def test_invalid_slot_changes_nothing(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').write_bytes(slot(1))
        (self.folder / 'starting').write_bytes(b'')
        bad = bytearray(slot(2))
        bad[24] ^= 1
        (self.build / 'counter.hbapp').write_bytes(bad)
        with self.assertRaises(ValueError):
            app.install_extension(self.build / 'counter.hbapp', self.volume)
        (self.build / 'counter.hbapp').write_bytes(slot(2)[:-20] + slot(2)[-4:])
        with self.assertRaises(ValueError):
            app.install_extension(self.build / 'counter.hbapp', self.volume)
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot(1))
        self.assertEqual(self.files(), ['counter.hbapp', 'starting'])

    def test_interrupted_copy_keeps_the_previous_file(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').write_bytes(slot(1))
        with patch.object(os, 'replace', side_effect=OSError('injected')), self.assertRaises(OSError):
            app.install_extension(self.built(marker=2), self.volume)
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot(1))
        self.assertEqual(self.files(), ['counter.hbapp'])

    def test_names_the_resident_would_not_load_are_rejected(self):
        for name in ('.hbapp', '.hidden', 'a/b', '../counter', 'x' * 42, 'sp ace'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                app.install_extension(self.built(), self.volume, name=name)
        app.install_extension(self.built(), self.volume, name='x' * 41)  # 47 with '.hbapp'
        with self.assertRaises(ValueError):
            app.remove_extension(self.volume, '../Library')
        self.assertEqual(self.files(), ['x' * 41 + '.hbapp'])

    def test_symlinked_target_is_refused(self):
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        (self.volume / 'Library').mkdir()
        self.folder.symlink_to(elsewhere)
        with self.assertRaises(ValueError):
            app.install_extension(self.built(), self.volume)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_installed_extensions_lists_in_load_order(self):
        self.folder.mkdir(parents=True)
        for name in ('b.hbapp', 'B.hbapp.tmp', 'a_2.hbapp', '.nanoapps-x.hbapp', 'disabled', 'starting'):
            (self.folder / name).write_bytes(b'')
        (self.folder / 'dir.hbapp').mkdir()
        expected = sorted(['b.hbapp', 'a_2.hbapp'], key=str.encode)
        self.assertEqual(app.installed_extensions(self.volume), expected)
        self.assertEqual(app.installed_extensions(self.root / 'empty'), [])


if __name__ == '__main__':
    unittest.main()
