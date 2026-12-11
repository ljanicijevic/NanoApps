"""Installing and removing resident extensions on a stand-in for the iPod's disk."""
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch

import app_install as app
from wrap_resident_slot import fnv1a32, wrap_slot

ROOT = Path(__file__).resolve().parents[1]


def hrl1(marker=0):
    """A minimal HRL1 image of one word and no relocations."""
    return struct.pack('<6I', 0x314C5248, 0, 4, 4, 0, 4) + struct.pack('<I', marker)


def slot(marker=0):
    return wrap_slot(hrl1(marker), version=1)


class ExtensionTestCase(unittest.TestCase):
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

    def files(self, folder=None):
        return sorted(p.name for p in (folder or self.folder).iterdir())

    def tree(self):
        return {str(p.relative_to(self.root)): p.read_bytes() if p.is_file() else None
                for p in sorted(self.root.rglob('*'))}


class ContractTests(unittest.TestCase):
    def test_constants_come_from_the_header(self):
        header = (ROOT / 'sdk/hb_extension.h').read_text()
        self.assertIn('#define HB_EXTENSION_DIR         "/%s"' % app.EXTENSION_DIR, header)
        self.assertIn('#define HB_EXTENSION_GUARD_PATH  "/%s/%s"' % (app.EXTENSION_DIR, app.EXTENSION_GUARD), header)
        self.assertIn('#define HB_EXTENSION_OFF_PATH    "/%s/%s"' % (app.EXTENSION_DIR, app.EXTENSION_OFF), header)
        self.assertIn('#define HB_EXTENSION_MAX         %du' % app.EXTENSION_MAX, header)
        self.assertIn('#define HB_EXTENSION_NAME_MAX    %du' % app.EXTENSION_NAME_MAX, header)

    def test_name_rule_matches_the_contract(self):
        loaded = ['a.hbapp', 'my.ext.hbapp', 'Counter.HBAPP', 'x.hbapp.hbapp', 'my_ext-2.hbapp',
                  'starting.hbapp', 'x' * 41 + '.hbapp']
        ignored = ['.hbapp', '.hidden.hbapp', 'counter', 'counter.hbapp.tmp', 'starting',
                   'disabled', 'x' * 42 + '.hbapp', 'sp ace.hbapp', 'café.hbapp', 'a+b.hbapp',
                   'a/b.hbapp', 'a\\b.hbapp', 'nul\0.hbapp', 'nl\n.hbapp', 'a.hbapp\n', '']
        for name in loaded:
            with self.subTest(name=name):
                self.assertTrue(app.is_extension_name(name))
                self.assertEqual(app.extension_filename(name), name)
        for name in ignored:
            with self.subTest(name=name):
                self.assertFalse(app.is_extension_name(name))
        self.assertEqual(app.extension_filename('counter'), 'counter.hbapp')
        self.assertEqual(app.extension_filename('my.ext'), 'my.ext.hbapp')
        for name in ('', '.hbapp', '.hidden', 'a/b', '../counter', '..', '.', 'x' * 42, 'nul\0',
                     'café', 'sp ace'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                app.extension_filename(name)

    def test_slot_check_refuses_what_the_resident_would_skip(self):
        app.validate_extension_slot(slot())
        legacy = hrl1() + struct.pack('<I', fnv1a32(hrl1()))
        flipped = bytearray(slot())
        flipped[24] ^= 1
        readme = (ROOT / 'README.md').read_bytes()
        for data in (legacy, bytes(flipped), hrl1(), readme, b''):
            with self.assertRaises(ValueError):
                app.validate_extension_slot(data)


class InstallTests(ExtensionTestCase):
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
        # The off file is the user's own switch.
        self.assertTrue((self.folder / 'disabled').exists())

    def test_install_takes_the_slot_name_and_refuses_one_the_resident_ignores(self):
        app.install_extension(self.built('noext'), self.volume)
        self.assertEqual(self.files(), ['noext.hbapp'])
        for name in ('café.hbapp', 'sp ace.hbapp', '.hidden.hbapp'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                app.install_extension(self.built(name), self.volume)
        self.assertEqual(self.files(), ['noext.hbapp'])

    def test_install_clears_the_guard_file(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'starting').write_bytes(b'')
        app.install_extension(self.built(), self.volume)
        self.assertFalse((self.folder / 'starting').exists())

    def test_invalid_slots_change_nothing(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').write_bytes(slot(1))
        (self.folder / 'starting').write_bytes(b'')
        before = self.tree()
        flipped = bytearray(slot(2))
        flipped[24] ^= 1
        legacy = hrl1(2) + struct.pack('<I', fnv1a32(hrl1(2)))
        for data in (bytes(flipped), legacy, hrl1(2), b'not a slot'):
            (self.build / 'counter.hbapp').write_bytes(data)
            before[str((self.build / 'counter.hbapp').relative_to(self.root))] = data
            with self.subTest(data=data[:8]), self.assertRaises(ValueError):
                app.install_extension(self.build / 'counter.hbapp', self.volume)
            self.assertEqual(self.tree(), before)

    def test_bad_readback_keeps_the_previous_file_and_the_guard(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').write_bytes(slot(1))
        (self.folder / 'starting').write_bytes(b'')
        real = Path.read_bytes
        def corrupt(path):
            data = real(path)
            return data[:-1] + b'?' if path.name == 'counter.hbapp.tmp' else data
        with patch.object(Path, 'read_bytes', corrupt), self.assertRaises(OSError):
            app.install_extension(self.built(marker=2), self.volume)
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot(1))
        self.assertEqual(self.files(), ['counter.hbapp', 'starting'])

    def test_interrupted_rename_keeps_the_previous_file(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').write_bytes(slot(1))
        with patch.object(os, 'replace', side_effect=OSError('injected')), self.assertRaises(OSError):
            app.install_extension(self.built(marker=2), self.volume)
        self.assertEqual((self.folder / 'counter.hbapp').read_bytes(), slot(1))
        self.assertEqual(self.files(), ['counter.hbapp'])

    def test_temporary_file_has_a_fixed_name_the_resident_ignores(self):
        self.folder.mkdir(parents=True)
        # Left behind by a killed run.
        (self.folder / 'counter.hbapp.tmp').write_bytes(b'partial')
        self.assertEqual(app.installed_extensions(self.volume), [])
        app.install_extension(self.built(), self.volume)
        self.assertEqual(self.files(), ['counter.hbapp'])

    def test_wrong_kinds_of_file_are_refused_before_writing(self):
        cases = {
            'Library is a file': lambda: (self.volume / 'Library').write_bytes(b''),
            'Extensions is a file': lambda: (self.volume / 'Library').mkdir() or self.folder.write_bytes(b''),
            'starting is a folder': lambda: (self.folder / 'starting').mkdir(parents=True),
            'target is a folder': lambda: (self.folder / 'counter.hbapp').mkdir(parents=True),
            'temporary is a folder': lambda: (self.folder / 'counter.hbapp.tmp').mkdir(parents=True),
        }
        for label, make in cases.items():
            with self.subTest(label):
                for child in self.volume.iterdir():
                    shutil.rmtree(child) if child.is_dir() else child.unlink()
                make()
                built = self.built()
                before = self.tree()
                with self.assertRaises(ValueError):
                    app.install_extension(built, self.volume)
                with self.assertRaises(ValueError):
                    app.remove_extension(self.volume, 'counter')
                self.assertEqual(self.tree(), before)


class RemoveTests(ExtensionTestCase):
    def test_remove_deletes_the_file_and_the_guard(self):
        app.install_extension(self.built(), self.volume)
        app.install_extension(self.built('other.hbapp'), self.volume)
        (self.folder / 'starting').write_bytes(b'')
        (self.folder / 'disabled').write_bytes(b'')
        self.assertEqual(app.remove_extension(self.volume, 'counter'), (True, True))
        self.assertEqual(self.files(), ['disabled', 'other.hbapp'])

    def test_remove_of_a_missing_extension_still_clears_the_guard(self):
        self.folder.mkdir(parents=True)
        (self.folder / 'starting').write_bytes(b'')
        self.assertEqual(app.remove_extension(self.volume, 'counter.hbapp'), (False, True))
        self.assertEqual(app.remove_extension(self.volume, 'counter.hbapp'), (False, False))
        self.assertEqual(app.remove_extension(self.root / 'empty', 'counter'), (False, False))

    def test_remove_takes_any_name_the_resident_loads(self):
        self.folder.mkdir(parents=True)
        for name in ('my.ext.hbapp', 'Upper.HBAPP', 'my_ext-2.hbapp'):
            (self.folder / name).write_bytes(slot())
        self.assertEqual(app.installed_extensions(self.volume), ['Upper.HBAPP', 'my.ext.hbapp', 'my_ext-2.hbapp'])
        for name in ('my.ext', 'Upper.HBAPP', 'my_ext-2.hbapp'):
            self.assertEqual(app.remove_extension(self.volume, name), (True, False))
        self.assertEqual(self.files(), [])

    def test_remove_refuses_names_outside_the_folder(self):
        outside = self.volume / 'Library/counter.hbapp'
        outside.parent.mkdir()
        outside.write_bytes(slot())
        for name in ('../counter', '../counter.hbapp', '/Library/counter', '', '.hbapp', '..'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                app.remove_extension(self.volume, name)
        self.assertTrue(outside.exists())


class SymlinkTests(ExtensionTestCase):
    def elsewhere(self):
        target = self.root / 'elsewhere'
        (target / 'Extensions').mkdir(parents=True)
        for name in ('counter.hbapp', 'starting'):
            (target / 'Extensions' / name).write_bytes(b'keep')
        return target

    def check_refused(self, target):
        built = self.built()
        before = self.tree()
        with self.assertRaises(ValueError):
            app.install_extension(built, self.volume)
        with self.assertRaises(ValueError):
            app.remove_extension(self.volume, 'counter')
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.files(target / 'Extensions'), ['counter.hbapp', 'starting'])

    def test_symlinked_library_is_refused(self):
        target = self.elsewhere()
        (self.volume / 'Library').symlink_to(target)
        self.check_refused(target)

    def test_symlinked_extensions_folder_is_refused(self):
        target = self.elsewhere()
        (self.volume / 'Library').mkdir()
        self.folder.symlink_to(target / 'Extensions')
        self.check_refused(target)
        self.assertEqual(app.installed_extensions(self.volume), [])

    def test_symlinked_extension_file_is_refused(self):
        target = self.elsewhere()
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp').symlink_to(target / 'Extensions/counter.hbapp')
        self.check_refused(target)
        self.assertEqual(app.installed_extensions(self.volume), [])

    def test_symlinked_temporary_file_is_refused(self):
        target = self.elsewhere()
        self.folder.mkdir(parents=True)
        (self.folder / 'counter.hbapp.tmp').symlink_to(target / 'Extensions/counter.hbapp')
        built = self.built()
        before = self.tree()
        with self.assertRaises(ValueError):
            app.install_extension(built, self.volume)
        self.assertEqual(self.tree(), before)


class ListingTests(ExtensionTestCase):
    def test_installed_extensions_lists_in_load_order(self):
        self.folder.mkdir(parents=True)
        for name in ('b.hbapp', 'B.hbapp.tmp', 'a_2.HBAPP', '.nanoapps-x.hbapp', 'disabled',
                     'starting', 'x' * 42 + '.hbapp', 'sp ace.hbapp', 'Z.hbapp'):
            (self.folder / name).write_bytes(b'')
        (self.folder / 'dir.hbapp').mkdir()
        self.assertEqual(app.installed_extensions(self.volume), ['Z.hbapp', 'a_2.HBAPP', 'b.hbapp'])
        self.assertEqual(app.installed_extensions(self.root / 'empty'), [])


if __name__ == '__main__':
    unittest.main()
