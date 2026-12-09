/*
 * Unit tests for lib/ncproto. Plain C99, no framework: `make test` runs this.
 *
 * The device and the host each get their own mailbox image. link_d2h() and
 * link_h2d() play the USB link: they copy the device page to the host image
 * and the host pages to the device image. Every device-role call is wrapped
 * in DEV() and every host-role call in HOST(), which fail the test if the
 * call wrote outside its own pages.
 */
#include "ncproto.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int g_fail;
static int g_checks;

#define CHECK(cond) do { \
    g_checks++; \
    if (!(cond)) { \
        g_fail++; \
        fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #cond); \
    } \
} while (0)

#define CHECK_EQ(a, b) do { \
    long long va_ = (long long)(a), vb_ = (long long)(b); \
    g_checks++; \
    if (va_ != vb_) { \
        g_fail++; \
        fprintf(stderr, "%s:%d: CHECK_EQ failed: %s = %lld, %s = %lld\n", \
                __FILE__, __LINE__, #a, va_, #b, vb_); \
    } \
} while (0)

/* ---- Page ownership guards ----------------------------------------------- */

static uint8_t g_guard[NCP_MAILBOX_SIZE];

static void guard_take(const uint8_t *mb) { memcpy(g_guard, mb, NCP_MAILBOX_SIZE); }

static int host_area_same(const uint8_t *mb)
{
    return memcmp(g_guard + NCP_HOST_AREA_OFF, mb + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE) == 0;
}

static int dev_area_same(const uint8_t *mb)
{
    return memcmp(g_guard + NCP_DEV_AREA_OFF, mb + NCP_DEV_AREA_OFF, NCP_DEV_AREA_SIZE) == 0;
}

static int g_own_checks;

/* Record one ownership check after a call; returns the call's result. */
static int own_check(const uint8_t *mb, int rc, int device_role, const char *call, int line)
{
    g_own_checks++;
    if (!(device_role ? host_area_same(mb) : dev_area_same(mb))) {
        g_fail++;
        fprintf(stderr, "%s:%d: %s call wrote %s: %s\n", __FILE__, line,
                device_role ? "device" : "host", device_role ? "host pages" : "page 0", call);
    }
    return rc;
}

/* Device-role call on device image `mb`: pages 1..7 must not change.
 * Host-role call on host image `mb`: page 0 must not change. The snapshot
 * is taken before the call is evaluated (comma operator sequencing). */
#define DEV(mb, call)  (guard_take(mb), own_check((mb), (call), 1, #call, __LINE__))
#define HOST(mb, call) (guard_take(mb), own_check((mb), (call), 0, #call, __LINE__))

/* ---- Fixture ------------------------------------------------------------- */

typedef struct pair {
    uint8_t dmb[NCP_MAILBOX_SIZE];   /* the device's memory */
    uint8_t hmb[NCP_MAILBOX_SIZE];   /* the host's image */
    ncp_session dev, host;
    uint32_t epoch;
} pair;

static void link_d2h(pair *p) { memcpy(p->hmb, p->dmb, NCP_DEV_AREA_SIZE); }
static void link_h2d(pair *p)
{
    memcpy(p->dmb + NCP_HOST_AREA_OFF, p->hmb + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
}

static void fill(uint8_t *p, size_t n, uint32_t seed)
{
    size_t i;
    for (i = 0; i < n; i++) {
        seed = seed * 1103515245u + 12345u;
        p[i] = (uint8_t)(seed >> 16);
    }
}

static ncp_frame mkframe(uint8_t type, uint8_t flags, uint32_t ref, uint32_t arg,
                         const char *text)
{
    ncp_frame f;
    memset(&f, 0, sizeof f);
    f.type = type;
    f.flags = flags;
    f.ref = ref;
    f.arg = arg;
    f.payload = (const uint8_t *)text;
    f.len = (uint16_t)(text ? strlen(text) : 0);
    return f;
}

/* Device commits, link carries page 0, host polls. */
static int dev_to_host(pair *p)
{
    DEV(p->dmb, ncp_commit(&p->dev));
    link_d2h(p);
    return HOST(p->hmb, ncp_host_poll(&p->host));
}

/* Host commits, link carries pages 1..7, device polls. */
static int host_to_dev(pair *p)
{
    HOST(p->hmb, ncp_commit(&p->host));
    link_h2d(p);
    return DEV(p->dmb, ncp_dev_poll(&p->dev));
}

/* Attach and exchange HELLOs. */
static void pair_up(pair *p, uint32_t dev_caps, uint32_t host_caps)
{
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, hello;

    memset(p, 0, sizeof *p);
    fill(p->dmb, sizeof p->dmb, 7);    /* heap garbage */
    fill(p->hmb, sizeof p->hmb, 8);
    p->epoch = 0x1000;

    CHECK_EQ(DEV(p->dmb, ncp_dev_init(&p->dev, p->dmb, 0xC0FFEE01u, dev_caps)), NCP_OK);
    CHECK_EQ(DEV(p->dmb, ncp_dev_poll(&p->dev)), NCP_E_DETACHED);
    link_d2h(p);
    CHECK_EQ(HOST(p->hmb, ncp_host_attach(&p->host, p->hmb, 0xC0FFEE01u, p->epoch, host_caps)), NCP_OK);
    CHECK_EQ(HOST(p->hmb, ncp_host_poll(&p->host)), NCP_E_PENDING);
    hello = mkframe(NCP_T_HELLO, 0, 0, 0, "host");
    CHECK_EQ(HOST(p->hmb, ncp_send(&p->host, &hello)), NCP_E_PENDING);

    link_h2d(p);
    CHECK_EQ(DEV(p->dmb, ncp_dev_poll(&p->dev)), NCP_NEW_PEER);
    hello = mkframe(NCP_T_HELLO, 0, 0, 0, "ipod");
    CHECK_EQ(DEV(p->dmb, ncp_send(&p->dev, &hello)), NCP_OK);
    CHECK_EQ(hello.seq, 1);
    CHECK_EQ(hello.arg, (NCP_PROTO_VERSION << 16) | dev_caps);
    CHECK_EQ(dev_to_host(p), NCP_NEW_PEER);

    CHECK_EQ(HOST(p->hmb, ncp_recv(&p->host, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.type, NCP_T_HELLO);
    CHECK_EQ(f.len, 4);
    CHECK(memcmp(f.payload, "ipod", 4) == 0);
    hello = mkframe(NCP_T_HELLO, 0, 0, 0, "host");
    CHECK_EQ(HOST(p->hmb, ncp_send(&p->host, &hello)), NCP_OK);
    CHECK_EQ(host_to_dev(p), NCP_OK);
    CHECK_EQ(DEV(p->dmb, ncp_recv(&p->dev, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.type, NCP_T_HELLO);
    CHECK_EQ(f.arg, (NCP_PROTO_VERSION << 16) | host_caps);
    CHECK_EQ(DEV(p->dmb, ncp_recv(&p->dev, buf, sizeof buf, &f)), NCP_E_EMPTY);
}

static ncp_info info(const ncp_session *s)
{
    ncp_info i;
    ncp_session_info(s, &i);
    return i;
}

/* ---- Tests --------------------------------------------------------------- */

static void test_constants(void)
{
    CHECK_EQ(NCP_MAILBOX_SIZE, NCP_PAGE_SIZE * NCP_MAILBOX_PAGES);
    CHECK_EQ(NCP_DEV_AREA_SIZE, NCP_PAGE_SIZE);
    CHECK_EQ(NCP_HOST_AREA_OFF + NCP_HOST_AREA_SIZE, NCP_MAILBOX_SIZE);
    CHECK_EQ(NCP_D2H_RING_OFF, NCP_DEV_HDR_OFF + NCP_HDR_SIZE);
    CHECK_EQ(NCP_D2H_RING_OFF + NCP_D2H_RING_SIZE, NCP_PAGE_SIZE);
    CHECK_EQ(NCP_H2D_RING_OFF, NCP_HOST_AREA_OFF);
    CHECK_EQ(NCP_H2D_RING_OFF + NCP_H2D_RING_SIZE, NCP_HOST_HDR_OFF);
    CHECK_EQ(NCP_HOST_HDR_OFF + NCP_HDR_SIZE, NCP_MAILBOX_SIZE);
    CHECK_EQ(NCP_FRAME_MAX, NCP_FRAME_HDR_SIZE + NCP_MAX_PAYLOAD);
    CHECK(NCP_FRAME_MAX <= NCP_D2H_RING_SIZE - 1);
    CHECK_EQ(NCP_HDR_CRC + 4, NCP_HDR_SIZE);
    CHECK_EQ(NCP_FRAME_CRC + 4, NCP_FRAME_HDR_SIZE);
    CHECK_EQ(ncp_info_size(), 14 * 4);
    CHECK_EQ(ncp_frame_size(), sizeof(ncp_frame));
    CHECK_EQ(ncp_session_size(), sizeof(ncp_session));
}

static void test_crc_utf8(void)
{
    const uint8_t v[] = "123456789";
    CHECK_EQ(ncp_crc32(0, v, 9), 0xCBF43926u);
    CHECK_EQ(ncp_crc32(ncp_crc32(0, v, 4), v + 4, 5), 0xCBF43926u);

    CHECK(ncp_utf8_valid((const uint8_t *)"", 0));
    CHECK(ncp_utf8_valid(NULL, 0));
    CHECK(ncp_utf8_valid((const uint8_t *)"plain ascii", 11));
    CHECK(ncp_utf8_valid((const uint8_t *)"caf\xc3\xa9 \xe2\x82\xac \xf0\x9f\x98\x80", 14));
    CHECK(!ncp_utf8_valid((const uint8_t *)"a\0b", 3));            /* NUL */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\xc3", 1));            /* truncated */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\xc0\xaf", 2));        /* overlong */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\xe0\x80\xaf", 3));    /* overlong */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\xed\xa0\x80", 3));    /* surrogate */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\xf4\x90\x80\x80", 4));/* > U+10FFFF */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\x80", 1));            /* stray continuation */
    CHECK(!ncp_utf8_valid((const uint8_t *)"\xff", 1));

    {
        const uint8_t *e = (const uint8_t *)"ab\xe2\x82\xac" "c";  /* a b EURO c */
        CHECK_EQ(ncp_utf8_cut(e, 6, 10), 6);
        CHECK_EQ(ncp_utf8_cut(e, 6, 5), 5);
        CHECK_EQ(ncp_utf8_cut(e, 6, 4), 2);
        CHECK_EQ(ncp_utf8_cut(e, 6, 3), 2);
        CHECK_EQ(ncp_utf8_cut(e, 6, 2), 2);
        CHECK_EQ(ncp_utf8_cut(e, 6, 0), 0);
    }
}

static void test_frame_codec(void)
{
    static const uint8_t types[] = {
        NCP_T_HELLO, NCP_T_PROMPT, NCP_T_TEXT_DELTA, NCP_T_END, NCP_T_ERROR,
        NCP_T_CANCEL, NCP_T_PING, NCP_T_DEBUG_INJECT, NCP_T_DEBUG_SCREENSHOT
    };
    uint8_t buf[NCP_FRAME_MAX + 8], big[NCP_MAX_PAYLOAD + 1];
    ncp_frame f, g;
    size_t i;
    int n;

    for (i = 0; i < sizeof types; i++) {
        f = mkframe(types[i], 0, 0x11223344u, 0xA5A5u + (uint32_t)i, "h\xc3\xa9llo");
        f.seq = 0xFFFFFFF0u + (uint32_t)i;
        n = ncp_frame_encode(buf, sizeof buf, &f, 0);
        CHECK_EQ(n, NCP_FRAME_HDR_SIZE + 6);
        memset(&g, 0, sizeof g);
        CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, 0), n);
        CHECK_EQ(g.type, types[i]);
        CHECK_EQ(g.flags, 0);
        CHECK_EQ(g.len, 6);
        CHECK_EQ(g.seq, f.seq);
        CHECK_EQ(g.ref, f.ref);
        CHECK_EQ(g.arg, f.arg);
        CHECK(memcmp(g.payload, f.payload, 6) == 0);

        /* zero-length payload */
        f = mkframe(types[i], 0, 1, 2, NULL);
        n = ncp_frame_encode(buf, sizeof buf, &f, 0);
        CHECK_EQ(n, NCP_FRAME_HDR_SIZE);
        CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, 0), NCP_FRAME_HDR_SIZE);
        CHECK_EQ(g.len, 0);
        CHECK_EQ(g.type, types[i]);
    }

    /* The seed binds a frame to its session: CRC-32 of le32(nonce) le32(epoch). */
    {
        const uint8_t sess[8] = { 0x78, 0x56, 0x34, 0x12, 0x01, 0x00, 0xED, 0x5E };
        uint32_t sa = ncp_frame_seed(0x12345678u, 0x5EED0001u);
        uint32_t sb = ncp_frame_seed(0x12345678u, 0x5EED0002u);
        CHECK_EQ(sa, ncp_crc32(0, sess, 8));
        f = mkframe(NCP_T_PROMPT, 0, 1, 0, "Hi");
        f.seq = 2;
        n = ncp_frame_encode(buf, sizeof buf, &f, sa);
        CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, sa), n);
        CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, sb), NCP_E_TORN);
        CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, 0), NCP_E_TORN);
        {   /* CRC == crc32(session bytes || header 0..15 || payload) */
            uint8_t all[8 + 16 + 2];
            memcpy(all, sess, 8); memcpy(all + 8, buf, 16); memcpy(all + 24, buf + 20, 2);
            CHECK_EQ(buf[16] | (buf[17] << 8) | (buf[18] << 16) | ((uint32_t)buf[19] << 24),
                     ncp_crc32(0, all, sizeof all));
        }
    }

    /* Exact layout of one frame (little-endian, offsets from the header). */
    f = mkframe(NCP_T_PROMPT, NCP_F_MORE, 0x01020304u, 0x0A0B0C0Du, "Hi");
    f.seq = 0x11121314u;
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), 22);
    CHECK_EQ(buf[0], 0x02);
    CHECK_EQ(buf[1], 0x01);
    CHECK_EQ(buf[2], 2); CHECK_EQ(buf[3], 0);
    CHECK_EQ(buf[4], 0x14); CHECK_EQ(buf[7], 0x11);
    CHECK_EQ(buf[8], 0x04); CHECK_EQ(buf[11], 0x01);
    CHECK_EQ(buf[12], 0x0D); CHECK_EQ(buf[15], 0x0A);
    CHECK_EQ(buf[20], 'H'); CHECK_EQ(buf[21], 'i');
    {
        uint32_t crc = ncp_crc32(ncp_crc32(0, buf, 16), buf + 20, 2);
        CHECK_EQ(buf[16] | (buf[17] << 8) | (buf[18] << 16) | ((uint32_t)buf[19] << 24), crc);
    }

    /* Maximum payload passes, one more byte is rejected both ways. */
    memset(big, 'x', sizeof big);
    f = mkframe(NCP_T_TEXT_DELTA, 0, 0, 0, NULL);
    f.payload = big;
    f.len = NCP_MAX_PAYLOAD;
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_FRAME_MAX);
    CHECK_EQ(ncp_frame_decode(buf, NCP_FRAME_MAX, &g, 0), NCP_FRAME_MAX);
    f.len = NCP_MAX_PAYLOAD + 1;
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_E_TOO_BIG);
    buf[2] = (NCP_MAX_PAYLOAD + 1) & 0xFF;
    buf[3] = (NCP_MAX_PAYLOAD + 1) >> 8;
    CHECK_EQ(ncp_frame_decode(buf, sizeof buf, &g, 0), NCP_E_TOO_BIG);

    /* Truncation and checksum damage read as torn. */
    f = mkframe(NCP_T_ERROR, 0, 0, NCP_ERR_BACKEND, "bad");
    n = ncp_frame_encode(buf, sizeof buf, &f, 0);
    CHECK_EQ(ncp_frame_decode(buf, (size_t)n - 1, &g, 0), NCP_E_TORN);
    CHECK_EQ(ncp_frame_decode(buf, 19, &g, 0), NCP_E_TORN);
    buf[21] ^= 1;
    CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, 0), NCP_E_TORN);

    /* Encoder rejects bad type, flags, UTF-8, small buffer. */
    f = mkframe(0x0A, 0, 0, 0, "x");
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_E_TYPE);
    f = mkframe(0, 0, 0, 0, "x");
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_E_TYPE);
    f = mkframe(NCP_T_TEXT_DELTA, NCP_F_MORE, 0, 0, "x");
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_E_FLAGS);
    f = mkframe(NCP_T_PING, 0x80, 0, 0, NULL);
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_E_FLAGS);
    f = mkframe(NCP_T_PROMPT, 0, 0, 0, "\xc3(");
    CHECK_EQ(ncp_frame_encode(buf, sizeof buf, &f, 0), NCP_E_UTF8);
    f = mkframe(NCP_T_PROMPT, 0, 0, 0, "hello");
    CHECK_EQ(ncp_frame_encode(buf, 24, &f, 0), NCP_E_ARG);

    /* Decoder reports bad type / flags / UTF-8 behind a valid checksum. */
    f = mkframe(NCP_T_PROMPT, 0, 0, 0, "ok");
    n = ncp_frame_encode(buf, sizeof buf, &f, 0);
    buf[0] = 0x0A;
    {
        uint32_t crc = ncp_crc32(ncp_crc32(0, buf, 16), buf + 20, 2);
        buf[16] = (uint8_t)crc; buf[17] = (uint8_t)(crc >> 8);
        buf[18] = (uint8_t)(crc >> 16); buf[19] = (uint8_t)(crc >> 24);
    }
    CHECK_EQ(ncp_frame_decode(buf, (size_t)n, &g, 0), NCP_E_TYPE);
    CHECK_EQ(g.type, 0x0A);
}

static void test_direction(void)
{
    CHECK_EQ(ncp_frame_check_dir(NCP_T_HELLO, 0, NCP_ROLE_DEVICE), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_HELLO, 0, NCP_ROLE_HOST), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_PROMPT, NCP_F_MORE, NCP_ROLE_DEVICE), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_PROMPT, 0, NCP_ROLE_HOST), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_TEXT_DELTA, 0, NCP_ROLE_HOST), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_TEXT_DELTA, 0, NCP_ROLE_DEVICE), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_END, 0, NCP_ROLE_DEVICE), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_ERROR, 0, NCP_ROLE_DEVICE), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_ERROR, 0, NCP_ROLE_HOST), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_CANCEL, 0, NCP_ROLE_HOST), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_PING, NCP_F_REPLY, NCP_ROLE_HOST), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_DEBUG_INJECT, NCP_F_MORE, NCP_ROLE_HOST), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_DEBUG_INJECT, 0, NCP_ROLE_DEVICE), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_DEBUG_SCREENSHOT, 0, NCP_ROLE_HOST), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_DEBUG_SCREENSHOT, NCP_F_REPLY, NCP_ROLE_HOST), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_DEBUG_SCREENSHOT, NCP_F_REPLY, NCP_ROLE_DEVICE), NCP_OK);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_DEBUG_SCREENSHOT, 0, NCP_ROLE_DEVICE), NCP_E_DIR);
    CHECK_EQ(ncp_frame_check_dir(NCP_T_END, NCP_F_MORE, NCP_ROLE_HOST), NCP_E_FLAGS);
    CHECK_EQ(ncp_frame_check_dir(0x7F, 0, NCP_ROLE_HOST), NCP_E_TYPE);
}

static void test_seq(void)
{
    uint32_t exp = 1, gap = 99;

    CHECK_EQ(ncp_seq_check(&exp, 1, &gap), NCP_SEQ_OK);
    CHECK_EQ(exp, 2); CHECK_EQ(gap, 0);
    CHECK_EQ(ncp_seq_check(&exp, 1, &gap), NCP_SEQ_DUP);      /* duplicate */
    CHECK_EQ(exp, 2);
    CHECK_EQ(ncp_seq_check(&exp, 5, &gap), NCP_SEQ_GAP);      /* 2,3,4 missing */
    CHECK_EQ(gap, 3); CHECK_EQ(exp, 6);
    CHECK_EQ(ncp_seq_check(&exp, 3, &gap), NCP_SEQ_DUP);      /* late, older */
    CHECK_EQ(exp, 6);

    exp = 0xFFFFFFFFu;                                         /* wrap */
    CHECK_EQ(ncp_seq_check(&exp, 0xFFFFFFFFu, NULL), NCP_SEQ_OK);
    CHECK_EQ(exp, 0);
    CHECK_EQ(ncp_seq_check(&exp, 0, NULL), NCP_SEQ_OK);
    CHECK_EQ(exp, 1);
    CHECK_EQ(ncp_seq_check(&exp, 0xFFFFFFFFu, NULL), NCP_SEQ_DUP);
    exp = 0xFFFFFFFEu;
    CHECK_EQ(ncp_seq_check(&exp, 2, &gap), NCP_SEQ_GAP);      /* FFFFFFFE, FFFFFFFF, 0, 1 missing */
    CHECK_EQ(gap, 4); CHECK_EQ(exp, 3);
    CHECK_EQ(ncp_seq_check(NULL, 1, NULL), NCP_E_ARG);
}

static void test_ring_math(void)
{
    CHECK_EQ(ncp_ring_used(0, 0, 448), 0);
    CHECK_EQ(ncp_ring_free(0, 0, 448), 447);
    CHECK_EQ(ncp_ring_used(10, 440, 448), 18);
    CHECK_EQ(ncp_ring_free(439, 440, 448), 0);
}

/* Every frame type crosses the link in its legal direction. */
static void test_round_trip_all_types(void)
{
    static pair p;
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f;
    struct { uint8_t type, flags; uint32_t ref, arg; const char *text; int from_dev; } t[] = {
        { NCP_T_PROMPT, NCP_F_MORE, 1, 0, "What is ", 1 },
        { NCP_T_PROMPT, 0, 1, 0, "the time?", 1 },
        { NCP_T_TEXT_DELTA, 0, 1, 0, "It is ", 0 },
        { NCP_T_TEXT_DELTA, 0, 1, 0, "noon.", 0 },
        { NCP_T_END, 0, 1, NCP_END_OK, NULL, 0 },
        { NCP_T_ERROR, 0, 2, NCP_ERR_BACKEND, "backend down", 0 },
        { NCP_T_ERROR, 0, 0, NCP_ERR_PROTOCOL, "bad frame", 1 },
        { NCP_T_CANCEL, 0, 2, 0, NULL, 1 },
        { NCP_T_PING, 0, 77, 0, NULL, 0 },
        { NCP_T_PING, NCP_F_REPLY, 77, 0, NULL, 1 },
        { NCP_T_PING, 0, 78, 0, NULL, 1 },
        { NCP_T_PING, NCP_F_REPLY, 78, 0, NULL, 0 },
        { NCP_T_DEBUG_INJECT, NCP_F_MORE, 0, 0, "Hello ", 0 },
        { NCP_T_DEBUG_INJECT, 0, 0, NCP_INJECT_SEND, "there", 0 },
        { NCP_T_DEBUG_SCREENSHOT, 0, 5, 0, NULL, 0 },
        { NCP_T_DEBUG_SCREENSHOT, NCP_F_REPLY, 5, 0, "/Data/shot.png", 1 },
        { NCP_T_HELLO, 0, 0, 0, "again", 1 },
    };
    size_t i;
    uint32_t dseq = 2, hseq = 2;

    pair_up(&p, NCP_CAP_DEBUG_INJECT | NCP_CAP_DEBUG_SCREENSHOT, 0);
    for (i = 0; i < sizeof t / sizeof t[0]; i++) {
        ncp_frame s = mkframe(t[i].type, t[i].flags, t[i].ref, t[i].arg, t[i].text);
        if (t[i].from_dev) {
            CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
            CHECK_EQ(s.seq, dseq++);
            CHECK_EQ(dev_to_host(&p), NCP_OK);
            CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
        } else {
            CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
            CHECK_EQ(s.seq, hseq++);
            CHECK_EQ(host_to_dev(&p), NCP_OK);
            CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
        }
        CHECK_EQ(f.type, t[i].type);
        CHECK_EQ(f.flags, t[i].flags);
        CHECK_EQ(f.ref, t[i].ref);
        CHECK_EQ(f.seq, s.seq);
        if (t[i].type != NCP_T_HELLO)
            CHECK_EQ(f.arg, t[i].arg);
        CHECK_EQ(f.len, t[i].text ? strlen(t[i].text) : 0);
        if (t[i].text)
            CHECK(memcmp(f.payload, t[i].text, f.len) == 0);
    }
    CHECK_EQ(info(&p.dev).heartbeat > 1, 1);
    CHECK_EQ(info(&p.host).peer_heartbeat, info(&p.dev).heartbeat);
    CHECK_EQ(info(&p.dev).peer_heartbeat, info(&p.host).heartbeat);
}

/* Many frames of varying size, both rings wrap many times. */
static void test_wraparound(void)
{
    static pair p;
    uint8_t buf[NCP_FRAME_MAX], text[NCP_MAX_PAYLOAD];
    ncp_frame f, s;
    uint32_t i, sent_bytes = 0, rx_bytes = 0, wraps_d = 0, wraps_h = 0, prev_d = 0, prev_h = 0;

    pair_up(&p, 0, 0);
    for (i = 0; i < 400; i++) {
        uint16_t n = (uint16_t)((i * 37u) % (NCP_MAX_PAYLOAD + 1));
        uint32_t k;
        for (k = 0; k < n; k++)
            text[k] = (uint8_t)('a' + (i + k) % 26);

        s = mkframe(NCP_T_PROMPT, 0, i, 0, NULL);
        s.payload = text; s.len = n;
        CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
        CHECK_EQ(dev_to_host(&p), NCP_OK);
        CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
        CHECK_EQ(f.len, n); CHECK_EQ(f.ref, i);
        CHECK(n == 0 || memcmp(f.payload, text, n) == 0);
        CHECK_EQ(host_to_dev(&p), NCP_OK);       /* publish host tail */

        s = mkframe(NCP_T_TEXT_DELTA, 0, i, 0, NULL);
        s.payload = text; s.len = n;
        CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
        CHECK_EQ(host_to_dev(&p), NCP_OK);
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
        CHECK_EQ(f.len, n); CHECK_EQ(f.ref, i);
        CHECK(n == 0 || memcmp(f.payload, text, n) == 0);
        CHECK_EQ(dev_to_host(&p), NCP_OK);       /* publish device tail */

        sent_bytes += n; rx_bytes += f.len;
        if (p.dev.tx_head < prev_d) wraps_d++;
        if (p.host.tx_head < prev_h) wraps_h++;
        prev_d = p.dev.tx_head; prev_h = p.host.tx_head;
    }
    CHECK_EQ(sent_bytes, rx_bytes);
    CHECK(wraps_d > 50);
    CHECK(wraps_h > 10);
}

/* A full ring rejects the frame, writes nothing, and keeps the queue intact. */
static void test_full_ring(void)
{
    static pair p;
    static uint8_t before[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX], text[NCP_MAX_PAYLOAD];
    ncp_frame f, s;
    uint32_t sent = 0, got = 0, seq_before;
    int r;

    pair_up(&p, 0, 0);

    /* Device to host: 448-byte ring, 100-byte payloads (120-byte frames). */
    memset(text, 'd', sizeof text);
    for (;;) {
        s = mkframe(NCP_T_PROMPT, NCP_F_MORE, 9, 0, NULL);
        text[0] = (uint8_t)('0' + sent);
        s.payload = text; s.len = 100;
        memcpy(before, p.dmb, sizeof before);
        seq_before = p.dev.tx_seq;
        r = DEV(p.dmb, ncp_send(&p.dev, &s));
        if (r == NCP_E_FULL)
            break;
        CHECK_EQ(r, NCP_OK);
        sent++;
    }
    CHECK_EQ(sent, 3);                       /* 3 * 120 = 360, a 4th needs 480 > 447 */
    CHECK(memcmp(before, p.dmb, sizeof before) == 0);
    CHECK_EQ(p.dev.tx_seq, seq_before);
    CHECK_EQ(s.seq, 0);                     /* not assigned on failure */
    CHECK_EQ(info(&p.dev).tx_free, NCP_D2H_RING_SIZE - 1 - 3 * 120);
    s.len = (uint16_t)(info(&p.dev).tx_free - NCP_FRAME_HDR_SIZE);   /* exactly fills it */
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    CHECK_EQ(info(&p.dev).tx_free, 0);
    s.len = 0;
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_E_FULL);

    CHECK_EQ(dev_to_host(&p), NCP_OK);
    while ((r = HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f))) == NCP_OK) {
        CHECK_EQ(f.payload[0], '0' + got);
        got++;
    }
    CHECK_EQ(r, NCP_E_EMPTY);
    CHECK_EQ(got, 4);
    /* Until the host publishes its tail the device still sees a full ring. */
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_E_FULL);
    CHECK_EQ(host_to_dev(&p), NCP_OK);
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);

    /* Host to device: fill the 3520-byte ring with max frames. */
    memset(text, 'h', sizeof text);
    sent = 0;
    for (;;) {
        s = mkframe(NCP_T_TEXT_DELTA, 0, 9, 0, NULL);
        s.payload = text; s.len = NCP_MAX_PAYLOAD;
        memcpy(before, p.hmb, sizeof before);
        r = HOST(p.hmb, ncp_send(&p.host, &s));
        if (r == NCP_E_FULL)
            break;
        CHECK_EQ(r, NCP_OK);
        sent++;
    }
    CHECK_EQ(sent, (NCP_H2D_RING_SIZE - 1) / NCP_FRAME_MAX);
    CHECK(memcmp(before, p.hmb, sizeof before) == 0);
    CHECK_EQ(host_to_dev(&p), NCP_OK);
    got = 0;
    while ((r = DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f))) == NCP_OK) {
        CHECK_EQ(f.len, NCP_MAX_PAYLOAD);
        CHECK_EQ(f.payload[NCP_MAX_PAYLOAD - 1], 'h');
        got++;
    }
    CHECK_EQ(got, sent);
}

/* Torn reads: any byte-wise mix of the old and new page yields either the
 * old state or the new state. */
static int g_torn_new, g_torn_old;

static void torn_host_reads(pair *p, const uint8_t *oldp, const uint8_t *newp,
                            const uint8_t *mask, const char *expect)
{
    static ncp_session h;
    static uint8_t img[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f;
    int i, r, nf = 0;

    memcpy(img, p->hmb, sizeof img);
    h = p->host;
    h.mb = img;
    for (i = 0; i < NCP_PAGE_SIZE; i++)
        img[i] = mask[i] ? newp[i] : oldp[i];
    r = ncp_host_poll(&h);
    CHECK(r == NCP_OK || r == NCP_E_TORN);
    while ((r = ncp_recv(&h, buf, sizeof buf, &f)) == NCP_OK) {
        CHECK_EQ(f.len, strlen(expect));
        CHECK(memcmp(f.payload, expect, f.len) == 0);
        nf++;
    }
    CHECK(r == NCP_E_EMPTY || r == NCP_E_TORN);
    CHECK(nf <= 1);
    if (nf) g_torn_new++; else g_torn_old++;
    /* Never partial: either the frame is delivered whole, or nothing moved. */
    CHECK(nf == 1 || h.rx_tail == p->host.rx_tail);
}

static void torn_dev_reads(pair *p, const uint8_t *oldp, const uint8_t *newp,
                           const uint8_t *mask, size_t n, const char *expect)
{
    static ncp_session d;
    static uint8_t img[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f;
    size_t i;
    int r, nf = 0;

    memcpy(img, p->dmb, sizeof img);
    d = p->dev;
    d.mb = img;
    for (i = 0; i < n; i++)
        img[NCP_HOST_AREA_OFF + i] = mask[i] ? newp[i] : oldp[i];
    r = ncp_dev_poll(&d);
    CHECK(r == NCP_OK || r == NCP_E_TORN);
    while ((r = ncp_recv(&d, buf, sizeof buf, &f)) == NCP_OK) {
        CHECK_EQ(f.len, strlen(expect));
        CHECK(memcmp(f.payload, expect, f.len) == 0);
        nf++;
    }
    CHECK(r == NCP_E_EMPTY || r == NCP_E_TORN);
    CHECK(nf <= 1);
    if (nf) g_torn_new++; else g_torn_old++;
    CHECK(nf == 1 || d.rx_tail == p->dev.rx_tail);
}

static void test_torn_reads(void)
{
    static pair p;
    static uint8_t oldp[NCP_HOST_AREA_SIZE], newp[NCP_HOST_AREA_SIZE], mask[NCP_HOST_AREA_SIZE];
    const char *msg = "a torn read must never show a mix of two states";
    ncp_frame s;
    int k, trial;

    pair_up(&p, 0, 0);
    /* Push the device ring head near the end so the new frame wraps. */
    {
        uint8_t buf[NCP_FRAME_MAX];
        ncp_frame f;
        int i;
        for (i = 0; i < 6; i++) {
            s = mkframe(NCP_T_PING, 0, (uint32_t)i, 0, "padding-padding-padding-padding-padding-padding");
            CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
            CHECK_EQ(dev_to_host(&p), NCP_OK);
            CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
            CHECK_EQ(host_to_dev(&p), NCP_OK);
        }
    }

    /* Device side writes; host reads page 0 while it changes. */
    DEV(p.dmb, ncp_commit(&p.dev));
    memcpy(oldp, p.dmb, NCP_PAGE_SIZE);
    s = mkframe(NCP_T_PROMPT, 0, 3, 0, msg);
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    DEV(p.dmb, ncp_commit(&p.dev));
    memcpy(newp, p.dmb, NCP_PAGE_SIZE);
    g_torn_new = g_torn_old = 0;
    for (k = 0; k <= NCP_PAGE_SIZE; k++) {
        int i;
        for (i = 0; i < NCP_PAGE_SIZE; i++) mask[i] = i < k;    /* new prefix */
        torn_host_reads(&p, oldp, newp, mask, msg);
        for (i = 0; i < NCP_PAGE_SIZE; i++) mask[i] = i >= k;   /* new suffix */
        torn_host_reads(&p, oldp, newp, mask, msg);
    }
    for (trial = 0; trial < 2000; trial++) {
        int i;
        fill(mask, NCP_PAGE_SIZE, (uint32_t)trial);
        for (i = 0; i < NCP_PAGE_SIZE; i++) mask[i] &= 1;
        torn_host_reads(&p, oldp, newp, mask, msg);
    }
    CHECK(g_torn_new > 0);
    CHECK(g_torn_old > 0);

    /* Host side writes; device reads pages 1..7 while they change. */
    HOST(p.hmb, ncp_commit(&p.host));
    link_h2d(&p);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
    memcpy(oldp, p.hmb + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    s = mkframe(NCP_T_TEXT_DELTA, 0, 3, 0, msg);
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    HOST(p.hmb, ncp_commit(&p.host));
    memcpy(newp, p.hmb + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    g_torn_new = g_torn_old = 0;
    for (k = 0; k <= NCP_HOST_AREA_SIZE; k += 7) {
        int i;
        for (i = 0; i < NCP_HOST_AREA_SIZE; i++) mask[i] = i < k;
        torn_dev_reads(&p, oldp, newp, mask, NCP_HOST_AREA_SIZE, msg);
        for (i = 0; i < NCP_HOST_AREA_SIZE; i++) mask[i] = i >= k;
        torn_dev_reads(&p, oldp, newp, mask, NCP_HOST_AREA_SIZE, msg);
    }
    /* Sector-granular tears: any subset of the 7 host sectors is new. */
    for (trial = 0; trial < 128; trial++) {
        int i;
        for (i = 0; i < NCP_HOST_AREA_SIZE; i++) mask[i] = (uint8_t)((trial >> (i / NCP_PAGE_SIZE)) & 1);
        torn_dev_reads(&p, oldp, newp, mask, NCP_HOST_AREA_SIZE, msg);
    }
    for (trial = 0; trial < 1000; trial++) {
        int i;
        fill(mask, NCP_HOST_AREA_SIZE, (uint32_t)trial + 9000u);
        for (i = 0; i < NCP_HOST_AREA_SIZE; i++) mask[i] &= 1;
        torn_dev_reads(&p, oldp, newp, mask, NCP_HOST_AREA_SIZE, msg);
    }
    CHECK(g_torn_new > 0);
    CHECK(g_torn_old > 0);
}

/* A frame that stays torn across polls is reported as corrupt. */
static void test_persistent_torn(void)
{
    static pair p;
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;
    int i;

    pair_up(&p, 0, 0);
    s = mkframe(NCP_T_PROMPT, 0, 1, 0, "hello");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    DEV(p.dmb, ncp_commit(&p.dev));
    p.dmb[NCP_D2H_RING_OFF + p.host.rx_tail + NCP_FRAME_HDR_SIZE] ^= 0x01;  /* damage payload */
    link_d2h(&p);
    for (i = 0; i < NCP_TORN_RETRIES; i++) {
        CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_OK);
        CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_E_TORN);
        CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_E_TORN);  /* same poll: not counted twice */
    }
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_OK);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_E_CORRUPT);
}

static void test_magic_nonce(void)
{
    static pair p;
    static uint8_t junk[NCP_MAILBOX_SIZE];
    static ncp_session h2;
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;

    pair_up(&p, 0, 0);
    CHECK_EQ(ncp_mailbox_check(p.hmb, 0), NCP_OK);
    CHECK_EQ(ncp_mailbox_check(p.hmb, 0xC0FFEE01u), NCP_OK);
    CHECK_EQ(ncp_mailbox_check(p.hmb, 0xC0FFEE02u), NCP_E_NONCE);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE01u, NULL), NCP_OK);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE02u, NULL), NCP_E_NONCE);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0, NULL), NCP_E_ARG);
    fill(junk, sizeof junk, 3);
    CHECK_EQ(ncp_mailbox_check(junk, 0), NCP_E_MAGIC);             /* garbage */
    CHECK_EQ(ncp_host_write_ok(junk, 0xC0FFEE01u, NULL), NCP_E_MAGIC);
    /* Magic intact but checksum broken: a torn read, retry. */
    memcpy(junk, p.hmb, NCP_PAGE_SIZE);
    junk[NCP_HDR_HEARTBEAT] ^= 0x40;
    CHECK_EQ(ncp_mailbox_check(junk, 0), NCP_E_TORN);
    CHECK_EQ(ncp_host_write_ok(junk, 0xC0FFEE01u, NULL), NCP_OK);

    /* Wrong nonce at attach; same epoch as already acknowledged. */
    memcpy(junk, p.hmb, sizeof junk);
    CHECK_EQ(HOST(junk, ncp_host_attach(&h2, junk, 0xC0FFEE02u, 0x2000, 0)), NCP_E_NONCE);
    CHECK_EQ(HOST(junk, ncp_host_attach(&h2, junk, 0xC0FFEE01u, p.epoch, 0)), NCP_E_ARG);
    CHECK_EQ(HOST(junk, ncp_host_attach(&h2, junk, 0xC0FFEE01u, 0, 0)), NCP_E_ARG);

    /* Stale magic: the app tore the mailbox down. */
    DEV(p.dmb, (ncp_dev_teardown(&p.dev), 0));
    {
        int i, zero = 1;
        for (i = 0; i < NCP_PAGE_SIZE; i++) zero &= p.dmb[i] == 0;
        CHECK(zero);
    }
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_MAGIC);
    CHECK_EQ(ncp_mailbox_check(p.hmb, 0), NCP_E_MAGIC);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE01u, NULL), NCP_E_MAGIC);
    /* Cleared magic with an intact checksum (magic cleared, rest not yet). */
    {
        static pair q;
        uint8_t h[NCP_HDR_SIZE];
        uint32_t crc;
        pair_up(&q, 0, 0);
        memcpy(h, q.dmb, NCP_HDR_SIZE);
        memset(h, 0, 4);
        crc = ncp_crc32(0, h, NCP_HDR_CRC);
        h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
        memcpy(q.hmb, h, NCP_HDR_SIZE);
        CHECK_EQ(HOST(q.hmb, ncp_host_poll(&q.host)), NCP_E_MAGIC);
        CHECK_EQ(ncp_mailbox_check(q.hmb, 0), NCP_E_MAGIC);
    }

    /* The app relaunched at the same address with a new nonce. */
    pair_up(&p, 0, 0);
    CHECK_EQ(DEV(p.dmb, ncp_dev_init(&p.dev, p.dmb, 0xBEEF0002u, 0)), NCP_OK);
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_NONCE);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE01u, NULL), NCP_E_NONCE);
    /* The new app instance ignores the old host's header (wrong nonce). */
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_DETACHED);
    CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_DETACHED);
    s = mkframe(NCP_T_HELLO, 0, 0, 0, NULL);
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_E_DETACHED);

    /* Version mismatch in a checksummed header. */
    {
        static pair q;
        uint8_t *h;
        uint32_t crc;
        pair_up(&q, 0, 0);
        h = q.hmb;
        h[NCP_HDR_VERSION] = 2;
        crc = ncp_crc32(0, h, NCP_HDR_CRC);
        h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
        CHECK_EQ(HOST(q.hmb, ncp_host_poll(&q.host)), NCP_E_VERSION);
    }
}

/* A valid frame with an unexpected sequence number at the read position is
 * a stale read or a broken writer: it is not consumed (torn), and after
 * NCP_TORN_RETRIES polls the session is corrupt. Covers duplicate and gap. */
static void seq_case(uint32_t forced_seq, uint32_t good_frames)
{
    static pair p;
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;
    uint32_t i, tail;

    pair_up(&p, 0, 0);
    for (i = 0; i < good_frames; i++) {
        s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "good");
        CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    }
    p.host.tx_seq = forced_seq;
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "bad seq");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    CHECK_EQ(host_to_dev(&p), NCP_OK);
    for (i = 0; i < good_frames; i++)
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
    tail = p.dev.rx_tail;
    for (i = 0; i < NCP_TORN_RETRIES; i++) {
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_TORN);
        CHECK_EQ(p.dev.rx_tail, tail);                       /* not consumed */
        CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
    }
    CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_CORRUPT);
    CHECK_EQ(p.dev.rx_tail, tail);
    CHECK_EQ(info(&p.dev).rx_seq, 2 + good_frames);
    CHECK_EQ(info(&p.dev).rx_torn, NCP_TORN_RETRIES + 1);
}

static void test_seq_through_ring(void)
{
    seq_case(2, 1);        /* duplicate of the frame just delivered */
    seq_case(1, 3);        /* older */
    seq_case(7, 1);        /* gap: 3..6 missing */
    seq_case(0x80000000u, 0);
}

/* Reviewer scenario 1: the reader sees the producer's NEW header but OLD
 * ring bytes at the new frame's position, and those bytes hold a valid frame
 * of this session from the previous lap. Frame sizes divide the ring so the
 * positions line up. Old or new state, never a mix. */
static void test_stale_lap_d2h(void)
{
    static pair p;
    static uint8_t oldp[NCP_PAGE_SIZE], newp[NCP_PAGE_SIZE], img[NCP_MAILBOX_SIZE];
    static ncp_session h;
    uint8_t buf[NCP_FRAME_MAX], tmp[NCP_FRAME_MAX];
    ncp_frame f, s, g;
    uint32_t i, k, pos, tail;

    CHECK_EQ(NCP_D2H_RING_SIZE % 28, 0);
    pair_up(&p, 0, 0);
    for (i = 0; i < 40; i++) {                            /* 28-byte frames, 2.5 laps */
        s = mkframe(NCP_T_PROMPT, 0, i + 1, 0, "oldprmpt");
        CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
        CHECK_EQ(dev_to_host(&p), NCP_OK);
        CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
        CHECK_EQ(host_to_dev(&p), NCP_OK);
    }
    DEV(p.dmb, ncp_commit(&p.dev));
    memcpy(oldp, p.dmb, sizeof oldp);
    pos = p.dev.tx_head;
    s = mkframe(NCP_T_PROMPT, 0, 99, 0, "new!new!");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    DEV(p.dmb, ncp_commit(&p.dev));
    memcpy(newp, p.dmb, sizeof newp);

    /* Precondition: the old bytes at pos are a valid frame of this session. */
    for (k = 0; k < 28; k++)
        tmp[k] = oldp[NCP_D2H_RING_OFF + (pos + k) % NCP_D2H_RING_SIZE];
    CHECK_EQ(ncp_frame_decode(tmp, 28, &g, p.dev.seed), 28);
    CHECK_EQ(g.seq, s.seq - 16);

    /* New header over old ring bytes. */
    link_d2h(&p);
    memcpy(img, p.hmb, sizeof img);
    memcpy(img, oldp, NCP_PAGE_SIZE);
    memcpy(img, newp, NCP_HDR_SIZE);
    h = p.host;
    h.mb = img;
    tail = h.rx_tail;
    CHECK_EQ(HOST(img, ncp_host_poll(&h)), NCP_OK);
    CHECK_EQ(HOST(img, ncp_recv(&h, buf, sizeof buf, &f)), NCP_E_TORN);
    CHECK_EQ(h.rx_tail, tail);
    /* The true page on the next poll delivers the new frame. */
    memcpy(img, newp, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(img, ncp_host_poll(&h)), NCP_OK);
    CHECK_EQ(HOST(img, ncp_recv(&h, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.seq, s.seq);
    CHECK_EQ(f.ref, 99);
    CHECK(memcmp(f.payload, "new!new!", 8) == 0);
}

static void test_stale_lap_h2d(void)
{
    static pair p;
    static uint8_t olda[NCP_HOST_AREA_SIZE], newa[NCP_HOST_AREA_SIZE], img[NCP_MAILBOX_SIZE];
    static ncp_session d;
    uint8_t buf[NCP_FRAME_MAX], tmp[NCP_FRAME_MAX];
    ncp_frame f, s, g;
    uint32_t i, k, pos, tail;

    CHECK_EQ(NCP_H2D_RING_SIZE % 22, 0);
    pair_up(&p, 0, 0);
    for (i = 0; i < 400; i++) {                           /* 22-byte frames, 2.5 laps */
        s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "ol");
        CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
        CHECK_EQ(host_to_dev(&p), NCP_OK);
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
        CHECK_EQ(dev_to_host(&p), NCP_OK);
    }
    HOST(p.hmb, ncp_commit(&p.host));
    link_h2d(&p);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
    memcpy(olda, p.hmb + NCP_HOST_AREA_OFF, sizeof olda);
    pos = p.host.tx_head;
    s = mkframe(NCP_T_TEXT_DELTA, 0, 2, 0, "nw");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    HOST(p.hmb, ncp_commit(&p.host));
    memcpy(newa, p.hmb + NCP_HOST_AREA_OFF, sizeof newa);

    for (k = 0; k < 22; k++)
        tmp[k] = olda[(pos + k) % NCP_H2D_RING_SIZE];
    CHECK_EQ(ncp_frame_decode(tmp, 22, &g, p.host.seed), 22);
    CHECK_EQ(g.seq, s.seq - 160);

    memcpy(img, p.dmb, sizeof img);
    memcpy(img + NCP_HOST_AREA_OFF, olda, sizeof olda);
    memcpy(img + NCP_HOST_HDR_OFF, newa + (NCP_HOST_HDR_OFF - NCP_HOST_AREA_OFF), NCP_HDR_SIZE);
    d = p.dev;
    d.mb = img;
    tail = d.rx_tail;
    CHECK_EQ(DEV(img, ncp_dev_poll(&d)), NCP_OK);
    CHECK_EQ(DEV(img, ncp_recv(&d, buf, sizeof buf, &f)), NCP_E_TORN);
    CHECK_EQ(d.rx_tail, tail);
    memcpy(img + NCP_HOST_AREA_OFF, newa, sizeof newa);
    CHECK_EQ(DEV(img, ncp_dev_poll(&d)), NCP_OK);
    CHECK_EQ(DEV(img, ncp_recv(&d, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.seq, s.seq);
    CHECK_EQ(f.ref, 2);
}

/* Reviewer scenarios 2 and 3: after a daemon restart, the new frame's
 * position still holds a valid frame of the previous host epoch. Pass 0:
 * the torn read hits the device HELLO; pass 1: after a clean HELLO
 * exchange, it hits PROMPT xid 1. */
static void test_old_epoch_d2h(void)
{
    static pair p;
    static ncp_session h2, h;
    static uint8_t img[NCP_MAILBOX_SIZE], oldp[NCP_PAGE_SIZE], newp[NCP_PAGE_SIZE];
    uint8_t buf[NCP_FRAME_MAX], tmp[NCP_FRAME_MAX];
    ncp_frame f, s, g;
    uint32_t i, k, pos, old_seed;
    int pass, r;

    for (pass = 0; pass < 2; pass++) {
        pair_up(&p, 0, 0);
        old_seed = p.dev.seed;
        for (i = 0; i < 30; i++) {
            s = mkframe(NCP_T_PROMPT, 0, i + 1, 0, "oldprmpt");
            CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
            CHECK_EQ(dev_to_host(&p), NCP_OK);
            CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
            CHECK_EQ(host_to_dev(&p), NCP_OK);
        }
        DEV(p.dmb, ncp_commit(&p.dev));
        /* Daemon restart. */
        memcpy(img, p.dmb, sizeof img);
        CHECK_EQ(HOST(img, ncp_host_attach(&h2, img, 0xC0FFEE01u, 0x2000, 0)), NCP_OK);
        memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
        CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
        CHECK(p.dev.seed != old_seed);
        if (pass == 1) {
            s = mkframe(NCP_T_HELLO, 0, 0, 0, "ipodipod");
            CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
            DEV(p.dmb, ncp_commit(&p.dev));
            memcpy(img, p.dmb, NCP_PAGE_SIZE);
            CHECK_EQ(HOST(img, ncp_host_poll(&h2)), NCP_NEW_PEER);
            CHECK_EQ(HOST(img, ncp_recv(&h2, buf, sizeof buf, &f)), NCP_OK);
            s = mkframe(NCP_T_HELLO, 0, 0, 0, "host");
            CHECK_EQ(HOST(img, ncp_send(&h2, &s)), NCP_OK);
            HOST(img, ncp_commit(&h2));
            memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
            CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
            CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
        }
        DEV(p.dmb, ncp_commit(&p.dev));
        memcpy(oldp, p.dmb, sizeof oldp);
        pos = p.dev.tx_head;
        s = pass ? mkframe(NCP_T_PROMPT, 0, 1, 0, "new!new!")
                 : mkframe(NCP_T_HELLO, 0, 0, 0, "ipodipod");
        CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
        DEV(p.dmb, ncp_commit(&p.dev));
        memcpy(newp, p.dmb, sizeof newp);

        /* Precondition: an old-epoch frame sits at pos, valid under the old seed only. */
        for (k = 0; k < 28; k++)
            tmp[k] = oldp[NCP_D2H_RING_OFF + (pos + k) % NCP_D2H_RING_SIZE];
        CHECK_EQ(ncp_frame_decode(tmp, 28, &g, old_seed), 28);
        CHECK_EQ(g.type, NCP_T_PROMPT);
        CHECK_EQ(ncp_frame_decode(tmp, 28, &g, p.dev.seed), NCP_E_TORN);

        h = h2;
        memcpy(img, oldp, NCP_PAGE_SIZE);
        memcpy(img, newp, NCP_HDR_SIZE);
        r = HOST(img, ncp_host_poll(&h));
        CHECK(r == NCP_OK || r == NCP_NEW_PEER);
        CHECK_EQ(HOST(img, ncp_recv(&h, buf, sizeof buf, &f)), NCP_E_TORN);
        memcpy(img, newp, NCP_PAGE_SIZE);
        CHECK_EQ(HOST(img, ncp_host_poll(&h)), NCP_OK);
        CHECK_EQ(HOST(img, ncp_recv(&h, buf, sizeof buf, &f)), NCP_OK);
        CHECK_EQ(f.type, s.type);
        CHECK_EQ(f.seq, pass ? 2 : 1);
        CHECK(memcmp(f.payload, s.payload, s.len) == 0);
    }
}

static void test_old_epoch_h2d(void)
{
    static pair p;
    static ncp_session h2, d;
    static uint8_t img[NCP_MAILBOX_SIZE], olda[NCP_HOST_AREA_SIZE];
    uint8_t buf[NCP_FRAME_MAX], tmp[NCP_FRAME_MAX];
    ncp_frame f, s, g;
    uint32_t i, k, pos, old_seed;

    pair_up(&p, 0, 0);
    old_seed = p.host.seed;
    for (i = 0; i < 200; i++) {                           /* 22-byte frames */
        s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "ol");
        CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
        CHECK_EQ(host_to_dev(&p), NCP_OK);
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
        CHECK_EQ(dev_to_host(&p), NCP_OK);
    }
    /* Device memory still holds the old host's frames. */
    memcpy(olda, p.dmb + NCP_HOST_AREA_OFF, sizeof olda);
    /* Daemon restart, normal handshake. */
    memcpy(img, p.dmb, sizeof img);
    CHECK_EQ(HOST(img, ncp_host_attach(&h2, img, 0xC0FFEE01u, 0x2000, 0)), NCP_OK);
    memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
    s = mkframe(NCP_T_HELLO, 0, 0, 0, "ipod");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    DEV(p.dmb, ncp_commit(&p.dev));
    memcpy(img, p.dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(img, ncp_host_poll(&h2)), NCP_NEW_PEER);
    pos = h2.tx_head;
    s = mkframe(NCP_T_HELLO, 0, 0, 0, "hi");              /* 22 bytes, on an old frame boundary */
    CHECK_EQ(HOST(img, ncp_send(&h2, &s)), NCP_OK);
    HOST(img, ncp_commit(&h2));

    for (k = 0; k < 22; k++)
        tmp[k] = olda[(pos + k) % NCP_H2D_RING_SIZE];
    CHECK_EQ(ncp_frame_decode(tmp, 22, &g, old_seed), 22);
    CHECK_EQ(ncp_frame_decode(tmp, 22, &g, h2.seed), NCP_E_TORN);

    /* Device sees the new host header over the old host's ring bytes. */
    d = p.dev;
    memcpy(p.dmb + NCP_HOST_AREA_OFF, olda, sizeof olda);
    memcpy(p.dmb + NCP_HOST_HDR_OFF, img + NCP_HOST_HDR_OFF, NCP_HDR_SIZE);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&d)), NCP_OK);
    CHECK_EQ(DEV(p.dmb, ncp_recv(&d, buf, sizeof buf, &f)), NCP_E_TORN);
    memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&d)), NCP_OK);
    CHECK_EQ(DEV(p.dmb, ncp_recv(&d, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.type, NCP_T_HELLO);
    CHECK_EQ(f.seq, 1);
}

/* A replaced host that writes its header once more is not re-adopted. */
static void test_retired_epoch(void)
{
    static pair p;
    static ncp_session h2;
    static uint8_t img[NCP_MAILBOX_SIZE], old_area[NCP_HOST_AREA_SIZE];
    uint32_t e;

    pair_up(&p, 0, 0);
    HOST(p.hmb, ncp_commit(&p.host));
    memcpy(old_area, p.hmb + NCP_HOST_AREA_OFF, sizeof old_area);
    for (e = 0; e < NCP_RETIRED_EPOCHS; e++) {
        memcpy(img, p.dmb, sizeof img);
        CHECK_EQ(HOST(img, ncp_host_attach(&h2, img, 0xC0FFEE01u, 0x3000 + e, 0)), NCP_OK);
        memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
        CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
        DEV(p.dmb, ncp_commit(&p.dev));
        /* The first host writes again: ignored, the device stays with the new one. */
        memcpy(p.dmb + NCP_HOST_AREA_OFF, old_area, sizeof old_area);
        CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_DETACHED);
        CHECK_EQ(info(&p.dev).epoch, 0x3000 + e);
        CHECK_EQ(info(&p.dev).attached, 1);
        memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
        CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
    }
}

static int retired_has(const ncp_session *s, uint32_t epoch)
{
    uint32_t i;
    for (i = 0; i < NCP_RETIRED_EPOCHS; i++)
        if (s->retired[i] == epoch)
            return 1;
    return 0;
}

/* Review round 2 of PR #16, finding 2: the host header stops being valid
 * for this session for a while (magic 0, another nonce), then the same
 * epoch's header comes back. The device must resume that session as it
 * was: no NCP_NEW_PEER, no retiring its own live epoch, no restart of the
 * sequence numbers under the unchanged seed (issue #18). */
static void same_epoch_case(int how)
{
    static pair p;
    static uint8_t saved[NCP_HDR_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;
    ncp_info before;
    uint32_t seed;

    pair_up(&p, 0, 0);
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "before");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    CHECK_EQ(host_to_dev(&p), NCP_OK);
    CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
    before = info(&p.dev);
    seed = p.dev.seed;
    memcpy(saved, p.dmb + NCP_HOST_HDR_OFF, sizeof saved);

    if (how == 0) {
        memset(p.dmb + NCP_HOST_HDR_OFF, 0, 4);                 /* magic 0 */
    } else {
        uint8_t *h = p.dmb + NCP_HOST_HDR_OFF;                  /* another nonce, valid crc */
        uint32_t crc;
        h[NCP_HDR_NONCE] ^= 0x5A;
        crc = ncp_crc32(0, h, NCP_HDR_CRC);
        h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
    }
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_DETACHED);
    CHECK_EQ(info(&p.dev).attached, 0);
    memcpy(p.dmb + NCP_HOST_HDR_OFF, saved, sizeof saved);       /* the same epoch is back */
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);          /* Round 2: NCP_NEW_PEER */
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);          /* Round 2: NCP_E_DETACHED */
    CHECK_EQ(info(&p.dev).attached, 1);
    CHECK_EQ(info(&p.dev).epoch, p.epoch);
    CHECK(!retired_has(&p.dev, p.epoch));
    CHECK_EQ(info(&p.dev).tx_seq, before.tx_seq);                /* no restart */
    CHECK_EQ(info(&p.dev).rx_seq, before.rx_seq);
    CHECK_EQ(p.dev.seed, seed);

    /* The session simply carries on, both ways. */
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "after");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    CHECK_EQ(host_to_dev(&p), NCP_OK);                           /* Round 2: NCP_E_DETACHED */
    CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.seq, before.rx_seq);
    CHECK(f.len == 5 && memcmp(f.payload, "after", 5) == 0);
    s = mkframe(NCP_T_PROMPT, 0, 2, 0, "still here");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    CHECK_EQ(s.seq, before.tx_seq);
    CHECK_EQ(dev_to_host(&p), NCP_OK);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.seq, before.tx_seq);
    CHECK_EQ(info(&p.host).rx_torn, 0);
    CHECK_EQ(info(&p.dev).rx_torn, 0);
}

static void test_same_epoch_resume(void)
{
    static pair p;
    static uint8_t h[NCP_HDR_SIZE];
    uint32_t crc;

    same_epoch_case(0);
    same_epoch_case(1);

    /* A returning header with impossible indices is still corrupt. */
    pair_up(&p, 0, 0);
    HOST(p.hmb, ncp_commit(&p.host));
    link_h2d(&p);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
    memcpy(h, p.dmb + NCP_HOST_HDR_OFF, sizeof h);
    memset(p.dmb + NCP_HOST_HDR_OFF, 0, 4);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_DETACHED);
    h[NCP_HDR_TAIL] = 0xFF; h[NCP_HDR_TAIL + 1] = 0xFF;          /* out of range */
    crc = ncp_crc32(0, h, NCP_HDR_CRC);
    h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
    memcpy(p.dmb + NCP_HOST_HDR_OFF, h, sizeof h);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_CORRUPT);
    CHECK(!retired_has(&p.dev, p.epoch));
}

/* The device remembers exactly the last NCP_RETIRED_EPOCHS epochs it left,
 * oldest forgotten first, and never the epoch it holds. */
static void test_retired_fifo(void)
{
    static pair p;
    static ncp_session h2;
    static uint8_t img[NCP_MAILBOX_SIZE];
    uint32_t k, j, total = 3 * NCP_RETIRED_EPOCHS + 1;

    pair_up(&p, 0, 0);                                           /* holds p.epoch = 0x1000 */
    for (k = 1; k <= total; k++) {
        memcpy(img, p.dmb, sizeof img);
        CHECK_EQ(HOST(img, ncp_host_attach(&h2, img, 0xC0FFEE01u, 0x1000 + k, 0)), NCP_OK);
        memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
        CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
        CHECK(!retired_has(&p.dev, 0x1000 + k));                 /* never the epoch it holds */
        for (j = 1; j <= NCP_RETIRED_EPOCHS && j <= k; j++)
            CHECK(retired_has(&p.dev, 0x1000 + k - j));          /* the last N left */
        if (k > NCP_RETIRED_EPOCHS)
            CHECK(!retired_has(&p.dev, 0x1000 + k - NCP_RETIRED_EPOCHS - 1));
    }
}

/* Section 3: a host header with epoch 0 is impossible (attach refuses it). */
static void test_epoch_zero(void)
{
    static pair p;
    uint8_t *h;
    uint32_t crc;

    pair_up(&p, 0, 0);
    HOST(p.hmb, ncp_commit(&p.host));
    link_h2d(&p);
    h = p.dmb + NCP_HOST_HDR_OFF;
    memset(h + NCP_HDR_EPOCH, 0, 4);
    crc = ncp_crc32(0, h, NCP_HDR_CRC);
    h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_CORRUPT);
}

/* A host that was replaced stays replaced: once ncp_host_poll returned
 * NCP_E_DETACHED it never falls back to NCP_E_PENDING (which would tell
 * the host to keep writing its header), and recv/send say so too. */
static void test_host_detached_sticky(void)
{
    static pair p;
    static ncp_session h2;
    static uint8_t img[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;

    pair_up(&p, 0, 0);
    memcpy(img, p.dmb, sizeof img);
    CHECK_EQ(HOST(img, ncp_host_attach(&h2, img, 0xC0FFEE01u, p.epoch + 1, 0)), NCP_OK);
    memcpy(p.dmb + NCP_HOST_AREA_OFF, img + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
    DEV(p.dmb, ncp_commit(&p.dev));
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_DETACHED);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_DETACHED);   /* was NCP_E_PENDING */
    CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_E_DETACHED);
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "late");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_E_DETACHED);
    CHECK_EQ(info(&p.host).attached, 0);
    /* A fresh attach on the same session object starts clean. */
    CHECK_EQ(HOST(p.hmb, ncp_host_attach(&p.host, p.hmb, 0xC0FFEE01u, p.epoch + 2, 0)), NCP_OK);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_PENDING);
}

/* Review round 1 of PR #21, finding 3: two hosts attach at about the same
 * time. A host whose epoch was never acknowledged, and which sees the device
 * adopt an epoch that is neither its own nor the one the device held when
 * it attached, lost: it is replaced (final), not pending. */
static void test_pending_host_replaced(void)
{
    static pair p;
    static ncp_session a, b;
    static uint8_t ia[NCP_MAILBOX_SIZE], ib[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f;

    pair_up(&p, 0, 0);                                     /* device holds p.epoch */
    memcpy(ia, p.dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(ia, ncp_host_attach(&a, ia, 0xC0FFEE01u, 0xA1, 0)), NCP_OK);
    memcpy(ib, p.dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(ib, ncp_host_attach(&b, ib, 0xC0FFEE01u, 0xB2, 0)), NCP_OK);
    /* A polls before anything changed: pending. */
    memcpy(ia, p.dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(ia, ncp_host_poll(&a)), NCP_E_PENDING);
    /* B's sectors land last; the device adopts B. */
    memcpy(p.dmb + NCP_HOST_AREA_OFF, ib + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
    DEV(p.dmb, ncp_commit(&p.dev));
    memcpy(ia, p.dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(ia, ncp_host_poll(&a)), NCP_E_DETACHED);   /* was NCP_E_PENDING */
    CHECK_EQ(HOST(ia, ncp_host_poll(&a)), NCP_E_DETACHED);
    CHECK_EQ(HOST(ia, ncp_recv(&a, buf, sizeof buf, &f)), NCP_E_DETACHED);
    memcpy(ib, p.dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(ib, ncp_host_poll(&b)), NCP_NEW_PEER);     /* B is unaffected */
}

/* Review round 1 of PR #21, finding 7: a CRC-valid older copy of the peer
 * header (same epoch, smaller heartbeat) is a stale read. Before, a tail
 * nearly a lap behind passed as forward movement and the device then
 * overwrote unconsumed frames. Now it is torn: the previous view stays. */
static void test_older_header_copy(void)
{
    static pair p;
    static uint8_t old_hdr[NCP_HDR_SIZE], old_page0[NCP_PAGE_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;
    ncp_info before;
    int n = 0;

    pair_up(&p, 0, 0);
    HOST(p.hmb, ncp_commit(&p.host));
    link_h2d(&p);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);
    memcpy(old_hdr, p.dmb + NCP_HOST_HDR_OFF, sizeof old_hdr);    /* tail T0 */
    s = mkframe(NCP_T_PROMPT, 0, 1, 0, "twenty eight byte");      /* 37 bytes */
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    CHECK_EQ(dev_to_host(&p), NCP_OK);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(host_to_dev(&p), NCP_OK);                            /* tail T0 + 37 */
    while (DEV(p.dmb, ncp_send(&p.dev, &s)) == NCP_OK)            /* fill the D2H ring */
        n++;
    CHECK(n > 5);
    DEV(p.dmb, ncp_commit(&p.dev));
    before = info(&p.dev);
    memcpy(p.dmb + NCP_HOST_HDR_OFF, old_hdr, sizeof old_hdr);    /* stale copy */
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_TORN);       /* was NCP_OK */
    CHECK_EQ(info(&p.dev).tx_free, before.tx_free);               /* no space invented */
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_E_FULL);
    link_h2d(&p);                                                 /* the current header again */
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_OK);

    /* Host side: an older device page is torn too. */
    memcpy(old_page0, p.dmb, sizeof old_page0);
    DEV(p.dmb, ncp_commit(&p.dev));
    CHECK_EQ(dev_to_host(&p), NCP_OK);
    memcpy(p.hmb, old_page0, sizeof old_page0);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_TORN);
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_OK);
    for (n = 0; HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)) == NCP_OK; n++) {}
    CHECK(n > 5);
    CHECK_EQ(info(&p.host).rx_torn, 0);
}

/* Teardown is instance-scoped and idempotent. */
static void test_teardown_scope(void)
{
    static ncp_session a, b;
    static uint8_t mb[NCP_MAILBOX_SIZE];
    static uint8_t before[NCP_PAGE_SIZE];
    int i, zero = 1;

    CHECK_EQ(DEV(mb, ncp_dev_init(&a, mb, 0x1111, 0)), NCP_OK);
    CHECK_EQ(DEV(mb, ncp_dev_init(&b, mb, 0x2222, 0)), NCP_OK);   /* relaunch reuses the block */
    memcpy(before, mb, sizeof before);
    DEV(mb, (ncp_dev_teardown(&a), 0));                           /* late teardown of instance a */
    CHECK(memcmp(before, mb, sizeof before) == 0);
    CHECK_EQ(ncp_mailbox_check(mb, 0x2222), NCP_OK);
    DEV(mb, (ncp_dev_teardown(&b), 0));
    for (i = 0; i < NCP_PAGE_SIZE; i++) zero &= mb[i] == 0;
    CHECK(zero);
    DEV(mb, (ncp_dev_teardown(&b), 0));                           /* idempotent */
    CHECK_EQ(ncp_mailbox_check(mb, 0), NCP_E_MAGIC);
}

/* The write guard reports the heartbeat it read and checks the version. */
static void test_write_guard(void)
{
    static pair p;
    uint32_t hb = 0;

    pair_up(&p, 0, 0);
    link_d2h(&p);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE01u, &hb), NCP_OK);
    CHECK_EQ(hb, p.dev.heartbeat);
    DEV(p.dmb, ncp_commit(&p.dev));
    link_d2h(&p);
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE01u, &hb), NCP_OK);
    CHECK_EQ(hb, p.dev.heartbeat);
    p.hmb[NCP_HDR_VERSION] = 2;
    CHECK_EQ(ncp_host_write_ok(p.hmb, 0xC0FFEE01u, &hb), NCP_E_VERSION);
}

static void test_oversize_and_empty_send(void)
{
    static pair p;
    static uint8_t before[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX], big[NCP_MAX_PAYLOAD + 1];
    ncp_frame f, s;

    pair_up(&p, 0, 0);
    memset(big, 'z', sizeof big);
    s = mkframe(NCP_T_PROMPT, 0, 1, 0, NULL);
    s.payload = big; s.len = NCP_MAX_PAYLOAD + 1;
    memcpy(before, p.dmb, sizeof before);
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_E_TOO_BIG);
    CHECK(memcmp(before, p.dmb, sizeof before) == 0);
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, NULL);
    s.payload = big; s.len = NCP_MAX_PAYLOAD + 1;
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_E_TOO_BIG);

    s = mkframe(NCP_T_PROMPT, 0, 1, 0, "");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    CHECK_EQ(dev_to_host(&p), NCP_OK);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.len, 0);
    CHECK_EQ(f.type, NCP_T_PROMPT);

    s = mkframe(NCP_T_PROMPT, 0, 1, 0, "\xff");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_E_UTF8);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&p.host, buf, 100, &f)), NCP_E_ARG);    /* buffer too small */
}

/* HELLO first, capabilities, direction enforcement on receive. */
static void test_protocol_rules(void)
{
    static pair p;
    static ncp_session d, h;
    static uint8_t dmb[NCP_MAILBOX_SIZE], hmb[NCP_MAILBOX_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;

    /* Nothing but HELLO before our own HELLO. */
    CHECK_EQ(DEV(dmb, ncp_dev_init(&d, dmb, 5, 0)), NCP_OK);
    memcpy(hmb, dmb, NCP_PAGE_SIZE);
    CHECK_EQ(HOST(hmb, ncp_host_attach(&h, hmb, 5, 1, 0)), NCP_OK);
    memcpy(dmb + NCP_HOST_AREA_OFF, hmb + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    CHECK_EQ(DEV(dmb, ncp_dev_poll(&d)), NCP_NEW_PEER);
    s = mkframe(NCP_T_PROMPT, 0, 1, 0, "too early");
    CHECK_EQ(DEV(dmb, ncp_send(&d, &s)), NCP_E_PROTO);
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "wrong way");
    CHECK_EQ(DEV(dmb, ncp_send(&d, &s)), NCP_E_DIR);

    /* Without the device's capability the host cannot send debug frames. */
    pair_up(&p, 0, 0);
    s = mkframe(NCP_T_DEBUG_INJECT, 0, 0, NCP_INJECT_SEND, "hi");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_E_UNSUPPORTED);
    s = mkframe(NCP_T_DEBUG_SCREENSHOT, 0, 1, 0, NULL);
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_E_UNSUPPORTED);
    /* A host that ignores the rule gets the frame rejected by the device. */
    p.host.peer_caps = NCP_CAP_DEBUG_SCREENSHOT;
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    CHECK_EQ(host_to_dev(&p), NCP_OK);
    CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_UNSUPPORTED);
    CHECK_EQ(f.type, NCP_T_DEBUG_SCREENSHOT);
    CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_EMPTY);  /* consumed */

    /* A wrong-direction frame written straight into the ring is rejected. */
    {
        ncp_frame bad = mkframe(NCP_T_PROMPT, 0, 1, 0, "x");
        uint8_t enc[NCP_FRAME_MAX];
        int n;
        bad.seq = p.host.tx_seq;
        n = ncp_frame_encode(enc, sizeof enc, &bad, p.host.seed);
        memcpy(p.hmb + NCP_H2D_RING_OFF + p.host.tx_head, enc, (size_t)n);
        p.host.tx_head += (uint32_t)n;
        p.host.tx_seq++;
        CHECK_EQ(host_to_dev(&p), NCP_OK);
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_DIR);
        CHECK_EQ(f.type, NCP_T_PROMPT);
    }

    /* A peer HELLO with another version is reported. */
    {
        ncp_frame hello = mkframe(NCP_T_HELLO, 0, 0, 0, NULL);
        uint8_t enc[NCP_FRAME_MAX];
        int n;
        hello.seq = p.host.tx_seq;
        hello.arg = 2u << 16;
        n = ncp_frame_encode(enc, sizeof enc, &hello, p.host.seed);
        memcpy(p.hmb + NCP_H2D_RING_OFF + p.host.tx_head, enc, (size_t)n);
        p.host.tx_head += (uint32_t)n;
        p.host.tx_seq++;
        CHECK_EQ(host_to_dev(&p), NCP_OK);
        CHECK_EQ(DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)), NCP_E_VERSION);
        CHECK_EQ(info(&p.dev).peer_version, 2);
    }

    /* Receiving anything before the peer's HELLO is a protocol error:
     * the host (d, h above, never acknowledged) writes a TEXT_DELTA with
     * seq 1 straight into its ring. */
    {
        ncp_frame early = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "no hello");
        uint8_t enc[NCP_FRAME_MAX];
        int n;
        early.seq = 1;
        n = ncp_frame_encode(enc, sizeof enc, &early, h.seed);
        memcpy(hmb + NCP_H2D_RING_OFF + h.tx_head, enc, (size_t)n);
        h.tx_head += (uint32_t)n;
        HOST(hmb, ncp_commit(&h));
        memcpy(dmb + NCP_HOST_AREA_OFF, hmb + NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
        CHECK_EQ(DEV(dmb, ncp_dev_poll(&d)), NCP_OK);
        CHECK_EQ(DEV(dmb, ncp_recv(&d, buf, sizeof buf, &f)), NCP_E_PROTO);
        CHECK_EQ(f.type, NCP_T_TEXT_DELTA);
    }
}

/* The daemon restarts and attaches with a new epoch. */
static void test_reattach(void)
{
    static pair p;
    static ncp_session h2;
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;

    pair_up(&p, 0, 0);
    /* Device queues frames for the old host, which never reads them. */
    s = mkframe(NCP_T_PROMPT, 0, 1, 0, "old 1");
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    DEV(p.dmb, ncp_commit(&p.dev));
    s = mkframe(NCP_T_PROMPT, 0, 2, 0, "old 2 (unpublished when the host read)");
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_attach(&h2, p.hmb, 0xC0FFEE01u, p.epoch + 1, 0)), NCP_OK);
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    DEV(p.dmb, ncp_commit(&p.dev));
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&h2)), NCP_E_PENDING);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&h2, buf, sizeof buf, &f)), NCP_E_PENDING);

    link_h2d(&p);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_NEW_PEER);
    CHECK_EQ(info(&p.dev).tx_seq, 1);
    s = mkframe(NCP_T_HELLO, 0, 0, 0, NULL);
    CHECK_EQ(DEV(p.dmb, ncp_send(&p.dev, &s)), NCP_OK);
    CHECK_EQ(s.seq, 1);
    DEV(p.dmb, ncp_commit(&p.dev));
    link_d2h(&p);
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&h2)), NCP_NEW_PEER);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&h2, buf, sizeof buf, &f)), NCP_OK);
    CHECK_EQ(f.type, NCP_T_HELLO);                 /* old frames were dropped */
    CHECK_EQ(f.seq, 1);
    CHECK_EQ(HOST(p.hmb, ncp_recv(&h2, buf, sizeof buf, &f)), NCP_E_EMPTY);

    /* The old host session notices it was replaced. */
    memcpy(p.hmb, p.dmb, NCP_PAGE_SIZE);
    p.host.mb = p.hmb;
    CHECK_EQ(HOST(p.hmb, ncp_host_poll(&p.host)), NCP_E_DETACHED);
}

/* A checksummed peer header whose indices move backwards is corrupt. */
static void test_corrupt_header(void)
{
    static pair p;
    uint8_t h[NCP_HDR_SIZE];
    uint32_t crc;
    ncp_frame s;

    pair_up(&p, 0, 0);
    s = mkframe(NCP_T_TEXT_DELTA, 0, 1, 0, "abc");
    CHECK_EQ(HOST(p.hmb, ncp_send(&p.host, &s)), NCP_OK);
    CHECK_EQ(host_to_dev(&p), NCP_OK);
    memcpy(h, p.dmb + NCP_HOST_HDR_OFF, sizeof h);
    h[NCP_HDR_HEAD] = (uint8_t)(h[NCP_HDR_HEAD] - 1);   /* head goes backwards */
    crc = ncp_crc32(0, h, NCP_HDR_CRC);
    h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
    memcpy(p.dmb + NCP_HOST_HDR_OFF, h, sizeof h);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_CORRUPT);
    h[NCP_HDR_HEAD] = 0xFF; h[NCP_HDR_HEAD + 1] = 0xFF;  /* out of range */
    crc = ncp_crc32(0, h, NCP_HDR_CRC);
    h[60] = (uint8_t)crc; h[61] = (uint8_t)(crc >> 8); h[62] = (uint8_t)(crc >> 16); h[63] = (uint8_t)(crc >> 24);
    memcpy(p.dmb + NCP_HOST_HDR_OFF, h, sizeof h);
    CHECK_EQ(DEV(p.dmb, ncp_dev_poll(&p.dev)), NCP_E_CORRUPT);
}

/* Page ownership over a long mixed run. DEV()/HOST() check every call; this
 * test also checks the whole device image's host area byte-for-byte against
 * a pattern the device never had a reason to write. */
static void test_page_ownership(void)
{
    static pair p;
    static uint8_t pattern[NCP_HOST_AREA_SIZE];
    static uint8_t page0[NCP_PAGE_SIZE];
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f, s;
    int i;

    pair_up(&p, NCP_CAP_DEBUG_INJECT, 0);
    for (i = 0; i < 300; i++) {
        s = mkframe(NCP_T_PROMPT, 0, (uint32_t)i, 0, "ownership");
        DEV(p.dmb, ncp_send(&p.dev, &s));
        DEV(p.dmb, ncp_commit(&p.dev));
        DEV(p.dmb, ncp_dev_poll(&p.dev));
        while (DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f)) >= 0) {}
        link_d2h(&p);
        HOST(p.hmb, ncp_host_poll(&p.host));
        while (HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f)) >= 0) {}
        s = mkframe(NCP_T_TEXT_DELTA, 0, (uint32_t)i, 0, "reply");
        HOST(p.hmb, ncp_send(&p.host, &s));
        HOST(p.hmb, ncp_commit(&p.host));
        link_h2d(&p);
    }
    /* Device calls with a foreign pattern in pages 1..7. */
    fill(pattern, sizeof pattern, 42);
    memcpy(p.dmb + NCP_HOST_AREA_OFF, pattern, sizeof pattern);
    DEV(p.dmb, ncp_dev_poll(&p.dev));
    s = mkframe(NCP_T_CANCEL, 0, 1, 0, NULL);
    DEV(p.dmb, ncp_send(&p.dev, &s));
    DEV(p.dmb, ncp_recv(&p.dev, buf, sizeof buf, &f));
    DEV(p.dmb, ncp_commit(&p.dev));
    DEV(p.dmb, ncp_dev_init(&p.dev, p.dmb, 77, 0));
    DEV(p.dmb, (ncp_dev_teardown(&p.dev), 0));
    CHECK(memcmp(p.dmb + NCP_HOST_AREA_OFF, pattern, sizeof pattern) == 0);

    /* Host calls never touch page 0 of the image. */
    pair_up(&p, 0, 0);
    memcpy(page0, p.hmb, sizeof page0);
    s = mkframe(NCP_T_END, 0, 1, NCP_END_OK, NULL);
    HOST(p.hmb, ncp_send(&p.host, &s));
    HOST(p.hmb, ncp_commit(&p.host));
    HOST(p.hmb, ncp_host_poll(&p.host));
    HOST(p.hmb, ncp_recv(&p.host, buf, sizeof buf, &f));
    HOST(p.hmb, ncp_host_attach(&p.host, p.hmb, 0xC0FFEE01u, 0x9999, 0));
    CHECK(memcmp(page0, p.hmb, sizeof page0) == 0);
    CHECK(g_own_checks > 2000);
}

static void test_args(void)
{
    static ncp_session s;
    static uint8_t mb[NCP_MAILBOX_SIZE];
    ncp_info i;

    CHECK_EQ(DEV(mb, ncp_dev_init(&s, mb, 0, 0)), NCP_E_ARG);
    CHECK_EQ(DEV(mb, ncp_dev_init(&s, NULL, 1, 0)), NCP_E_ARG);
    CHECK_EQ(DEV(mb, ncp_dev_init(&s, mb, 1, 0x10000)), NCP_E_ARG);
    CHECK_EQ(HOST(mb, ncp_host_attach(&s, mb, 1, 1, 0)), NCP_E_MAGIC);  /* no device header */
    memset(&s, 0, sizeof s);
    CHECK_EQ(DEV(mb, ncp_commit(&s)), NCP_E_ARG);
    CHECK_EQ(DEV(mb, ncp_dev_poll(&s)), NCP_E_ARG);
    CHECK_EQ(HOST(mb, ncp_host_poll(&s)), NCP_E_ARG);
    ncp_session_info(&s, &i);
    CHECK_EQ(i.role, 0);
    CHECK_EQ(DEV(mb, ncp_dev_init(&s, mb, 1, 0)), NCP_OK);
    CHECK_EQ(HOST(mb, ncp_host_poll(&s)), NCP_E_ARG);        /* wrong role */
    CHECK_EQ(ncp_mailbox_check(mb, 1), NCP_OK);
    ncp_session_info(&s, &i);
    CHECK_EQ(i.role, NCP_ROLE_DEVICE);
    CHECK_EQ(i.attached, 0);
}

int main(void)
{
    test_constants();
    test_crc_utf8();
    test_frame_codec();
    test_direction();
    test_seq();
    test_ring_math();
    test_round_trip_all_types();
    test_wraparound();
    test_full_ring();
    test_torn_reads();
    test_persistent_torn();
    test_magic_nonce();
    test_seq_through_ring();
    test_stale_lap_d2h();
    test_stale_lap_h2d();
    test_old_epoch_d2h();
    test_old_epoch_h2d();
    test_retired_epoch();
    test_same_epoch_resume();
    test_retired_fifo();
    test_epoch_zero();
    test_host_detached_sticky();
    test_pending_host_replaced();
    test_older_header_copy();
    test_teardown_scope();
    test_write_guard();
    test_oversize_and_empty_send();
    test_protocol_rules();
    test_reattach();
    test_corrupt_header();
    test_page_ownership();
    test_args();

    if (g_fail) {
        fprintf(stderr, "ncproto tests: %d of %d checks FAILED\n", g_fail, g_checks);
        return 1;
    }
    printf("ncproto tests: all %d checks passed (%d page-ownership guards)\n",
           g_checks, g_own_checks);
    return 0;
}
