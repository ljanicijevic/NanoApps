/*
 * test_ext_registry.c — host test of the resident's extension loader logic: which directory
 * entries load and in what order, and the registry of loaded extensions.
 * Run by tools/test_ext_registry.py.
 * SPDX-License-Identifier: MIT
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ext_registry.h"

static int failures;
#define CHECK(cond) do { if (!(cond)) { printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); failures++; } } while (0)
#define CHECK_EQ(a, b) do { long _a = (long)(a), _b = (long)(b); if (_a != _b) { \
    printf("FAIL %s:%d: %s == %ld, expected %ld\n", __FILE__, __LINE__, #a, _a, _b); failures++; } } while (0)
#define CHECK_STR(a, b) do { const char *_a = (a), *_b = (b); if (strcmp(_a, _b) != 0) { \
    printf("FAIL %s:%d: %s == \"%s\", expected \"%s\"\n", __FILE__, __LINE__, #a, _a, _b); failures++; } } while (0)

/* A name of exactly `len` characters ending in ".hbapp". */
static const char *name_of_len(char *buf, unsigned len)
{
    memset(buf, 'x', len - 6);
    memcpy(buf + len - 6, ".hbapp", 7);
    return buf;
}

/* ---- ext_name_ok ------------------------------------------------------------------------ */
static void test_name_ok(void)
{
    char buf[128];

    CHECK(ext_name_ok("a.hbapp"));
    CHECK(ext_name_ok("AAP2.hbapp"));
    CHECK(ext_name_ok("airpods.HBAPP"));
    CHECK(ext_name_ok("x.HbApP"));
    CHECK(ext_name_ok("my ext.v2.hbapp"));
    CHECK(ext_name_ok("a..hbapp"));
    CHECK(ext_name_ok(name_of_len(buf, HB_EXTENSION_NAME_MAX)));

    CHECK(!ext_name_ok(NULL));
    CHECK(!ext_name_ok(""));
    CHECK(!ext_name_ok(".hbapp"));               /* nothing before the suffix */
    CHECK(!ext_name_ok(".HBAPP"));
    CHECK(!ext_name_ok("._a.hbapp"));            /* macOS AppleDouble companion */
    CHECK(!ext_name_ok(".a.hbapp"));             /* hidden */
    CHECK(!ext_name_ok("hbapp"));
    CHECK(!ext_name_ok("a.hbap"));
    CHECK(!ext_name_ok("a.hbapp.txt"));
    CHECK(!ext_name_ok("a.hbappx"));
    CHECK(!ext_name_ok("a.hbapp "));
    CHECK(!ext_name_ok("ahbapp"));
    CHECK(!ext_name_ok("a_hbapp"));
    CHECK(!ext_name_ok("disabled"));             /* HB_EXTENSION_OFF_PATH */
    CHECK(!ext_name_ok("starting"));             /* HB_EXTENSION_GUARD_PATH */
    CHECK(!ext_name_ok(name_of_len(buf, HB_EXTENSION_NAME_MAX + 1)));
    CHECK(!ext_name_ok(name_of_len(buf, 100)));
}

/* ---- ext_names_add ---------------------------------------------------------------------- */

/* Accepted names, in bytewise order: uppercase sorts before lowercase, and a byte >= 0x80 after
 * every ASCII byte (it is compared unsigned, whatever the host's char). */
static const char *const SORTED[] = {
    "B.hbapp", "a.hbapp", "a.hbapp2.hbapp", "ab.hbapp", "b.HBAPP", "\xc3\xa9t\xc3\xa9.hbapp",
};
#define N_SORTED (sizeof(SORTED) / sizeof(SORTED[0]))

static void check_kept(const ext_names_t *n, unsigned offered)
{
    unsigned keep = offered < HB_EXTENSION_MAX ? offered : HB_EXTENSION_MAX;
    CHECK_EQ(n->count, keep);
    CHECK_EQ(n->dropped, offered - keep);
    for (unsigned i = 0; i < n->count && i < HB_EXTENSION_MAX; i++)
        CHECK_STR(n->name[i], SORTED[i]);
}

/* Every arrival order of the six names, with rejected names and duplicates mixed in. */
static unsigned perms_tried;
static void permute(unsigned *idx, unsigned k)
{
    if (k == N_SORTED) {
        ext_names_t n;
        memset(&n, 0, sizeof n);
        for (unsigned i = 0; i < N_SORTED; i++) {
            ext_names_add(&n, "._junk.hbapp");
            ext_names_add(&n, SORTED[idx[i]]);
            /* Listed twice. One of the HB_EXTENSION_MAX smallest is kept from the moment it
             * arrives, so its duplicate is always recognised (see test_names for the others). */
            if (idx[i] < HB_EXTENSION_MAX) ext_names_add(&n, SORTED[idx[i]]);
            ext_names_add(&n, "readme.txt");
        }
        check_kept(&n, N_SORTED);
        perms_tried++;
        return;
    }
    for (unsigned i = k; i < N_SORTED; i++) {
        unsigned t = idx[k]; idx[k] = idx[i]; idx[i] = t;
        permute(idx, k + 1);
        t = idx[k]; idx[k] = idx[i]; idx[i] = t;
    }
}

static void test_names(void)
{
    char buf[128];
    ext_names_t n;

    /* Empty and rejected input. */
    memset(&n, 0, sizeof n);
    ext_names_add(&n, NULL);
    ext_names_add(&n, "");
    ext_names_add(&n, ".hbapp");
    ext_names_add(&n, "._a.hbapp");
    ext_names_add(&n, "starting");
    ext_names_add(&n, name_of_len(buf, HB_EXTENSION_NAME_MAX + 1));
    CHECK_EQ(n.count, 0);
    CHECK_EQ(n.dropped, 0);
    ext_names_add(NULL, "a.hbapp");                 /* no crash */

    /* Fewer than the maximum: all kept, sorted, nothing dropped. */
    memset(&n, 0, sizeof n);
    ext_names_add(&n, "a.hbapp2.hbapp");
    ext_names_add(&n, "B.hbapp");
    ext_names_add(&n, "a.hbapp");
    check_kept(&n, 3);

    /* A duplicate of a kept name changes nothing, whether the list has room or is full. */
    ext_names_add(&n, "a.hbapp");
    check_kept(&n, 3);
    ext_names_add(&n, "b.HBAPP");                   /* full now */
    ext_names_add(&n, "ab.hbapp");                  /* "b.HBAPP" falls off */
    check_kept(&n, 5);
    ext_names_add(&n, "B.hbapp");
    ext_names_add(&n, "ab.hbapp");
    check_kept(&n, 5);
    /* A dropped name is not remembered, so listing it again counts it again. A directory
     * listing names each file once; this only pins down what happens otherwise. */
    ext_names_add(&n, "b.HBAPP");
    CHECK_EQ(n.dropped, 2);
    CHECK_STR(n.name[HB_EXTENSION_MAX - 1], "ab.hbapp");
    /* Names differing only in case are different files on a case-sensitive listing. */
    ext_names_add(&n, "A.hbapp");
    CHECK_STR(n.name[0], "A.hbapp");
    CHECK_STR(n.name[1], "B.hbapp");
    CHECK_STR(n.name[HB_EXTENSION_MAX - 1], "a.hbapp2.hbapp");
    CHECK_EQ(n.dropped, 3);

    /* A name of the maximum length is kept whole. */
    memset(&n, 0, sizeof n);
    ext_names_add(&n, name_of_len(buf, HB_EXTENSION_NAME_MAX));
    CHECK_EQ(n.count, 1);
    CHECK_EQ(strlen(n.name[0]), HB_EXTENSION_NAME_MAX);
    CHECK_STR(n.name[0], buf);

    /* Every arrival order. */
    unsigned idx[N_SORTED];
    for (unsigned i = 0; i < N_SORTED; i++) idx[i] = i;
    permute(idx, 0);
    CHECK_EQ(perms_tried, 720);

    /* Many more than fit: the smallest are kept, the rest counted. */
    memset(&n, 0, sizeof n);
    for (int i = 99; i >= 0; i--) {
        snprintf(buf, sizeof buf, "ext%02d.hbapp", i);
        ext_names_add(&n, buf);
    }
    CHECK_EQ(n.count, HB_EXTENSION_MAX);
    CHECK_EQ(n.dropped, 100 - HB_EXTENSION_MAX);
    for (unsigned i = 0; i < HB_EXTENSION_MAX; i++) {
        snprintf(buf, sizeof buf, "ext%02u.hbapp", i);
        CHECK_STR(n.name[i], buf);
    }
}

/* ---- ext_registry ----------------------------------------------------------------------- */

static ext_registry_t reg;
static char order[64];
static unsigned order_len;
static void note(char c) { if (order_len + 1 < sizeof order) { order[order_len++] = c; order[order_len] = 0; } }

static int state_a, state_b, state_c, state_d, state_x;
static void poll_a(void) { note('a'); }
static void poll_b(void) { note('b'); }
static void poll_c(void) { note('c'); }
static void poll_d(void) { note('d'); }
static void poll_x(void) { note('x'); }

/* Re-enters the poll pass, as a poll that runs a nested event loop would. */
static unsigned reentries;
static void poll_reenter(void)
{
    note('r');
    reentries++;
    ext_registry_poll(&reg);
}

/* Registers another extension during the pass. */
static hb_extension_t late_desc;
static int late_add_rc = -1;
static void poll_adds(void)
{
    note('+');
    late_add_rc = ext_registry_add(&reg, &late_desc);
}

static hb_extension_t desc(uint32_t id, void (*poll)(void), void *state)
{
    hb_extension_t e;
    memset(&e, 0, sizeof e);
    e.magic = HB_EXTENSION_MAGIC;
    e.version = HB_EXTENSION_VERSION;
    e.size = sizeof e;
    e.id = id;
    e.poll = poll;
    e.state = state;
    return e;
}

static void reset(void) { memset(&reg, 0, sizeof reg); order_len = 0; order[0] = 0; }

static void test_registry_add(void)
{
    const uint32_t A = HB_EXTENSION_ID('A', 'A', 'P', '2');
    hb_extension_t e;

    CHECK_EQ(sizeof(hb_extension_t) >= HB_EXTENSION_V1_SIZE, 1);

    /* Refused descriptors, each leaving the registry empty. */
    reset();
    CHECK_EQ(ext_registry_add(&reg, NULL), EXT_REG_BAD_DESC);
    e = desc(A, poll_a, &state_a);
    CHECK_EQ(ext_registry_add(NULL, &e), EXT_REG_BAD_DESC);
    e = desc(A, poll_a, &state_a); e.magic = HB_EXTENSION_HOST_MAGIC;
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_BAD_DESC);
    e = desc(A, poll_a, &state_a); e.magic = 0;
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_BAD_DESC);
    e = desc(A, poll_a, &state_a); e.version = HB_EXTENSION_VERSION - 1;
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_BAD_DESC);
    e = desc(A, poll_a, &state_a); e.size = HB_EXTENSION_V1_SIZE - 1;
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_BAD_DESC);
    e = desc(A, poll_a, &state_a); e.size = 0;
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_BAD_DESC);
    e = desc(0, poll_a, &state_a);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_BAD_DESC);
    CHECK_EQ(reg.count, 0);
    CHECK(ext_registry_find(&reg, A) == NULL);

    /* A descriptor that claims to be smaller than v1 is refused on its header words alone:
     * nothing past `size` is read (the address sanitizer catches a read past this block). */
    {
        uint32_t *small = malloc(3 * sizeof(uint32_t));
        small[0] = HB_EXTENSION_MAGIC;
        small[1] = HB_EXTENSION_VERSION;
        small[2] = 12;
        CHECK_EQ(ext_registry_add(&reg, (const hb_extension_t *)(void *)small), EXT_REG_BAD_DESC);
        free(small);
    }
    CHECK_EQ(reg.count, 0);

    /* A newer, larger descriptor: accepted, only the v1 fields used. */
    {
        struct { hb_extension_t v1; uint32_t flags; void (*extra)(void); } v2;
        memset(&v2, 0xa5, sizeof v2);
        v2.v1 = desc(A, poll_a, &state_a);
        v2.v1.version = HB_EXTENSION_VERSION + 1;
        v2.v1.size = sizeof v2;
        v2.extra = poll_x;                          /* a v2 field the registry must not call */
        CHECK_EQ(ext_registry_add(&reg, &v2.v1), EXT_REG_OK);
        CHECK(ext_registry_find(&reg, A) == &state_a);
        ext_registry_poll(&reg);
        CHECK_STR(order, "a");
    }

    /* A size of exactly HB_EXTENSION_V1_SIZE is enough. (That is sizeof(hb_extension_t) on the
     * 32-bit device; on a 64-bit host the struct is larger, so this one is a whole struct.) */
    e = desc(HB_EXTENSION_ID('E', 'X', 'C', 'T'), poll_b, &state_b);
    e.size = HB_EXTENSION_V1_SIZE;
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    CHECK(ext_registry_find(&reg, HB_EXTENSION_ID('E', 'X', 'C', 'T')) == &state_b);
    reset();

    /* Duplicate id: refused, and the first one's state stays. */
    e = desc(A, poll_a, &state_a);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(A, poll_x, &state_x);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_DUP_ID);
    CHECK_EQ(reg.count, 1);
    CHECK(ext_registry_find(&reg, A) == &state_a);
    /* The same descriptor twice is a duplicate too. */
    e = desc(A, poll_a, &state_a);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_DUP_ID);

    /* Full past HB_EXTENSION_MAX, and the refused one is neither found nor polled. */
    for (uint32_t i = 1; i < HB_EXTENSION_MAX; i++) {
        e = desc(A + i, poll_b, &state_b);
        CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    }
    CHECK_EQ(reg.count, HB_EXTENSION_MAX);
    e = desc(HB_EXTENSION_ID('F', 'U', 'L', 'L'), poll_x, &state_x);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_FULL);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_FULL);
    /* A bad descriptor is still reported as bad, and a duplicate as a duplicate, when full. */
    CHECK_EQ(ext_registry_add(&reg, NULL), EXT_REG_BAD_DESC);
    e = desc(A, poll_x, &state_x);
    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_DUP_ID);
    CHECK_EQ(reg.count, HB_EXTENSION_MAX);
    CHECK(ext_registry_find(&reg, HB_EXTENSION_ID('F', 'U', 'L', 'L')) == NULL);
    ext_registry_poll(&reg);
    CHECK(strchr(order, 'x') == NULL);
    CHECK_EQ(order_len, HB_EXTENSION_MAX);
}

static void test_registry_copies(void)
{
    const uint32_t A = HB_EXTENSION_ID('C', 'O', 'P', 'Y');
    static hb_extension_t live;   /* the descriptor lives in the extension's image */

    reset();
    live = desc(A, poll_a, &state_a);
    CHECK_EQ(ext_registry_add(&reg, &live), EXT_REG_OK);

    /* The extension rewrites its descriptor after registering. */
    live.id = HB_EXTENSION_ID('E', 'V', 'I', 'L');
    live.poll = poll_x;
    live.state = &state_x;
    live.magic = 0;

    CHECK(ext_registry_find(&reg, A) == &state_a);
    CHECK(ext_registry_find(&reg, HB_EXTENSION_ID('E', 'V', 'I', 'L')) == NULL);
    ext_registry_poll(&reg);
    CHECK_STR(order, "a");

    /* The rewritten descriptor can still be registered as a new extension: the first copy
     * is not tied to it. */
    live = desc(HB_EXTENSION_ID('E', 'V', 'I', 'L'), poll_x, &state_x);
    CHECK_EQ(ext_registry_add(&reg, &live), EXT_REG_OK);
    CHECK(ext_registry_find(&reg, A) == &state_a);
}

static void test_registry_find(void)
{
    const uint32_t A = HB_EXTENSION_ID('F', 'N', 'D', 'A');
    const uint32_t B = HB_EXTENSION_ID('F', 'N', 'D', 'B');
    const uint32_t N = HB_EXTENSION_ID('N', 'O', 'S', 'T');
    hb_extension_t e;

    reset();
    CHECK(ext_registry_find(&reg, A) == NULL);      /* empty */
    CHECK(ext_registry_find(&reg, 0) == NULL);
    CHECK(ext_registry_find(NULL, A) == NULL);

    e = desc(A, poll_a, &state_a);  CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(N, poll_c, NULL);      CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(B, NULL, &state_b);    CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);

    CHECK(ext_registry_find(&reg, A) == &state_a);
    CHECK(ext_registry_find(&reg, B) == &state_b);
    CHECK(ext_registry_find(&reg, N) == NULL);      /* registered, no state */
    CHECK(ext_registry_find(&reg, 0) == NULL);
    CHECK(ext_registry_find(&reg, HB_EXTENSION_ID('N', 'O', 'N', 'E')) == NULL);
    CHECK(ext_registry_find(&reg, A + 1) == NULL);
}

static void test_registry_poll(void)
{
    hb_extension_t e;

    /* Empty: nothing to call. */
    reset();
    ext_registry_poll(&reg);
    ext_registry_poll(NULL);
    CHECK_STR(order, "");

    /* Registration order (not id order), each once, NULL polls skipped. */
    e = desc(HB_EXTENSION_ID('Z', 'Z', 'Z', 'Z'), poll_c, &state_c); CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(HB_EXTENSION_ID('N', 'U', 'L', 'L'), NULL, &state_x);  CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(HB_EXTENSION_ID('A', 'A', 'A', 'A'), poll_a, &state_a); CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(HB_EXTENSION_ID('M', 'M', 'M', 'M'), poll_d, &state_d); CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    ext_registry_poll(&reg);
    CHECK_STR(order, "cad");
    ext_registry_poll(&reg);
    CHECK_STR(order, "cadcad");

    /* A poll that re-enters: the inner call polls nothing, the outer pass carries on, and the
     * next pass works again. */
    reset();
    reentries = 0;
    e = desc(HB_EXTENSION_ID('R', 'E', '0', '1'), poll_a, &state_a);   CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(HB_EXTENSION_ID('R', 'E', '0', '2'), poll_reenter, NULL); CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    e = desc(HB_EXTENSION_ID('R', 'E', '0', '3'), poll_b, &state_b);   CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    ext_registry_poll(&reg);
    CHECK_STR(order, "arb");
    CHECK_EQ(reentries, 1);
    CHECK_EQ(reg.polling, 0);
    ext_registry_poll(&reg);
    CHECK_STR(order, "arbarb");
    CHECK_EQ(reentries, 2);

    /* One registered during a pass is polled from the next pass on. */
    reset();
    late_desc = desc(HB_EXTENSION_ID('L', 'A', 'T', 'E'), poll_d, &state_d);
    e = desc(HB_EXTENSION_ID('A', 'D', 'D', 'S'), poll_adds, NULL); CHECK_EQ(ext_registry_add(&reg, &e), EXT_REG_OK);
    ext_registry_poll(&reg);
    CHECK_EQ(late_add_rc, EXT_REG_OK);
    CHECK_STR(order, "+");
    CHECK(ext_registry_find(&reg, HB_EXTENSION_ID('L', 'A', 'T', 'E')) == &state_d);
    ext_registry_poll(&reg);
    CHECK_EQ(late_add_rc, EXT_REG_DUP_ID);
    CHECK_STR(order, "++d");
}

/* A `count` past HB_EXTENSION_MAX (memory corruption, or a registry the resident never
 * zeroed) is treated as HB_EXTENSION_MAX: nothing reads or writes past the arrays. The structs
 * live in their own heap blocks so the address sanitizer reports any access past them; the
 * plain build checks the results. */
static void test_corrupted_count(void)
{
    ext_names_t *n = malloc(sizeof *n);
    memset(n, 0, sizeof *n);
    for (unsigned i = 0; i < HB_EXTENSION_MAX; i++) ext_names_add(n, SORTED[i + 1]);
    n->count = 99;
    ext_names_add(n, SORTED[0]);                    /* sorts first: the last kept one falls off */
    CHECK_EQ(n->count, HB_EXTENSION_MAX);
    CHECK_EQ(n->dropped, 1);
    for (unsigned i = 0; i < HB_EXTENSION_MAX; i++) CHECK_STR(n->name[i], SORTED[i]);
    n->count = 99;
    ext_names_add(n, "zzz.hbapp");                  /* sorts last: dropped */
    CHECK_EQ(n->count, HB_EXTENSION_MAX);
    CHECK_EQ(n->dropped, 2);
    free(n);

    static void (*const polls[HB_EXTENSION_MAX])(void) = { poll_a, poll_b, poll_c, poll_d };
    ext_registry_t *r = malloc(sizeof *r);
    memset(r, 0, sizeof *r);
    for (uint32_t i = 0; i < HB_EXTENSION_MAX; i++) {
        hb_extension_t e = desc(HB_EXTENSION_ID('C', 'N', 'T', '0' + i), polls[i], &state_a);
        CHECK_EQ(ext_registry_add(r, &e), EXT_REG_OK);
    }
    r->count = 99;
    CHECK(ext_registry_find(r, HB_EXTENSION_ID('C', 'N', 'T', '3')) == &state_a);
    CHECK(ext_registry_find(r, HB_EXTENSION_ID('N', 'O', 'N', 'E')) == NULL);
    hb_extension_t more = desc(HB_EXTENSION_ID('M', 'O', 'R', 'E'), poll_x, &state_x);
    CHECK_EQ(ext_registry_add(r, &more), EXT_REG_FULL);
    CHECK_EQ(r->count, 99);
    order_len = 0; order[0] = 0;
    ext_registry_poll(r);
    CHECK_STR(order, "abcd");
    free(r);
}

int main(void)
{
    test_name_ok();
    test_names();
    test_registry_add();
    test_registry_copies();
    test_registry_find();
    test_registry_poll();
    test_corrupted_count();
    if (failures) { printf("%d check(s) failed\n", failures); return 1; }
    printf("ext_registry: all checks passed\n");
    return 0;
}
