#!/usr/bin/env python3
"""Run the resident's extension loader (sdk/hb_extension.h, "Loading") under the
emulator: the real bootstrap, the real resident with its real checked file loader,
and real extension images (system/extensions/counter and
tools/fixtures/ext_loader), against a mocked filesystem.

Needs `make -s -C tools/fixtures/untether_bootstrap` and
`make -s -C system/silver_resident`; the two extensions are built here.
"""
from pathlib import Path
import re
import struct
import subprocess
import sys
import unittest

from unicorn.arm_const import UC_ARM_REG_R0
from arm_elf import ROOT, symbols
from runtime_compat import ABI, FIRMWARE
from test_untether import ChainMachine, hrl_info
from wrap_resident_slot import VERSION_MAGIC, fnv1a32, wrap_slot

COUNTER = ROOT / 'system/extensions/counter'
FIXTURE = ROOT / 'tools/fixtures/ext_loader'

_contract = (ROOT / 'sdk/hb_extension.h').read_text()


def _define(name):
    return re.search(r'^#define ' + name + r'\s+"?([^"\s]+)', _contract, re.M)[1]


DIR = _define('HB_EXTENSION_DIR')
OFF = _define('HB_EXTENSION_OFF_PATH')
GUARD = _define('HB_EXTENSION_GUARD_PATH')
MAX = int(_define('HB_EXTENSION_MAX').rstrip('u'))
SLOT_MAGIC = int(_define('HB_EXTENSION_SLOT_MAGIC').rstrip('u'), 16)
VERSION = 0x65000000
# The resident's own boot-lifetime blocks in this harness: itself, the app
# catalog, the I-cache sled and the framebuffer (test_untether).
BOOT_BLOCKS = 4


def ext_id(text):
    return int.from_bytes(text.encode(), 'little')


CNTR = ext_id('CNTR')
# ext_fixture.c: what the entry does.
REGISTER, NULL, BAD_MAGIC, DIE = 1, 2, 3, 4
# ext_registry.h
REG_BAD_DESC, REG_DUP_ID = 1, 2


def build(path):
    subprocess.run(['make', '-s', '-C', str(path), f'PYTHON={sys.executable}'],
                   check=True, capture_output=True)


class LoaderMachine(ChainMachine):
    """The real chain, recording each guard write and removal with the trace and
    registry as they were at that moment."""

    def __init__(self, extensions=None, directory=True):
        super().__init__(real_resident=True)
        # Not needed here, and it makes Unicorn misrun ext_registry.c's IT blocks.
        self.uc.hook_del(self.write_hook)
        if directory:
            self.files[DIR] = b''          # hb_fs_is_dir is mocked as "exists"
        for name, data in (extensions or {}).items():
            self.files[f'{DIR}/{name}'] = data
        self.fs_events = []

    def on_call(self, uc, address, size, data):
        what = self.handlers.get(address)
        path = None
        if what in ('write', 'remove'):
            path = self.string(uc.reg_read(UC_ARM_REG_R0))
            self.fs_events.append((what, path, self.trace(), self.registry()))
        super().on_call(uc, address, size, data)
        if what == 'write':
            self.files[path] = self.written_files[path]

    def boot(self):
        self.arm()
        self.dispatch()
        return self

    def dispatch_named(self, name):
        self.uc.mem_write(0x08d00100, name.encode() + b'\0')
        return self.call(self.word(0x087CBB6C), (0x1111, 0x08d00100, 0))

    def trace(self):
        ring = self.res_addr('s_trace_ring')
        count = self.word(ring + 8)
        out = []
        for i in range(max(0, count - 256), count):
            e = bytes(self.uc.mem_read(ring + 16 + 16 * (i % 256), 16))
            tag, v1, v2 = struct.unpack('<8sII', e)
            out.append((tag.decode().rstrip(), v1, v2))
        return out

    def tagged(self, tag):
        return [(v1, v2) for t, v1, v2 in self.trace() if t == tag]

    def registry(self):
        """[(id, poll, state)] of ext_registry_t s_ext."""
        base = self.res_addr('s_ext')
        count = self.word(base + 12 * MAX)
        return [struct.unpack('<3I', bytes(self.uc.mem_read(base + 12 * i, 12)))
                for i in range(min(count, MAX))]

    def find(self, ident):
        """hb_extension_find(ident), the way an app reaches it: through the slot."""
        shared = self.res_addr('s_shared')
        for off in range(0, 4096, 4):
            if self.word(shared + off) == SLOT_MAGIC:
                return self.call(self.word(shared + off + 4), (ident,))
        raise AssertionError('no extension slot in s_shared')

    def ext_paths_touched(self):
        return [c for c in self.calls
                if len(c) == 2 and isinstance(c[1], str) and c[1].startswith(DIR + '/')]


class ExtensionLoaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build(COUNTER)
        build(FIXTURE)
        cls.counter_hrl = (COUNTER / 'build/counter.hbapp').read_bytes()
        cls.counter_syms = symbols(COUNTER / 'build/counter.reloc.elf')
        cls.fixture_hrl = (FIXTURE / 'build/ext_fixture.hbapp').read_bytes()
        cls.fixture_syms = symbols(FIXTURE / 'build/ext_fixture.reloc.elf')

    # ---- images ---------------------------------------------------------------

    def counter(self):
        return wrap_slot(self.counter_hrl, version=VERSION)

    def fixture(self, mode=REGISTER, ident='FIX0'):
        hrl = bytearray(self.fixture_hrl)
        struct.pack_into('<2I', hrl, 24 + self.fixture_syms['ext_fixture_config'],
                         mode, ext_id(ident))
        return wrap_slot(bytes(hrl), version=VERSION)

    def counter_state(self, m, base):
        """(entry_calls, polls) of the counter image loaded at `base` (counter.h)."""
        state = base + self.counter_syms['s_state']
        return m.word(state + 12), m.word(state + 16)

    def fixture_state(self, m, base):
        """(entry_calls, polls) of the fixture image loaded at `base`."""
        state = base + self.fixture_syms['s_state']
        return m.word(state + 4), m.word(state + 8)

    def loaded(self, m):
        """Base addresses of the images whose entry was called, in load order."""
        return [base for base, _span in m.tagged('EXTLOAD')]

    def assert_untouched(self, m):
        self.assertEqual(m.written_files, {})
        self.assertEqual(m.fs_events, [])
        self.assertEqual(self.loaded(m), [])
        self.assertEqual(m.registry(), [])

    # ---- cases ----------------------------------------------------------------

    def test_no_directory_reads_and_writes_nothing(self):
        m = LoaderMachine(directory=False).boot()
        self.assert_untouched(m)
        self.assertEqual(m.ext_paths_touched(), [])
        self.assertFalse([t for t, *_ in m.trace() if t.startswith('EXT')])
        # The slot is published and works with nothing loaded.
        self.assertEqual(m.find(CNTR), 0)
        self.assertEqual(m.find(0), 0)

    def test_empty_directory_writes_nothing(self):
        m = LoaderMachine().boot()
        self.assert_untouched(m)
        self.assertEqual(m.tagged('EXTLIST'), [(0, 0)])
        self.assertEqual(m.find(CNTR), 0)

    def test_counter_loads_once_and_is_polled_on_every_dispatch(self):
        m = LoaderMachine({'counter.hbapp': self.counter()}).boot()
        [(base, span)] = m.tagged('EXTLOAD')
        self.assertEqual(span, hrl_info(self.counter_hrl)[2])
        self.assertIn(base, m.live_allocs)
        self.assertEqual(m.tagged('EXTREG'), [(CNTR, 0)])
        self.assertEqual(m.tagged('EXTDONE'), [(1, 1)])
        # The counter's own trace entry shows its entry got the resident's version.
        [(calls, version)] = m.tagged('EXTCNTR')
        self.assertEqual((calls, version), (1, m.word(m.res_addr('s_resident_version'))))
        self.assertEqual(self.counter_state(m, base), (1, 1))   # the loader's poll pass
        for polls, name in ((2, 'TestAction'), (3, 'NanoAppsInitialize'),
                            (4, 'HandleGotoMainScreen'), (5, 'TestAction')):
            m.dispatch_named(name)
            self.assertEqual(self.counter_state(m, base), (1, polls))
        self.assertEqual(m.find(CNTR), base + self.counter_syms['s_state'])
        self.assertEqual(m.find(ext_id('NONE')), 0)
        # Listed and loaded once; the guard came and went.
        self.assertEqual(m.calls.count(('exists', OFF)), 1)
        self.assertEqual([(w, p) for w, p, *_ in m.fs_events], [('write', GUARD), ('remove', GUARD)])
        self.assertNotIn(GUARD, m.files)

    def test_guard_is_written_before_the_first_entry_and_removed_after_one_poll_pass(self):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1'),
                           'b.hbapp': self.fixture(ident='FIX2')}).boot()
        (w, wpath, wtrace, wreg), (r, rpath, rtrace, rreg) = m.fs_events
        self.assertEqual((w, wpath, r, rpath), ('write', GUARD, 'remove', GUARD))
        tags = [t for t, *_ in wtrace]
        self.assertIn('EXTLIST', tags)
        self.assertNotIn('EXTLOAD', tags)
        self.assertNotIn('EXTFIX', tags)
        self.assertEqual(wreg, [])
        # At removal both are registered and each was polled exactly once.
        self.assertEqual([ident for ident, *_ in rreg], [ext_id('FIX1'), ext_id('FIX2')])
        self.assertEqual([t for t, *_ in rtrace].count('EXTREG'), 2)
        self.assertNotIn('EXTDONE', [t for t, *_ in rtrace])
        a, b = self.loaded(m)
        self.assertEqual([self.fixture_state(m, x) for x in (a, b)], [(1, 1), (1, 1)])

    def test_corrupted_checksum_is_skipped_without_running_code(self):
        bad = bytearray(self.fixture(ident='FIX1'))
        bad[40] ^= 0x01
        m = LoaderMachine({'a.hbapp': bytes(bad), 'b.hbapp': self.counter()}).boot()
        [(status, index)] = m.tagged('EXTSKIP')
        self.assertEqual((status >> 24, index), (6, 0))
        self.assertEqual(m.tagged('EXTFIX'), [])              # no code of it ran
        self.assertEqual(len(self.loaded(m)), 1)              # the counter still loads
        self.assertEqual(m.find(ext_id('FIX1')), 0)
        self.assertNotEqual(m.find(CNTR), 0)
        self.assertEqual(len(m.live_allocs), BOOT_BLOCKS + 1)    # its arena was freed
        self.assertNotIn(GUARD, m.files)

    def test_wrong_abi_is_skipped_without_running_code(self):
        body = (self.fixture_hrl + struct.pack('<4I', VERSION_MAGIC, ABI + 1, FIRMWARE, VERSION))
        m = LoaderMachine({'a.hbapp': body + struct.pack('<I', fnv1a32(body)),
                           'b.hbapp': self.counter()}).boot()
        [(status, index)] = m.tagged('EXTSKIP')
        self.assertEqual((status >> 24, index), (7, 0))
        self.assertEqual(m.tagged('EXTFIX'), [])
        self.assertEqual(len(m.live_allocs), BOOT_BLOCKS + 1)
        self.assertNotEqual(m.find(CNTR), 0)

    def test_dot_underscore_other_names_and_folders_are_ignored(self):
        m = LoaderMachine({'._a.hbapp': self.fixture(ident='FIX1'),
                           '.b.hbapp': self.fixture(ident='FIX2'),
                           'c.hbapp.tmp': self.fixture(ident='FIX3'),
                           'readme.txt': b'hello',
                           'hbapp': self.fixture(ident='FIX4'),
                           'x' * 42 + '.hbapp': self.fixture(ident='FIX5'),   # 48 characters
                           'x' * 41 + '.hbappp': self.fixture(ident='FIX7'),  # .hbapp at 47
                           'sub.hbapp/inner.hbapp': self.fixture(ident='FIX6')}).boot()
        self.assertEqual(m.tagged('EXTLIST'), [(0, 0)])
        self.assert_untouched(m)
        self.assertFalse([c for c in m.ext_paths_touched() if c[0] in ('size', 'read')])

    def test_names_are_matched_in_any_case_and_loaded_in_bytewise_order(self):
        names = {'e.hbapp': 'FIX5', 'A.HBAPP': 'FIX1', 'c.hbapp': 'FIX3',
                 'b.HbApp': 'FIX2', 'd.hbapp': 'FIX4'}
        m = LoaderMachine({n: self.fixture(ident=i) for n, i in names.items()}).boot()
        self.assertEqual(m.tagged('EXTLIST'), [(MAX, 1)])
        self.assertEqual([ident for ident, *_ in m.registry()],
                         [ext_id(f'FIX{i}') for i in range(1, MAX + 1)])
        self.assertEqual(m.find(ext_id('FIX5')), 0)
        self.assertFalse([c for c in m.ext_paths_touched() if c[1].endswith('/e.hbapp')])

    def test_duplicate_id_is_not_registered_but_keeps_its_memory(self):
        m = LoaderMachine({'a.hbapp': self.counter(), 'b.hbapp': self.counter()}).boot()
        a, b = self.loaded(m)
        [(desc, why)] = m.tagged('EXTBAD')
        self.assertEqual(why, REG_DUP_ID)
        self.assertEqual(desc, b + self.counter_syms['s_extension'])
        self.assertEqual(m.find(CNTR), a + self.counter_syms['s_state'])
        self.assertIn(b, m.live_allocs)
        m.dispatch()
        self.assertEqual(self.counter_state(m, a), (1, 2))
        self.assertEqual(self.counter_state(m, b), (1, 0))    # entry ran, never polled
        self.assertNotIn(GUARD, m.files)

    def test_entry_returning_null_or_a_bad_descriptor_does_not_stop_the_rest(self):
        m = LoaderMachine({'a.hbapp': self.fixture(NULL, 'FIX1'),
                           'b.hbapp': self.fixture(BAD_MAGIC, 'FIX2'),
                           'c.hbapp': self.fixture(REGISTER, 'FIX3')}).boot()
        a, b, c = self.loaded(m)
        self.assertEqual(m.tagged('EXTBAD'),
                         [(0, REG_BAD_DESC), (b + self.fixture_syms['s_extension'], REG_BAD_DESC)])
        self.assertEqual([ident for ident, *_ in m.registry()], [ext_id('FIX3')])
        self.assertEqual((m.find(ext_id('FIX1')), m.find(ext_id('FIX2'))), (0, 0))
        self.assertEqual(m.find(ext_id('FIX3')), c + self.fixture_syms['s_state'])
        for base in (a, b, c):
            self.assertIn(base, m.live_allocs)
        m.dispatch()
        self.assertEqual([self.fixture_state(m, x) for x in (a, b, c)], [(1, 0), (1, 0), (1, 2)])
        self.assertNotIn(GUARD, m.files)

    def test_off_file_loads_nothing_and_writes_nothing(self):
        m = LoaderMachine({'counter.hbapp': self.counter(), 'disabled': b''}).boot()
        self.assertEqual(m.tagged('EXTOFF'), [(0, 0)])
        self.assert_untouched(m)
        self.assertIn(f'{DIR}/disabled', m.files)
        self.assertEqual(m.find(CNTR), 0)

    def test_guard_file_loads_nothing_and_stays(self):
        m = LoaderMachine({'counter.hbapp': self.counter(), 'starting': b''}).boot()
        self.assertEqual(m.tagged('EXTGUARD'), [(0, 0)])
        self.assert_untouched(m)
        self.assertIn(GUARD, m.files)
        self.assertEqual(m.find(CNTR), 0)

    def test_death_inside_an_entry_leaves_the_guard_so_the_next_boot_loads_nothing(self):
        exts = {'a.hbapp': self.fixture(REGISTER, 'FIX1'), 'b.hbapp': self.fixture(DIE, 'FIX2')}
        m = LoaderMachine(exts)
        m.arm()
        with self.assertRaises(Exception):
            m.dispatch()
        self.assertEqual(len(self.loaded(m)), 2)
        self.assertIn(GUARD, m.files)
        # Next boot: same disk, fresh memory.
        disk = {p[len(DIR) + 1:]: d for p, d in m.files.items() if p.startswith(DIR + '/')}
        n = LoaderMachine(disk).boot()
        self.assertEqual(n.tagged('EXTGUARD'), [(0, 0)])
        self.assert_untouched(n)
        self.assertEqual(n.tagged('EXTFIX'), [])
        self.assertIn(GUARD, n.files)
        self.assertEqual(n.find(ext_id('FIX1')), 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
