"""The EXTENSION := 1 build mode of sdk/hb_app.mk, run on the example extension
copied outside the repository, the way an extension kept in another project is
built."""
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from wrap_resident_slot import validate_slot

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'system/extensions/counter'


@unittest.skipUnless(shutil.which('arm-none-eabi-gcc') and shutil.which('make'),
                     'needs the ARM toolchain')
class ExtensionBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.td.name) / 'counter'
        shutil.copytree(EXAMPLE, cls.dir, ignore=shutil.ignore_patterns('build'))
        subprocess.run(['make', '-s', '-C', str(cls.dir), f'NANOAPPS={ROOT}',
                        f'PYTHON={sys.executable}'], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.td.cleanup()

    def test_wrapped_slot_validates_and_holds_the_built_image(self):
        image = (self.dir / 'build/counter.hbapp').read_bytes()
        hrl1, version = validate_slot((self.dir / 'build/Extensions/counter.hbapp').read_bytes())
        self.assertEqual(hrl1, image)
        self.assertGreater(version, 0)

    def test_entry_is_payload_entry(self):
        from elftools.elf.elffile import ELFFile
        with open(self.dir / 'build/counter.reloc.elf', 'rb') as f:
            symbols = ELFFile(f).get_section_by_name('.symtab')
            entry = symbols.get_symbol_by_name('payload_entry')[0]['st_value'] & ~1
        self.assertEqual(struct.unpack_from('<I', (self.dir / 'build/counter.hbapp').read_bytes(), 4)[0], entry)

    def test_links_only_the_sdk_files_it_names(self):
        from elftools.elf.elffile import ELFFile
        with open(self.dir / 'build/counter.reloc.elf', 'rb') as f:
            sdk = {s.name for s in ELFFile(f).get_section_by_name('.symtab').iter_symbols()
                   if s.name.startswith('hb_') and s['st_info']['bind'] == 'STB_GLOBAL'}
        self.assertEqual(sdk, {'hb_shared', 'hb_trace_log'})

    def test_rebuild_is_a_no_op(self):
        out = subprocess.run(['make', '-C', str(self.dir), f'NANOAPPS={ROOT}', f'PYTHON={sys.executable}'],
                             check=True, capture_output=True, text=True).stdout
        self.assertNotIn('wrap_resident_slot', out)


if __name__ == '__main__':
    unittest.main()
