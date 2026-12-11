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

from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R3)
from arm_elf import ROOT, symbols
from runtime_compat import ABI, FIRMWARE
from test_untether import SLOT, ChainMachine, hrl_info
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
    """The real chain. Records each file event in order, with the trace and the
    registered extensions' state as they were at that moment, and can nest a Home
    dispatch inside a chosen call, the way a dispatch can arrive while file I/O
    or an extension's entry yields on the device."""

    NESTED_RET = 0x08d10000      # mapped, never executed: intercepted on arrival
    NESTED_NAME = 0x08d00200

    def __init__(self, extensions=None, directory=True):
        super().__init__(real_resident=True)
        # Not needed here, and it makes Unicorn misrun ext_registry.c's IT blocks.
        self.uc.hook_del(self.write_hook)
        if directory:
            self.files[DIR] = b''          # hb_fs_is_dir is mocked as "exists"
        for name, data in (extensions or {}).items():
            self.files[f'{DIR}/{name}'] = data
        self.fs_events = []
        self.dir_calls = []
        self.fail_guard_write = False
        self.failing_removes = 0
        self.nest_when = None          # predicate(what, path) -> nest a dispatch here
        self.nest_name = 'TestAction'
        self.nested = []               # (result, trace, calls made inside) per nested dispatch
        self.extra_handlers[self.NESTED_RET] = self.nested_returned
        self.dir_fns = {self.res_addr(f'hb_fs_dir_{n}'): n for n in ('open', 'close')}
        self.bt_poll = self.res_addr('bt_serial_poll')

    def on_call(self, uc, address, size, data):
        what = self.handlers.get(address)
        if address == self.res_addr('hb_trace_log'):
            what = 'trace:' + bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0), 8)).decode(errors='replace')
        if self.nest_when and self.nest_when(what, self.string(uc.reg_read(UC_ARM_REG_R0))
                                             if what in ('write', 'remove', 'size', 'read') else None):
            self.nest_when = None
            return self.nest(uc, address)
        if address == self.bt_poll:
            self.calls.append(('bt_poll',))
        if address in self.dir_fns:      # ('open', path) or ('close',); the catalog lists /Apps too
            fn = self.dir_fns[address]
            self.dir_calls.append((fn, self.string(uc.reg_read(UC_ARM_REG_R1))) if fn == 'open' else (fn,))
        path = None
        if what in ('write', 'remove'):
            path = self.string(uc.reg_read(UC_ARM_REG_R0))
            self.fs_events.append((what, path, self.trace(), self.states()))
            if path == GUARD and what == 'write' and self.fail_guard_write:
                self.files[path] = b''         # created at open, then the append failed
                return self.ret(0)
            if path == GUARD and what == 'remove' and self.failing_removes:
                self.failing_removes -= 1
                return self.ret(0)
        super().on_call(uc, address, size, data)
        if what == 'write':
            self.files[path] = self.written_files[path]

    def nest(self, uc, address):
        """Run a Home dispatch now, then resume the interrupted call at `address`."""
        regs = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_LR)
        self.resume = (address, [(r, uc.reg_read(r)) for r in regs], len(self.calls))
        uc.mem_write(self.NESTED_NAME, self.nest_name.encode() + b'\0')
        uc.reg_write(UC_ARM_REG_R0, 0x1111)
        uc.reg_write(UC_ARM_REG_R1, self.NESTED_NAME)
        uc.reg_write(UC_ARM_REG_R2, 0)
        uc.reg_write(UC_ARM_REG_LR, self.NESTED_RET | 1)
        uc.reg_write(UC_ARM_REG_PC, self.word(SLOT))

    def nested_returned(self, uc):
        address, regs, first = self.resume
        self.nested.append((uc.reg_read(UC_ARM_REG_R0), self.trace(), self.calls[first:]))
        for r, v in regs:
            uc.reg_write(r, v)
        uc.reg_write(UC_ARM_REG_PC, address | 1)

    def boot(self):
        self.arm()
        self.dispatch()
        return self

    def dispatch_named(self, name):
        self.uc.mem_write(0x08d00100, name.encode() + b'\0')
        return self.call(self.word(SLOT), (0x1111, 0x08d00100, 0))

    def trace(self):
        ring = self.res_addr('s_trace_ring')
        count = self.word(ring + 8)
        out = []
        for i in range(max(0, count - 256), count):
            e = bytes(self.uc.mem_read(ring + 16 + 16 * (i % 256), 16))
            tag, v1, v2 = struct.unpack('<8sII', e)
            out.append((tag.decode().rstrip(), v1, v2))
        return out

    def tags(self):
        return [t for t, *_ in self.trace()]

    def tagged(self, tag):
        return [(v1, v2) for t, v1, v2 in self.trace() if t == tag]

    def registry(self):
        """[(id, poll, state)] of ext_registry_t s_ext."""
        base = self.res_addr('s_ext')
        count = self.word(base + 12 * MAX)
        return [struct.unpack('<3I', bytes(self.uc.mem_read(base + 12 * i, 12)))
                for i in range(min(count, MAX))]

    def states(self):
        """{id: first four words of its state} for each registered extension."""
        return {i: struct.unpack('<4I', bytes(self.uc.mem_read(state, 16)))
                for i, _poll, state in self.registry()}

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

    def assert_no_later_removal(self, m):
        # Nothing was armed: later dispatches try no guard removal.
        m.dispatch()
        m.dispatch()
        self.assertFalse([c for c in m.calls if c[0] == 'remove' and c[1] == GUARD])
        self.assertEqual(m.tagged('EXTGRDRM'), [])

    def test_no_directory_reads_and_writes_nothing(self):
        m = LoaderMachine(directory=False).boot()
        self.assert_no_later_removal(m)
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
        self.assertEqual(m.tagged('EXTDONE'), [(1, 0)])
        self.assertEqual(m.tagged('EXTGRDRM'), [(1, 0)])
        # After every fix and patch of the resident's, before app registration.
        tags = m.tags()
        self.assertLess(tags.index('EARPODS'), tags.index('EXTLIST'))
        self.assertLess(max(tags.index(t) for t in ('BTFIX', 'DOCKFIX', 'GRPATCH', 'PTPATCH',
                                                    'SHOTPCH', 'DTTSPCH', 'BATTPCH')),
                        tags.index('EXTLIST'))
        self.assertLess(tags.index('EXTGRDRM'), tags.index('APPLOAD'))
        # The folder was listed once, and every listing was closed.
        self.assertEqual(m.dir_calls.count(('open', DIR)), 1)
        self.assertEqual(m.dir_calls[m.dir_calls.index(('open', DIR)) + 1], ('close',))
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
        (w, wpath, wtrace, wstates), (r, rpath, rtrace, rstates) = m.fs_events
        self.assertEqual((w, wpath, r, rpath), ('write', GUARD, 'remove', GUARD))
        # Written after the listing, before any entry ran.
        tags = [t for t, *_ in wtrace]
        self.assertIn('EXTLIST', tags)
        self.assertNotIn('EXTLOAD', tags)
        self.assertNotIn('EXTFIX', tags)
        self.assertEqual(wstates, {})
        # Removed after both entries ran and the poll pass polled each exactly once
        # (fixture state: magic, entry calls, polls, resident version).
        self.assertEqual({i: st[1:3] for i, st in rstates.items()},
                         {ext_id('FIX1'): (1, 1), ext_id('FIX2'): (1, 1)})
        tags = [t for t, *_ in rtrace]
        self.assertEqual(tags.count('EXTREG'), 2)
        self.assertEqual(tags[-1], 'EXTDONE')
        a, b = self.loaded(m)
        self.assertEqual([self.fixture_state(m, x) for x in (a, b)], [(1, 1), (1, 1)])

    def test_failed_guard_write_loads_nothing_and_leaves_no_guard(self):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1')})
        m.fail_guard_write = True
        m.boot()
        self.assertEqual(m.tagged('EXTNOGRD'), [(1, 0)])
        self.assertEqual(self.loaded(m), [])
        self.assertEqual(m.tagged('EXTFIX'), [])
        self.assertEqual(m.registry(), [])
        self.assertNotIn(GUARD, m.files)
        self.assertEqual([(w, p) for w, p, *_ in m.fs_events], [('write', GUARD), ('remove', GUARD)])

    def test_failed_guard_removal_is_retried_on_later_dispatches(self):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1')})
        m.failing_removes = 1
        m.boot()
        self.assertIn(GUARD, m.files)
        self.assertEqual(m.tagged('EXTGRDRM'), [])
        m.dispatch()
        self.assertNotIn(GUARD, m.files)
        self.assertEqual(m.tagged('EXTGRDRM'), [(1, 0)])
        m.dispatch()
        self.assertEqual([w for w, *_ in m.fs_events], ['write', 'remove', 'remove'])

    def test_guard_removal_gives_up_after_three_tries(self):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1')})
        m.failing_removes = 10
        m.boot()
        for _ in range(4):
            m.dispatch()
        self.assertEqual([w for w, *_ in m.fs_events], ['write'] + ['remove'] * 3)
        self.assertEqual(m.tagged('EXTGRDRM'), [(0, 0)])
        self.assertIn(GUARD, m.files)

    def assert_nested_dispatch_went_to_stock(self, m):
        [(result, trace, inside)] = m.nested
        self.assertEqual(result, 0x1234)                       # the stock handler's
        self.assertIn(('stock', (0x1111, m.NESTED_NAME, 0)), inside)
        self.assertNotIn(('bt_poll',), inside)                 # nothing of ours ran
        self.assertNotIn('APPLOAD', [t for t, *_ in trace])
        self.assertEqual(m.tagged('EXTDONE'), [(2, 1)])        # one dispatch forwarded
        tags = m.tags()
        self.assertLess(tags.index('EXTGRDRM'), tags.index('APPLOAD'))
        # The boot itself went on as usual.
        self.assertEqual([i for i, *_ in m.registry()], [ext_id('FIX1'), ext_id('FIX2')])
        a, b = self.loaded(m)
        self.assertEqual([self.fixture_state(m, x) for x in (a, b)], [(1, 1), (1, 1)])
        self.assertNotIn(GUARD, m.files)

    def nested_case(self, when):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1'),
                           'b.hbapp': self.fixture(ident='FIX2')})
        m.nest_when = lambda what, path: when(m, what, path)
        m.boot()
        self.assert_nested_dispatch_went_to_stock(m)

    def test_dispatch_nested_in_the_guard_write_goes_to_stock(self):
        self.nested_case(lambda m, what, path: what == 'write' and path == GUARD)

    def test_dispatch_nested_in_an_image_read_goes_to_stock(self):
        self.nested_case(lambda m, what, path: what == 'size' and path == f'{DIR}/b.hbapp')

    def test_dispatch_nested_in_an_entry_goes_to_stock(self):
        # The second entry's trace call, once the first extension is registered: a
        # poll here would show as a second poll of FIX1.
        self.nested_case(lambda m, what, path: what == 'trace:EXTFIX  ' and m.registry() != [])

    def retry_case(self, nest_name):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1')})
        m.failing_removes = 1
        m.boot()
        self.assertIn(GUARD, m.files)
        m.nest_name = nest_name
        m.nest_when = lambda what, path: what == 'remove' and path == GUARD
        m.dispatch()
        [(result, _trace, inside)] = m.nested
        self.assertEqual(result, 0x1234)
        self.assertIn(('stock', (0x1111, m.NESTED_NAME, 0)), inside)
        self.assertNotIn(('bt_poll',), inside)
        self.assertNotIn(GUARD, m.files)
        self.assertEqual(m.tagged('EXTGRDRM'), [(1, 1)])
        return m

    def test_dispatch_nested_in_the_guard_removal_retry_goes_to_stock(self):
        m = self.retry_case('TestAction')
        self.assertEqual(m.uc.mem_read(m.res_addr('s_refresh_pending'), 1)[0], 0)

    def test_home_return_nested_in_the_retry_still_gets_its_refresh(self):
        m = self.retry_case('HandleGotoMainScreen')
        self.assertEqual(m.uc.mem_read(m.res_addr('s_refresh_pending'), 1)[0], 1)

    def test_retry_waits_while_the_resident_registers_apps(self):
        m = LoaderMachine({'a.hbapp': self.fixture(ident='FIX1')})
        m.failing_removes = 1
        m.nest_when = lambda what, path: what == 'read' and path == '/Library/devcolor'
        m.boot()
        [(_result, _trace, inside)] = m.nested
        self.assertIn(('bt_poll',), inside)                    # a normal dispatch,
        self.assertNotIn(('remove', GUARD), inside)            # but no file call of ours
        self.assertIn(GUARD, m.files)
        m.dispatch()
        self.assertNotIn(GUARD, m.files)

    def test_legacy_slot_without_abi_words_is_skipped_without_running_code(self):
        legacy = self.fixture_hrl + struct.pack('<I', fnv1a32(self.fixture_hrl))
        m = LoaderMachine({'a.hbapp': legacy, 'b.hbapp': self.counter()}).boot()
        [(status, index)] = m.tagged('EXTSKIP')
        self.assertEqual((status, index), (0x80000000 | len(legacy), 0))
        self.assertEqual(m.tagged('EXTFIX'), [])
        self.assertEqual(len(self.loaded(m)), 1)
        self.assertEqual(len(m.live_allocs), BOOT_BLOCKS + 1)    # its arena was freed
        self.assertNotEqual(m.find(CNTR), 0)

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
        self.assert_no_later_removal(m)
        self.assert_untouched(m)
        self.assertIn(f'{DIR}/disabled', m.files)
        self.assertNotIn(('open', DIR), m.dir_calls)           # not even listed
        self.assertEqual(m.find(CNTR), 0)

    def test_guard_file_loads_nothing_and_stays(self):
        m = LoaderMachine({'counter.hbapp': self.counter(), 'starting': b''}).boot()
        self.assertEqual(m.tagged('EXTGUARD'), [(0, 0)])
        self.assert_no_later_removal(m)
        self.assert_untouched(m)
        self.assertIn(GUARD, m.files)
        self.assertEqual(m.find(CNTR), 0)

    def test_death_inside_an_entry_leaves_the_guard_so_the_next_boot_loads_nothing(self):
        exts = {'a.hbapp': self.fixture(REGISTER, 'FIX1'), 'b.hbapp': self.fixture(DIE, 'FIX2')}
        m = LoaderMachine(exts)
        m.arm()
        with self.assertRaisesRegex(AssertionError, r'^emulation failed at 0x([0-9a-f]+),') as crash:
            m.dispatch()
        self.assertEqual(len(self.loaded(m)), 2)
        pc = int(re.match(r'emulation failed at 0x([0-9a-f]+)', str(crash.exception))[1], 16)
        base, span = m.tagged('EXTLOAD')[1]
        self.assertTrue(base <= pc < base + span, 'the crash is inside the dying entry')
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
