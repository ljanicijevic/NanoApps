/*
 * Host unit test for apps/claude/mailbox.c, the device side of the USB
 * mailbox (#7). Runs under ASan and UBSan (see the Makefile).
 *
 * The test plays both the device's surroundings and the host:
 *   - a fake RAM of RAM_SIZE bytes at device address RAM_BASE, holding the
 *     resident's trace ring and a bump-allocated heap. env.map refuses every
 *     range outside it, and the buffer is malloc'd at exactly that size, so
 *     any access mailbox.c made around env.map would be an ASan error;
 *   - the daemon, through lib/ncproto's host role on its own image, reading
 *     page 0 and writing pages 1 to 7 as whole sectors, each after the write
 *     guard (ncp_host_write_ok), page 7 last.
 *
 * Every call into mailbox.c goes through DEV(), which snapshots the whole
 * fake RAM first and then checks that every byte that changed lies in page 0
 * of the instance's mailbox (or in the trace ring, which only the fake
 * hb_trace_log writes). That is the "no write outside the block, never a
 * byte of pages 1 to 7" rule, checked on every device operation.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../mailbox.h"

static int g_fail, g_checks;
#define CHECK(cond) do { g_checks++; if (!(cond)) { g_fail++; \
    fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #cond); } } while (0)

/* ---- fake RAM, heap and trace ring ---------------------------------------- */

#define RAM_BASE   0x0A5C0000u
#define RAM_SIZE   0x80000u                /* 512 KiB */
#define RING_ADDR  (RAM_BASE + 0x100u)
#define HEAP_START (RAM_BASE + 0x2000u)

static uint8_t *g_ram, *g_snap;
static uint32_t g_heap_next, g_allocs, g_alloc_fail;
static uint32_t g_ring_addr;               /* what env.ring_addr returns */
static uint32_t g_now, g_rand;
static uint32_t g_syncs, g_sync_bad;
static int      g_cache_on = 1;

static uint32_t rd32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void wr32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

static uint8_t *at(uint32_t addr) { return g_ram + (addr - RAM_BASE); }

static void *f_map(void *ctx, uint32_t addr, uint32_t len)
{
    (void)ctx;
    if (addr < RAM_BASE || len > RAM_SIZE || addr - RAM_BASE > RAM_SIZE - len)
        return NULL;
    return at(addr);
}

static uint32_t f_alloc(void *ctx, uint32_t size)
{
    uint32_t raw;
    (void)ctx;
    if (g_alloc_fail)
        return 0;
    raw = g_heap_next + 8u;                /* an allocator header, so not aligned */
    if (raw + size > RAM_BASE + RAM_SIZE)
        return 0;
    g_heap_next = (raw + size + 7u) & ~7u;
    g_allocs++;
    return raw;
}

static uint32_t f_ring_addr(void *ctx) { (void)ctx; return g_ring_addr; }
static uint32_t f_now(void *ctx) { (void)ctx; return g_now; }
static uint32_t f_rand(void *ctx) { (void)ctx; return g_rand; }

/* hb_trace_log, as the resident does it (sdk/hb_trace.c). */
static void ring_log(const char *tag, uint32_t v1, uint32_t v2)
{
    uint8_t *r = at(RING_ADDR);
    uint32_t idx = rd32(r + 4), i;
    uint8_t *e;
    if (rd32(r) != NC_MB_TRACE_MAGIC || idx >= 256u)
        return;
    e = r + 16 + 16 * idx;
    for (i = 0; i < 8 && tag[i]; i++) e[i] = (uint8_t)tag[i];
    for (; i < 8; i++) e[i] = ' ';
    wr32(e + 8, v1);
    wr32(e + 12, v2);
    wr32(r + 4, (idx + 1u) % 256u);
    wr32(r + 8, rd32(r + 8) + 1u);
}

static void ring_reset(void)                /* a new boot: count back to 0 */
{
    uint8_t *r = at(RING_ADDR);
    wr32(r, NC_MB_TRACE_MAGIC);
    wr32(r + 4, 0);
    wr32(r + 8, 0);
    wr32(r + 12, 1);
}

static char g_tags[16384];                 /* every tag logged, for asserts */
static void f_log(void *ctx, const char *tag, uint32_t v1, uint32_t v2)
{
    (void)ctx;
    ring_log(tag, v1, v2);
    if (strlen(g_tags) + 32 < sizeof g_tags) {
        strcat(g_tags, tag);
        strcat(g_tags, "|");
    }
}

static nc_mb *g_m;                         /* the instance being driven */

/* Cache maintenance must stay inside the driven instance's mailbox. */
static void f_sync(void *ctx, void *p, uint32_t len)
{
    const uint8_t *mb = g_m ? g_m->mb : NULL;
    (void)ctx;
    g_syncs++;
    if (!mb || (uint8_t *)p < mb || (uint8_t *)p + len > mb + NCP_MAILBOX_SIZE)
        g_sync_bad++;
}

static nc_mb_env env(void)
{
    nc_mb_env e;
    e.ctx = NULL;
    e.alloc = f_alloc;
    e.map = f_map;
    e.ring_addr = f_ring_addr;
    e.now_ms = f_now;
    e.random32 = f_rand;
    e.log = f_log;
    e.cache_sync = g_cache_on ? f_sync : NULL;
    return e;
}

/* Fresh RAM and a fresh boot. RAM gets noise so that "all zero" is never an
 * accident. */
static void boot(void)
{
    uint32_t i, x = 12345;
    for (i = 0; i < RAM_SIZE; i++) {
        x = x * 1103515245u + 12345u;
        g_ram[i] = (uint8_t)(x >> 16);
    }
    ring_reset();
    g_ring_addr = RING_ADDR;
    g_heap_next = HEAP_START;
    g_allocs = g_alloc_fail = 0;
    g_now = 1000;
    g_rand = 0xC0FFEEu;
    g_syncs = g_sync_bad = 0;
    g_tags[0] = 0;
    g_cache_on = 1;
}

/* ---- the write checker ---------------------------------------------------- */

static void snap(void) { memcpy(g_snap, g_ram, RAM_SIZE); }

static int in_page0(uint32_t a, uint32_t mb)
{
    return mb && a >= mb && a < mb + NCP_PAGE_SIZE;
}

/* Every byte changed since snap() must be in page 0 of mailbox a or b, or in
 * the trace ring. */
static void check_writes(uint32_t a, uint32_t b, int line)
{
    uint32_t i, bad = 0, first = 0;
    for (i = 0; i < RAM_SIZE; i++) {
        uint32_t addr = RAM_BASE + i;
        if (g_ram[i] == g_snap[i]) continue;
        if (addr >= RING_ADDR && addr < RING_ADDR + NC_MB_TRACE_BYTES) continue;
        if (in_page0(addr, a) || in_page0(addr, b)) continue;
        if (!bad++) first = addr;
    }
    g_checks++;
    if (bad) {
        g_fail++;
        fprintf(stderr, "%s:%d: device wrote %u byte(s) outside its page 0, first at 0x%08x\n",
                __FILE__, line, bad, first);
    }
}

#define DEV(m, stmt) do { uint32_t a_ = (m)->mb_addr; snap(); stmt; \
    check_writes(a_, (m)->mb_addr, __LINE__); } while (0)

/* ---- UI side: records callbacks ------------------------------------------- */

static char   g_ev[16384];
static char   g_status[64];
static int    g_ui_inject_sends = 1;       /* on_inject behaves like claude.c */
static int    g_ui_shutdown_on_delta;

static void ev(const char *fmt, const char *s, uint32_t n)
{
    char b[600];
    snprintf(b, sizeof b, fmt, (int)n, s);
    if (strlen(g_ev) + strlen(b) + 1 < sizeof g_ev) strcat(g_ev, b);
}

static void on_status(void *ui, const char *t)
{
    (void)ui;
    snprintf(g_status, sizeof g_status, "%s", t);
    ev("S:%.*s|", t, (uint32_t)strlen(t));
}
static void on_delta(void *ui, const char *s, uint32_t n)
{
    (void)ui;
    ev("D:%.*s|", s, n);
    if (g_ui_shutdown_on_delta) nc_mb_shutdown(g_m);
}
static void on_end(void *ui, int st)
{
    char b[16];
    (void)ui;
    snprintf(b, sizeof b, "%d", st);
    ev("E:%.*s|", b, (uint32_t)strlen(b));
}
static void on_error(void *ui, const char *r)
{
    (void)ui;
    ev("X:%.*s|", r, (uint32_t)strlen(r));
}
static void on_inject(void *ui, const char *s, uint32_t n)
{
    (void)ui;
    ev("I:%.*s|", s, n);
    if (g_ui_inject_sends) {               /* what claude.c's cb_inject does */
        nc_mb_cancel(g_m);
        CHECK(nc_mb_send_prompt(g_m, s, n));
    }
}
static void on_shot(void *ui) { (void)ui; ev("P%.*s|", "", 0); }

static const nc_transport_cb CB = { on_status, on_delta, on_end, on_error, on_inject, on_shot };

static void ev_reset(void) { g_ev[0] = 0; }

/* ---- host side (the daemon), through lib/ncproto -------------------------- */

typedef struct {
    uint8_t  type, flags;
    uint16_t len;
    uint32_t seq, ref, arg;
    char     payload[NCP_MAX_PAYLOAD + 1];
} rx_frame;

typedef struct {
    ncp_session s;
    uint8_t  img[NCP_MAILBOX_SIZE];
    uint32_t addr, nonce;
    rx_frame rx[64];
    int      nrx;
    int      refused;                      /* writes refused by the guard */
    int      no_recv;                      /* leave D2H frames unread */
} host_t;

static host_t H, H2;

static void host_read(host_t *h)
{
    memcpy(h->img, at(h->addr), NCP_PAGE_SIZE);
}

/* One guarded sector write (docs/protocol.md 9.2 step 3, magic/nonce part;
 * liveness is the daemon's and is not simulated here). */
static void host_write_page(host_t *h, int k)
{
    CHECK(k >= 1 && k <= 7);
    if (ncp_host_write_ok(at(h->addr), h->nonce, NULL) != NCP_OK) {
        h->refused++;
        return;
    }
    memcpy(at(h->addr) + NCP_PAGE_SIZE * k, h->img + NCP_PAGE_SIZE * k, NCP_PAGE_SIZE);
}

static void host_flush(host_t *h)
{
    int k;
    for (k = 1; k <= 7; k++) host_write_page(h, k);   /* page 7 (header) last */
}

static int host_attach(host_t *h, uint32_t addr, uint32_t nonce, uint32_t epoch)
{
    int r;
    memset(h, 0, sizeof *h);
    h->addr = addr;
    h->nonce = nonce;
    host_read(h);
    r = ncp_host_attach(&h->s, h->img, nonce, epoch, 0);
    if (r == NCP_OK) host_flush(h);
    return r;
}

static int host_send(host_t *h, uint8_t type, uint8_t flags, uint32_t ref, uint32_t arg,
                     const char *payload)
{
    ncp_frame f;
    memset(&f, 0, sizeof f);
    f.type = type; f.flags = flags; f.ref = ref; f.arg = arg;
    f.payload = (const uint8_t *)payload;
    f.len = payload ? (uint16_t)strlen(payload) : 0;
    return ncp_send(&h->s, &f);
}

static void host_recv(host_t *h)
{
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f;
    while (ncp_recv(&h->s, buf, sizeof buf, &f) == NCP_OK) {
        if (h->nrx < 64) {
            rx_frame *x = &h->rx[h->nrx++];
            x->type = f.type; x->flags = f.flags; x->len = f.len;
            x->seq = f.seq; x->ref = f.ref; x->arg = f.arg;
            memcpy(x->payload, f.payload, f.len);
            x->payload[f.len] = 0;
        }
    }
}

/* One daemon cycle: read page 0, poll, HELLO on a new session, receive,
 * commit, write the host area. Returns ncp_host_poll's result. */
static int host_cycle(host_t *h)
{
    int r;
    host_read(h);
    r = ncp_host_poll(&h->s);
    if (r == NCP_NEW_PEER) CHECK(host_send(h, NCP_T_HELLO, 0, 0, 0, "nanoclaude") == NCP_OK);
    if ((r == NCP_OK || r == NCP_NEW_PEER) && !h->no_recv) host_recv(h);
    if (r == NCP_OK || r == NCP_NEW_PEER || r == NCP_E_PENDING) {
        ncp_commit(&h->s);
        host_flush(h);
    }
    return r;
}

static int host_count(const host_t *h, uint8_t type)
{
    int i, n = 0;
    for (i = 0; i < h->nrx; i++) n += h->rx[i].type == type;
    return n;
}

/* The newest frame of that type the host received; a failed check and an
 * empty frame (type 0) if there is none, so callers can dereference it. */
static const rx_frame *host_last(const host_t *h, uint8_t type)
{
    static const rx_frame none;
    int i;
    for (i = h->nrx - 1; i >= 0; i--) if (h->rx[i].type == type) return &h->rx[i];
    CHECK(!"no such frame received");
    return &none;
}

/* ---- device driving -------------------------------------------------------- */

static nc_mb M, M2;

static void dev_frame(nc_mb *m) { g_m = m; DEV(m, nc_mb_frame(m)); }
static void dev_poll(nc_mb *m)  { g_m = m; DEV(m, nc_mb_poll(m)); }

static int dev_init(nc_mb *m, uint32_t caps)
{
    int ok;
    g_m = m;
    DEV(m, ok = nc_mb_init(m, &(nc_mb_env){0}, &CB, NULL, caps, "test-hello"));  /* invalid env */
    CHECK(!ok);
    {
        nc_mb_env e = env();
        DEV(m, ok = nc_mb_init(m, &e, &CB, NULL, caps, "test-hello"));
    }
    return ok;
}

static uint32_t hb_of(const nc_mb *m) { return rd32(at(m->mb_addr) + NCP_HDR_HEARTBEAT); }

/* One app frame plus one poll, then one daemon cycle; time moves 40 ms. */
static void step(nc_mb *m, host_t *h)
{
    dev_frame(m);
    dev_poll(m);
    if (h) host_cycle(h);
    g_now += 40;
}

/* Init, attach a daemon, exchange HELLOs: status "Connected". */
static void connect(nc_mb *m, host_t *h, uint32_t caps, uint32_t epoch)
{
    int i;
    CHECK(dev_init(m, caps));
    CHECK(host_attach(h, m->mb_addr, m->nonce, epoch) == NCP_OK);
    for (i = 0; i < 4 && m->state != NC_MB_CONNECTED; i++) step(m, h);
    CHECK(m->state == NC_MB_CONNECTED);
    CHECK(strcmp(g_status, NC_MB_ST_CONNECTED) == 0);
}

/* Write a raw frame into the host's H2D ring (bypassing ncp_send's checks),
 * as a broken or hostile host would, and advance its head. */
static void host_raw(host_t *h, uint8_t type, uint8_t flags, uint32_t seq, uint32_t ref,
                     uint32_t arg, const char *payload)
{
    uint8_t buf[NCP_FRAME_MAX];
    ncp_frame f;
    int n, i;
    memset(&f, 0, sizeof f);
    f.type = type; f.flags = flags; f.seq = seq; f.ref = ref; f.arg = arg;
    f.payload = (const uint8_t *)payload;
    f.len = payload ? (uint16_t)strlen(payload) : 0;
    n = ncp_frame_encode(buf, sizeof buf, &f, h->s.seed);
    CHECK(n > 0);
    for (i = 0; i < n; i++)
        h->img[NCP_H2D_RING_OFF + (h->s.tx_head + (uint32_t)i) % NCP_H2D_RING_SIZE] = buf[i];
    h->s.tx_head = (h->s.tx_head + (uint32_t)n) % NCP_H2D_RING_SIZE;
}

/* ---- tests ----------------------------------------------------------------- */

static void test_init_publishes_fresh_block(void)
{
    uint8_t *p0;
    uint32_t raw;
    nc_mb_ring_info ri;

    boot();
    ev_reset();
    raw = g_heap_next + 8u;
    CHECK(dev_init(&M, 3));
    CHECK(g_allocs == 1);
    CHECK(M.reused == 0);
    CHECK((M.mb_addr & 511u) == 0);
    CHECK(M.mb_addr >= raw && M.mb_addr + NCP_MAILBOX_SIZE <= raw + NC_MB_ALLOC_SIZE);
    p0 = at(M.mb_addr);
    CHECK(rd32(p0 + NCP_HDR_MAGIC) == NCP_DEV_MAGIC);
    CHECK(p0[NCP_HDR_VERSION] == 1 && p0[NCP_HDR_VERSION + 1] == 0);
    CHECK(p0[NCP_HDR_PAGES] == 8 && p0[NCP_HDR_PAGES + 1] == 0);
    CHECK(rd32(p0 + NCP_HDR_NONCE) == M.nonce && M.nonce != 0);
    CHECK(rd32(p0 + NCP_HDR_HEARTBEAT) == 0);
    CHECK(ncp_mailbox_check(p0, M.nonce) == NCP_OK);
    /* Published through the trace hook, as the daemon will look for it. */
    nc_mb_ring_scan(&(nc_mb_env){ .map = f_map, .ring_addr = f_ring_addr }, &ri);
    CHECK(ri.addr == M.mb_addr && ri.nonce == M.nonce);
    CHECK(strstr(g_tags, "NCMBALOC|") != NULL);
    CHECK(strstr(g_tags, "NCMB|") != NULL);
    CHECK(strcmp(g_ev, "S:" NC_MB_ST_WAITING "|") == 0);
    CHECK(g_sync_bad == 0 && g_syncs >= 2);
    nc_mb_shutdown(&M);
}

static void test_alloc_failure_writes_nothing(void)
{
    boot();
    g_alloc_fail = 1;
    snap();
    CHECK(!nc_mb_init(&M, &(nc_mb_env){0}, &CB, NULL, 0, "x"));
    {
        nc_mb_env e = env();
        CHECK(!nc_mb_init(&M, &e, &CB, NULL, 0, "x"));
    }
    check_writes(0, 0, __LINE__);
    CHECK(strstr(g_tags, "NCMBNOMM|") != NULL);
    /* Everything is a no-op afterwards. */
    snap();
    nc_mb_frame(&M); nc_mb_poll(&M); nc_mb_cancel(&M);
    CHECK(!nc_mb_send_prompt(&M, "hi", 2));
    nc_mb_shutdown(&M); nc_mb_shutdown(&M);
    check_writes(0, 0, __LINE__);
}

static void test_heartbeat_every_tick(void)
{
    uint32_t hb, i;
    boot();
    CHECK(dev_init(&M, 3));
    hb = hb_of(&M);
    for (i = 0; i < 50; i++) {
        dev_frame(&M);
        CHECK(hb_of(&M) == hb + 1);
        hb = hb_of(&M);
        CHECK(ncp_mailbox_check(at(M.mb_addr), M.nonce) == NCP_OK);
    }
    /* A poll commits too, with no host at all. */
    dev_poll(&M);
    CHECK(hb_of(&M) == hb + 1);
    nc_mb_shutdown(&M);
}

static void test_status_transitions(void)
{
    int i;
    boot();
    ev_reset();
    CHECK(dev_init(&M, 3));
    CHECK(strcmp(g_status, NC_MB_ST_WAITING) == 0);
    for (i = 0; i < 10; i++) step(&M, NULL);              /* no host yet */
    CHECK(strcmp(g_status, NC_MB_ST_WAITING) == 0);
    CHECK(host_attach(&H, M.mb_addr, M.nonce, 0x5EED0001u) == NCP_OK);
    step(&M, &H);                                         /* device adopts, sends HELLO */
    CHECK(strcmp(g_status, NC_MB_ST_WAITING) == 0);       /* no host HELLO yet */
    CHECK(host_count(&H, NCP_T_HELLO) == 1);
    CHECK(strcmp(host_last(&H, NCP_T_HELLO)->payload, "test-hello") == 0);
    CHECK(host_last(&H, NCP_T_HELLO)->arg == ((1u << 16) | 3u));
    step(&M, &H);                                         /* host HELLO arrives */
    CHECK(strcmp(g_status, NC_MB_ST_CONNECTED) == 0);

    /* Host heartbeat stops: "Host lost" after NC_MB_HOST_LOST_MS, not before. */
    {
        uint32_t t0 = g_now;
        while (g_now - t0 < NC_MB_HOST_LOST_MS - 100) { step(&M, NULL); }
        CHECK(strcmp(g_status, NC_MB_ST_CONNECTED) == 0);
        for (i = 0; i < 10; i++) step(&M, NULL);
        CHECK(strcmp(g_status, NC_MB_ST_LOST) == 0);
        CHECK(strstr(g_tags, "NCMBLOST|") != NULL);
    }
    step(&M, &H);                                         /* host back, same epoch */
    step(&M, &H);
    CHECK(strcmp(g_status, NC_MB_ST_CONNECTED) == 0);

    /* Host detaches cleanly (header magic 0): lost at once. */
    memset(H.img + NCP_HOST_HDR_OFF, 0, 4);
    host_write_page(&H, 7);
    step(&M, NULL);
    CHECK(strcmp(g_status, NC_MB_ST_LOST) == 0);
    CHECK(!nc_mb_send_prompt(&M, "hi", 2));
    CHECK(strcmp(g_ev, "S:Waiting for host|S:Connected|S:Host lost|S:Connected|S:Host lost|") == 0);
    nc_mb_shutdown(&M);
}

static void test_exchange_in_order(void)
{
    const rx_frame *p;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    ev_reset();
    CHECK(nc_mb_send_prompt(&M, "Hi", 2));
    host_cycle(&H);
    p = host_last(&H, NCP_T_PROMPT);
    CHECK(p && p->ref == 1 && strcmp(p->payload, "Hi") == 0 && p->flags == 0);
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "Hel") == NCP_OK);
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "lo!") == NCP_OK);
    CHECK(host_send(&H, NCP_T_END, 0, 1, NCP_END_OK, NULL) == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "D:Hel|D:lo!|E:0|") == 0);
    /* Frames for an exchange that is over are dropped. */
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "late") == NCP_OK);
    CHECK(host_send(&H, NCP_T_END, 0, 1, NCP_END_OK, NULL) == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "D:Hel|D:lo!|E:0|") == 0);
    /* The next prompt gets xid 2; an abnormal END status is passed on. */
    CHECK(nc_mb_send_prompt(&M, "again", 5));
    host_cycle(&H);
    CHECK(host_last(&H, NCP_T_PROMPT)->ref == 2);
    CHECK(host_send(&H, NCP_T_END, 0, 2, NCP_END_TRUNCATED, NULL) == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "D:Hel|D:lo!|E:0|E:3|") == 0);
    nc_mb_shutdown(&M);
}

static void test_error_then_end(void)
{
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    ev_reset();
    CHECK(nc_mb_send_prompt(&M, "x", 1));
    host_cycle(&H);
    CHECK(host_send(&H, NCP_T_ERROR, 0, 1, NCP_ERR_BUSY, "busy") == NCP_OK);
    CHECK(host_send(&H, NCP_T_END, 0, 1, NCP_END_REJECTED, NULL) == NCP_OK);
    /* Errors about nothing current: an old xid is dropped, a protocol error
     * is shown. */
    CHECK(host_send(&H, NCP_T_ERROR, 0, 7, NCP_ERR_BACKEND, "old") == NCP_OK);
    CHECK(host_send(&H, NCP_T_ERROR, 0, 3, NCP_ERR_PROTOCOL, "bad frame") == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "X:busy|X:bad frame|") == 0);   /* one on_error, no on_end */
    /* ERROR without END yet: a new prompt cancels the old xid first. */
    ev_reset();
    CHECK(nc_mb_send_prompt(&M, "y", 1));
    host_cycle(&H);
    CHECK(host_send(&H, NCP_T_ERROR, 0, 2, NCP_ERR_BACKEND, "down") == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "X:down|") == 0);
    H.nrx = 0;
    CHECK(nc_mb_send_prompt(&M, "z", 1));
    host_cycle(&H);
    CHECK(H.nrx == 2 && H.rx[0].type == NCP_T_CANCEL && H.rx[0].ref == 2 &&
          H.rx[1].type == NCP_T_PROMPT && H.rx[1].ref == 3);
    nc_mb_shutdown(&M);
}

static void test_cancel_sends_cancel(void)
{
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    ev_reset();
    CHECK(nc_mb_send_prompt(&M, "long question", 13));
    host_cycle(&H);
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "par") == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    H.nrx = 0;
    DEV(&M, nc_mb_cancel(&M));
    host_cycle(&H);
    CHECK(H.nrx == 1 && H.rx[0].type == NCP_T_CANCEL && H.rx[0].ref == 1);
    /* The host's remaining text and END(CANCELLED) are dropped. */
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "tial") == NCP_OK);
    CHECK(host_send(&H, NCP_T_END, 0, 1, NCP_END_CANCELLED, NULL) == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "D:par|") == 0);
    /* Cancel with nothing open sends nothing. */
    H.nrx = 0;
    DEV(&M, nc_mb_cancel(&M));
    host_cycle(&H);
    CHECK(H.nrx == 0);
    nc_mb_shutdown(&M);
}

static void test_long_prompt_fragments(void)
{
    char big[NC_MB_TEXT_MAX + 8], got[NC_MB_TEXT_MAX + 8];
    uint32_t n = 0, gl = 0;
    int i, frags = 0;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    while (n + 3 <= NC_MB_TEXT_MAX) {         /* "é" (2 bytes) and "a", mixed */
        if (n % 3 == 0) { big[n++] = (char)0xC3; big[n++] = (char)0xA9; }
        else big[n++] = 'a';
    }
    CHECK(!nc_mb_send_prompt(&M, big, NC_MB_TEXT_MAX + 1));   /* too long */
    CHECK(nc_mb_send_prompt(&M, big, n));
    for (i = 0; i < 20; i++) step(&M, &H);
    for (i = 0; i < H.nrx; i++) {
        const rx_frame *x = &H.rx[i];
        if (x->type != NCP_T_PROMPT) continue;
        CHECK(x->ref == 1);
        CHECK(ncp_utf8_valid((const uint8_t *)x->payload, x->len));
        memcpy(got + gl, x->payload, x->len);
        gl += x->len;
        frags++;
        CHECK((x->flags & NCP_F_MORE) ? gl < n : gl == n);
    }
    CHECK(gl == n && memcmp(got, big, n) == 0);
    CHECK(frags >= 4);
    /* Invalid UTF-8 and empty prompts are refused. */
    CHECK(!nc_mb_send_prompt(&M, "\xC3", 1));
    CHECK(!nc_mb_send_prompt(&M, "", 0));
    nc_mb_shutdown(&M);
}

static void test_send_fails_when_ring_full(void)
{
    char p256[257], p130[131];
    ncp_info inf;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    memset(p256, 'p', 256); p256[256] = 0;
    memset(p130, 'q', 130); p130[130] = 0;
    /* The daemon stops reading: two PING replies (276 + 150 bytes) leave 21
     * of the D2H ring's 447 bytes free. */
    H.no_recv = 1;
    CHECK(host_send(&H, NCP_T_PING, 0, 11, 0, p256) == NCP_OK);
    CHECK(host_send(&H, NCP_T_PING, 0, 12, 0, p130) == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    ncp_session_info(&M.s, &inf);
    CHECK(inf.tx_free == 21);
    /* "Hi" needs 22: refused, and page 0 is not touched at all. */
    snap();
    CHECK(!nc_mb_send_prompt(&M, "Hi", 2));
    check_writes(0, 0, __LINE__);
    CHECK(M.xid == 0 && !M.open);
    /* The daemon reads again: the replies are right, then the prompt goes. */
    H.no_recv = 0;
    host_cycle(&H);
    CHECK(host_count(&H, NCP_T_PING) == 2);
    CHECK(H.rx[H.nrx - 2].flags == NCP_F_REPLY && H.rx[H.nrx - 2].ref == 11 &&
          strcmp(H.rx[H.nrx - 2].payload, p256) == 0);
    CHECK(H.rx[H.nrx - 1].ref == 12 && strcmp(H.rx[H.nrx - 1].payload, p130) == 0);
    step(&M, &H);
    CHECK(nc_mb_send_prompt(&M, "Hi", 2));
    host_cycle(&H);
    CHECK(host_last(&H, NCP_T_PROMPT)->ref == 1);
    nc_mb_shutdown(&M);
}

/* The host reads page 0 while the device writes it: whatever mix of the old
 * and new page it gets (every split point, both ways round), it acts on the
 * old state or the new one, never on a mix. Ring bytes are written before
 * the header that publishes them (payload before counter), so a header that
 * is not yet new shows no frame, and a new header over old ring bytes shows
 * a frame that does not validate and is not consumed. */
static void test_prompt_payload_before_counter(void)
{
    uint8_t before[NCP_PAGE_SIZE], after[NCP_PAGE_SIZE], img[NCP_MAILBOX_SIZE];
    uint32_t k;
    int dir, seen_new = 0, seen_none = 0;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    host_cycle(&H);
    memcpy(before, at(M.mb_addr), NCP_PAGE_SIZE);
    CHECK(nc_mb_send_prompt(&M, "ordering", 8));
    memcpy(after, at(M.mb_addr), NCP_PAGE_SIZE);
    CHECK(memcmp(before + NCP_D2H_RING_OFF, after + NCP_D2H_RING_OFF,
                 NCP_D2H_RING_SIZE) != 0);
    for (dir = 0; dir < 2; dir++) {
        for (k = 0; k <= NCP_PAGE_SIZE; k++) {
            ncp_session hs = H.s;
            uint8_t buf[NCP_FRAME_MAX];
            ncp_frame f;
            int r, got = 0;
            memcpy(img, H.img, sizeof img);
            memcpy(img, dir ? after : before, k);
            memcpy(img + k, (dir ? before : after) + k, NCP_PAGE_SIZE - k);
            hs.mb = img;
            r = ncp_host_poll(&hs);
            if (r == NCP_OK) {
                while ((r = ncp_recv(&hs, buf, sizeof buf, &f)) == NCP_OK) {
                    CHECK(f.type == NCP_T_PROMPT && f.len == 8 &&
                          memcmp(f.payload, "ordering", 8) == 0);
                    got++;
                }
                CHECK(r == NCP_E_EMPTY || r == NCP_E_TORN);
            } else {
                CHECK(r == NCP_E_TORN);    /* header mixed: old view kept */
            }
            CHECK(got <= 1);
            seen_new += got;
            seen_none += !got;
        }
    }
    CHECK(seen_new > 0 && seen_none > 0);
    nc_mb_shutdown(&M);
}

static void test_torn_host_write_not_consumed(void)
{
    uint32_t tail;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    CHECK(nc_mb_send_prompt(&M, "q", 1));
    host_cycle(&H);
    ev_reset();
    /* Payload present (ring sector written), counter not yet (page 7 not). */
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "abc") == NCP_OK);
    host_read(&H);
    CHECK(ncp_host_poll(&H.s) == NCP_OK);
    ncp_commit(&H.s);
    tail = rd32(at(M.mb_addr) + NCP_HDR_TAIL);
    host_write_page(&H, 1);
    step(&M, NULL);
    step(&M, NULL);
    CHECK(strcmp(g_ev, "") == 0);
    CHECK(rd32(at(M.mb_addr) + NCP_HDR_TAIL) == tail);
    host_write_page(&H, 7);                               /* the counter */
    step(&M, NULL);
    CHECK(strcmp(g_ev, "D:abc|") == 0);
    /* Counter first, payload late (a reordered or stale ring sector): the
     * frame does not validate and stays unconsumed until the bytes land. */
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "def") == NCP_OK);
    host_read(&H);
    CHECK(ncp_host_poll(&H.s) == NCP_OK);
    ncp_commit(&H.s);
    tail = rd32(at(M.mb_addr) + NCP_HDR_TAIL);
    host_write_page(&H, 7);
    step(&M, NULL);
    step(&M, NULL);
    CHECK(strcmp(g_ev, "D:abc|") == 0);
    CHECK(rd32(at(M.mb_addr) + NCP_HDR_TAIL) == tail);
    host_write_page(&H, 1);
    step(&M, NULL);
    CHECK(strcmp(g_ev, "D:abc|D:def|") == 0);
    /* The same sectors written again (a duplicate write of frames already
     * consumed) deliver nothing twice. */
    host_flush(&H);
    step(&M, NULL);
    step(&M, NULL);
    CHECK(strcmp(g_ev, "D:abc|D:def|") == 0);
    nc_mb_shutdown(&M);
}

/* A frame at the read position with an unexpected sequence number is never
 * delivered or skipped: a duplicate stays ignored, and if nothing valid
 * replaces it the session is reset and the UI told (protocol.md 8, 10). */
static void seq_case(int dup)
{
    uint32_t old_nonce, old_addr, i;
    nc_mb_ring_info ri;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    CHECK(nc_mb_send_prompt(&M, "q", 1));
    host_cycle(&H);
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "one") == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    ev_reset();
    /* Host seq so far: HELLO 1, delta 2; next expected 3. */
    host_raw(&H, NCP_T_TEXT_DELTA, 0, dup ? 2u : 4u, 1, 0, dup ? "one" : "four");
    ncp_commit(&H.s);
    host_flush(&H);
    old_nonce = M.nonce;
    old_addr = M.mb_addr;
    for (i = 0; i < NCP_TORN_RETRIES; i++) {
        step(&M, NULL);
        CHECK(strcmp(g_ev, "") == 0);       /* not delivered, not consumed */
        CHECK(M.nonce == old_nonce);
    }
    step(&M, NULL);
    step(&M, NULL);
    /* Reported, and a new session in the same block with a new nonce. */
    CHECK(strcmp(g_ev, "S:Waiting for host|X:link reset|") == 0);
    CHECK(M.mb_addr == old_addr && M.nonce != old_nonce && M.nonce != 0);
    CHECK(ncp_mailbox_check(at(M.mb_addr), M.nonce) == NCP_OK);
    CHECK(strstr(g_tags, "NCMBRST |") != NULL);
    nc_mb_ring_scan(&(nc_mb_env){ .map = f_map, .ring_addr = f_ring_addr }, &ri);
    CHECK(ri.addr == M.mb_addr && ri.nonce == M.nonce);   /* re-published */
    /* The old daemon's writes are refused by its guard from now on. */
    H.refused = 0;
    host_flush(&H);
    CHECK(H.refused == 7);
    nc_mb_shutdown(&M);
}

static void test_duplicate_and_gap(void)
{
    seq_case(1);
    seq_case(0);
}

static void test_debug_frames_negotiated(void)
{
    const rx_frame *r;
    boot();
    connect(&M, &H, NCP_CAP_DEBUG_INJECT | NCP_CAP_DEBUG_SCREENSHOT, 0x5EED0001u);
    ev_reset();
    /* Typed only (no NCP_INJECT_SEND): no callback can express that. */
    CHECK(host_send(&H, NCP_T_DEBUG_INJECT, 0, 0, 0, "typed") == NCP_OK);
    /* Two fragments, then send. */
    CHECK(host_send(&H, NCP_T_DEBUG_INJECT, NCP_F_MORE, 0, 0, "hello ") == NCP_OK);
    CHECK(host_send(&H, NCP_T_DEBUG_INJECT, 0, 0, NCP_INJECT_SEND, "world") == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "I:hello world|") == 0);
    CHECK(host_last(&H, NCP_T_PROMPT) && strcmp(host_last(&H, NCP_T_PROMPT)->payload, "hello world") == 0);
    /* Screenshot: on_screenshot now, the REPLY after NC_MB_SHOT_REPLY_MS. */
    ev_reset();
    CHECK(host_send(&H, NCP_T_DEBUG_SCREENSHOT, 0, 77, 0, NULL) == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    CHECK(strcmp(g_ev, "P|") == 0);
    CHECK(host_count(&H, NCP_T_DEBUG_SCREENSHOT) == 0);
    {
        uint32_t t0 = g_now;
        while (g_now - t0 < NC_MB_SHOT_REPLY_MS + 100) step(&M, &H);
    }
    r = host_last(&H, NCP_T_DEBUG_SCREENSHOT);
    CHECK(r && r->ref == 77 && r->flags == NCP_F_REPLY && r->arg == 0);
    nc_mb_shutdown(&M);
}

static void test_debug_frames_ignored_unless_negotiated(void)
{
    int i;
    boot();
    connect(&M, &H, 0, 0x5EED0001u);
    ev_reset();
    /* The library's host side refuses them... */
    CHECK(host_send(&H, NCP_T_DEBUG_INJECT, 0, 0, NCP_INJECT_SEND, "x") == NCP_E_UNSUPPORTED);
    CHECK(host_send(&H, NCP_T_DEBUG_SCREENSHOT, 0, 5, 0, NULL) == NCP_E_UNSUPPORTED);
    /* ... so a host that sends them anyway is played with raw frames. */
    host_raw(&H, NCP_T_DEBUG_INJECT, 0, H.s.tx_seq++, 0, NCP_INJECT_SEND, "evil");
    host_raw(&H, NCP_T_DEBUG_SCREENSHOT, 0, H.s.tx_seq++, 5, 0, NULL);
    ncp_commit(&H.s);
    host_flush(&H);
    for (i = 0; i < 3; i++) step(&M, &H);
    CHECK(strcmp(g_ev, "") == 0);
    CHECK(host_count(&H, NCP_T_ERROR) == 2);
    for (i = 0; i < H.nrx; i++)
        if (H.rx[i].type == NCP_T_ERROR) CHECK(H.rx[i].arg == NCP_ERR_UNSUPPORTED);
    CHECK(host_count(&H, NCP_T_PROMPT) == 0);
    nc_mb_shutdown(&M);
}

static void test_version_mismatch(void)
{
    int i;
    boot();
    CHECK(dev_init(&M, 3));
    CHECK(host_attach(&H, M.mb_addr, M.nonce, 0x5EED0001u) == NCP_OK);
    step(&M, &H);                         /* host NEW_PEER sends a v1 HELLO... */
    /* ... replace it: a fresh host whose HELLO claims version 2. */
    CHECK(host_attach(&H2, M.mb_addr, M.nonce, 0x5EED0002u) == NCP_OK);
    step(&M, NULL);                       /* adopt epoch 2, HELLO queued/sent */
    host_read(&H2);
    CHECK(ncp_host_poll(&H2.s) == NCP_NEW_PEER);
    host_raw(&H2, NCP_T_HELLO, 0, H2.s.tx_seq++, 0, (2u << 16), "future");
    ncp_commit(&H2.s);
    host_flush(&H2);
    for (i = 0; i < 3; i++) step(&M, &H2);
    CHECK(strcmp(g_status, NC_MB_ST_VERSION) == 0);
    CHECK(host_count(&H2, NCP_T_ERROR) == 1 && host_last(&H2, NCP_T_ERROR)->arg == NCP_ERR_VERSION);
    CHECK(!nc_mb_send_prompt(&M, "hi", 2));
    nc_mb_shutdown(&M);
}

static void test_new_host_ends_exchange(void)
{
    int i;
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    CHECK(nc_mb_send_prompt(&M, "q", 1));
    host_cycle(&H);
    ev_reset();
    /* The daemon restarts: a new epoch. */
    CHECK(host_attach(&H2, M.mb_addr, M.nonce, 0x5EED0002u) == NCP_OK);
    for (i = 0; i < 3; i++) step(&M, &H2);
    CHECK(strcmp(g_ev, "S:Waiting for host|X:host reconnected|S:Connected|") == 0);
    CHECK(host_count(&H2, NCP_T_HELLO) == 1);
    CHECK(nc_mb_send_prompt(&M, "q2", 2));
    host_cycle(&H2);
    CHECK(host_last(&H2, NCP_T_PROMPT)->ref == 1);         /* xids restart */
    /* The old daemon, still writing, is ignored (retired epoch). */
    host_cycle(&H);
    for (i = 0; i < 3; i++) step(&M, &H2);
    CHECK(strcmp(g_status, NC_MB_ST_CONNECTED) == 0);
    nc_mb_shutdown(&M);
}

static void test_ping_and_reentrant_callbacks(void)
{
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    CHECK(nc_mb_send_prompt(&M, "q", 1));
    host_cycle(&H);
    ev_reset();
    /* A callback that shuts the transport down mid-poll: nothing after it. */
    g_ui_shutdown_on_delta = 1;
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "a") == NCP_OK);
    CHECK(host_send(&H, NCP_T_TEXT_DELTA, 0, 1, 0, "b") == NCP_OK);
    host_cycle(&H);
    step(&M, &H);
    g_ui_shutdown_on_delta = 0;
    CHECK(strcmp(g_ev, "D:a|") == 0);
    CHECK(M.state == NC_MB_OFF);
    CHECK(ncp_mailbox_check(at(H.addr), H.nonce) == NCP_E_MAGIC);
}

static void test_shutdown_clears_magic_and_keeps_block(void)
{
    uint32_t addr, i, allocs;
    uint8_t keep[NCP_MAILBOX_SIZE];
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    addr = M.mb_addr;
    allocs = g_allocs;
    memcpy(keep, at(addr), NCP_MAILBOX_SIZE);
    DEV(&M, nc_mb_shutdown(&M));
    CHECK(rd32(at(addr) + NCP_HDR_MAGIC) == 0);
    for (i = 0; i < NCP_PAGE_SIZE && at(addr)[i] == 0; i++) ;
    CHECK(i == NCP_PAGE_SIZE);                                  /* page 0 zeroed */
    CHECK(ncp_mailbox_check(at(addr), 0) == NCP_E_MAGIC);
    CHECK(memcmp(keep + NCP_PAGE_SIZE, at(addr) + NCP_PAGE_SIZE,
                 NCP_MAILBOX_SIZE - NCP_PAGE_SIZE) == 0);       /* host area kept */
    CHECK(strstr(g_tags, "NCMBDOWN|") != NULL);
    CHECK(g_allocs == allocs);
    /* The guard refuses every host write now. */
    H.refused = 0;
    host_flush(&H);
    CHECK(H.refused == 7);
    /* Double exit, deferred teardown, late timers: all no-ops. */
    snap();
    nc_mb_shutdown(&M);
    nc_mb_frame(&M);
    nc_mb_poll(&M);
    nc_mb_cancel(&M);
    CHECK(!nc_mb_send_prompt(&M, "x", 1));
    check_writes(0, 0, __LINE__);
}

/* Relaunch with proof: the newest NCMB entry of this boot names the block. */
static void test_relaunch_reuses_with_ring_proof(void)
{
    uint32_t addr, nonces[24], i, j, allocs;
    boot();
    g_rand = 42;                          /* the same "random" input every launch */
    CHECK(dev_init(&M, 3));
    addr = M.mb_addr;
    allocs = g_allocs;
    nonces[0] = M.nonce;
    for (i = 1; i < 24; i++) {
        if (i & 1) DEV(&M, nc_mb_shutdown(&M));          /* torn down, page 0 zero */
        /* else: exit without teardown yet (prepare_unload deferred) */
        CHECK(dev_init(&M, 3));
        CHECK(M.mb_addr == addr && M.reused == 1);
        CHECK(g_allocs == allocs);
        nonces[i] = M.nonce;
        CHECK(nonces[i] != 0 && nonces[i] != nonces[i - 1]);
        CHECK(ncp_mailbox_check(at(addr), M.nonce) == NCP_OK);
    }
    for (i = 0; i < 24; i++)
        for (j = i + 1; j < 24; j++) CHECK(nonces[i] != nonces[j]);
    CHECK(strstr(g_tags, "NCMBREUS|") != NULL);
    nc_mb_shutdown(&M);
}

/* A late teardown of an old instance, after a new instance re-initialised
 * the same block, touches nothing; nor does the old instance's frame loop. */
static void test_late_teardown_of_old_instance(void)
{
    uint8_t p0[NCP_PAGE_SIZE];
    boot();
    connect(&M, &H, 3, 0x5EED0001u);
    CHECK(dev_init(&M2, 3));              /* relaunch before M's prepare_unload */
    CHECK(M2.mb_addr == M.mb_addr && M2.nonce != M.nonce);
    memcpy(p0, at(M2.mb_addr), NCP_PAGE_SIZE);
    snap();
    nc_mb_frame(&M);                      /* stale instance: goes quiet */
    nc_mb_poll(&M);
    CHECK(!nc_mb_send_prompt(&M, "x", 1));
    nc_mb_cancel(&M);
    nc_mb_shutdown(&M);
    check_writes(0, 0, __LINE__);
    CHECK(memcmp(p0, at(M2.mb_addr), NCP_PAGE_SIZE) == 0);
    CHECK(ncp_mailbox_check(at(M2.mb_addr), M2.nonce) == NCP_OK);
    /* The new instance works: a daemon attaches to the new nonce. */
    CHECK(host_attach(&H2, M2.mb_addr, M2.nonce, 0x5EED0009u) == NCP_OK);
    step(&M2, &H2);
    step(&M2, &H2);
    CHECK(M2.state == NC_MB_CONNECTED);
    /* The old daemon's guard refuses: the nonce changed. */
    H.refused = 0;
    host_flush(&H);
    CHECK(H.refused == 7);
    nc_mb_shutdown(&M2);
}

/* No proof, no reuse: a new block, and the old one untouched. */
static void test_no_reuse_without_proof(void)
{
    uint32_t addr, nonce, i, allocs;
    uint8_t old[NCP_MAILBOX_SIZE];

    /* (a) Reboot: the ring is reset, old bytes (valid magic and nonce) stay. */
    boot();
    CHECK(dev_init(&M, 3));
    addr = M.mb_addr;
    nonce = M.nonce;
    memcpy(old, at(addr), NCP_MAILBOX_SIZE);
    ring_reset();
    allocs = g_allocs;
    CHECK(dev_init(&M, 3));
    CHECK(M.mb_addr != addr && g_allocs == allocs + 1 && !M.reused);
    CHECK(memcmp(old, at(addr), NCP_MAILBOX_SIZE) == 0);
    CHECK(rd32(at(addr) + NCP_HDR_NONCE) == nonce);
    nc_mb_shutdown(&M);
    CHECK(memcmp(old, at(addr), NCP_MAILBOX_SIZE) == 0);

    /* (b) The entry scrolled out of the 256-entry ring. */
    boot();
    CHECK(dev_init(&M, 3));
    addr = M.mb_addr;
    nc_mb_shutdown(&M);
    for (i = 0; i < 256; i++) ring_log("APPADD", i, 0);
    allocs = g_allocs;
    CHECK(dev_init(&M, 3));
    CHECK(M.mb_addr != addr && g_allocs == allocs + 1);
    nc_mb_shutdown(&M);

    /* (c) The newest entry names a block whose page 0 is neither that
     * session nor torn down: refused, and not written. */
    boot();
    CHECK(dev_init(&M, 3));
    addr = M.mb_addr;
    nc_mb_shutdown(&M);
    at(addr)[100] = 0x5A;                 /* page 0 not all zero any more */
    memcpy(old, at(addr), NCP_MAILBOX_SIZE);
    allocs = g_allocs;
    CHECK(dev_init(&M, 3));
    CHECK(M.mb_addr != addr && g_allocs == allocs + 1);
    CHECK(memcmp(old, at(addr), NCP_MAILBOX_SIZE) == 0);
    nc_mb_shutdown(&M);

    /* (d) No boot report / ring. */
    boot();
    CHECK(dev_init(&M, 3));
    addr = M.mb_addr;
    nc_mb_shutdown(&M);
    g_ring_addr = 0;
    allocs = g_allocs;
    CHECK(dev_init(&M, 3));
    CHECK(M.mb_addr != addr && g_allocs == allocs + 1);
    nc_mb_shutdown(&M);
}

/* lowbias32 and its inverse, to steer the first nonce candidate. */
static uint32_t mix(uint32_t x)
{
    x ^= x >> 16; x *= 0x7feb352du; x ^= x >> 15; x *= 0x846ca68bu; x ^= x >> 16;
    return x;
}
static uint32_t unmix(uint32_t x)
{
    x ^= x >> 16; x *= 0x43021123u; x ^= x >> 15 ^ x >> 30; x *= 0x1d69e2a5u; x ^= x >> 16;
    return x;
}

static uint32_t ring_count(void) { return rd32(at(RING_ADDR) + 8); }

/* The random input that makes mailbox.c's first nonce candidate equal want,
 * given the ring count it will see and the block address (pick_nonce). */
static uint32_t steer(uint32_t want, uint32_t count, uint32_t mb)
{
    return unmix(want) ^ mix(mb) ^ mix(count * 0x9E3779B1u + 0x632BE5ABu);
}

/* pick_nonce, as documented: the first candidate that is not 0 and not
 * one of the two previous nonces. count: ring count when it ran. */
static uint32_t model_nonce(uint32_t count, uint32_t mb, uint32_t avoid1, uint32_t avoid2)
{
    uint32_t r = g_rand ^ mix(count * 0x9E3779B1u + 0x632BE5ABu), i, n = 0;
    for (i = 0; i < 8; i++) {
        n = mix(r ^ mix(mb + i * 0x9E3779B9u));
        if (n && n != avoid1 && n != avoid2) break;
    }
    return n;
}

static void test_nonce_never_zero_or_repeated(void)
{
    uint32_t addr, prev, next_raw, next_mb;
    CHECK(unmix(mix(0x12345678u)) == 0x12345678u && mix(unmix(7u)) == 7u);
    boot();
    /* Fresh block: random input that makes the first candidate 0 (init logs
     * NCMBALOC before it draws the nonce). */
    next_raw = g_heap_next + 8u;
    next_mb = (next_raw + 511u) & ~511u;
    g_rand = steer(0, ring_count() + 1u, next_mb);
    CHECK(dev_init(&M, 3));
    CHECK(M.mb_addr == next_mb && M.nonce != 0);
    CHECK(M.nonce == model_nonce(ring_count() - 2u, next_mb, 0, 0));   /* 2nd candidate */
    CHECK(M.nonce == mix(unmix(0) ^ mix(next_mb) ^ mix(next_mb + 0x9E3779B9u)));
    addr = M.mb_addr;
    prev = M.nonce;
    /* Reuse after teardown: first candidate = the old nonce (init logs
     * NCMBREUS first). */
    nc_mb_shutdown(&M);
    g_rand = steer(prev, ring_count() + 1u, addr);
    CHECK(dev_init(&M, 3));
    CHECK(M.mb_addr == addr && M.nonce != prev && M.nonce != 0);
    /* Here the 2nd candidate is 0 as well (prev came from the same steering),
     * so this also takes the third. */
    CHECK(M.nonce == model_nonce(ring_count() - 2u, addr, prev, 0));
    prev = M.nonce;
    g_rand = steer(prev, ring_count() + 1u, addr);
    CHECK(dev_init(&M, 3));
    CHECK(M.nonce != prev && M.nonce != 0);
    CHECK(M.nonce == model_nonce(ring_count() - 2u, addr, prev, prev));
    nc_mb_shutdown(&M);
}

static void test_republish_before_scrolling_out(void)
{
    nc_mb_ring_info ri;
    uint32_t i, base;
    boot();
    CHECK(dev_init(&M, 3));
    nc_mb_ring_scan(&(nc_mb_env){ .map = f_map, .ring_addr = f_ring_addr }, &ri);
    base = ri.count;
    for (i = 0; i < NC_MB_REPUB_ENTRIES - 2; i++) ring_log("PKAPP", i, 0);
    g_now += NC_MB_REPUB_CHECK_MS;
    dev_poll(&M);
    nc_mb_ring_scan(&(nc_mb_env){ .map = f_map, .ring_addr = f_ring_addr }, &ri);
    CHECK(ri.count <= base + NC_MB_REPUB_ENTRIES);   /* not yet */
    for (i = 0; i < 8; i++) ring_log("PKAPP", i, 0);
    g_now += NC_MB_REPUB_CHECK_MS;
    dev_poll(&M);
    for (i = 0; i < 60; i++) ring_log("APPADD", i, 0);   /* 256 since init */
    nc_mb_ring_scan(&(nc_mb_env){ .map = f_map, .ring_addr = f_ring_addr }, &ri);
    CHECK(ri.addr == M.mb_addr && ri.nonce == M.nonce);   /* still findable */
    nc_mb_shutdown(&M);
}

static void test_cache_sync_points(void)
{
    uint32_t before;
    boot();
    CHECK(dev_init(&M, 3));
    CHECK(g_syncs == 2 && g_sync_bad == 0);             /* whole box, then page 0 */
    before = g_syncs;
    dev_frame(&M);
    CHECK(g_syncs == before + 1);                       /* page 0 after commit */
    before = g_syncs;
    dev_poll(&M);
    CHECK(g_syncs == before + 2);                       /* host pages, then page 0 */
    nc_mb_shutdown(&M);
    CHECK(g_sync_bad == 0);
    CHECK(strstr(g_tags, "NCMBCACH|") != NULL);
    /* Off: no calls, everything else the same. */
    boot();
    g_cache_on = 0;
    connect(&M, &H, 3, 0x5EED0001u);
    CHECK(g_syncs == 0 && M.cache_syncs == 0);
    nc_mb_shutdown(&M);
}

/* Garbage in the trace ring (pointer, header, entries) is never dereferenced
 * outside env.map's RAM; ASan would flag any access past the fake RAM. */
static void test_hostile_ring(void)
{
    static const uint32_t ring_ptrs[] = {
        0, 1, 2, 0xFFFFFFFCu, 0xFFFFFFF0u, RAM_BASE - 16u, RAM_BASE + RAM_SIZE - 16u,
        RAM_BASE + RAM_SIZE - NC_MB_TRACE_BYTES + 4u, RAM_BASE + RAM_SIZE, RING_ADDR + 2u,
    };
    static const uint32_t mb_addrs[] = {
        0, 0xFFFFFE00u, 0xFFFFF000u, RAM_BASE - 512u, RAM_BASE + RAM_SIZE - 512u,
        RAM_BASE + RAM_SIZE - 2048u, RAM_BASE + RAM_SIZE, RAM_BASE + 0x3001u, 0x80000000u,
    };
    uint32_t i, k, x = 99;
    for (i = 0; i < sizeof ring_ptrs / sizeof ring_ptrs[0]; i++) {
        boot();
        ring_log("NCMB", HEAP_START + 0x1000u, 5);
        g_ring_addr = ring_ptrs[i];
        CHECK(dev_init(&M, 3));
        CHECK(!M.reused);
        nc_mb_shutdown(&M);
    }
    for (i = 0; i < sizeof mb_addrs / sizeof mb_addrs[0]; i++) {
        boot();
        /* A torn-down page 0 where one fits, so only the range check (the
         * whole mailbox must be RAM) or the alignment can refuse it. */
        if (mb_addrs[i] >= RAM_BASE && mb_addrs[i] - RAM_BASE <= RAM_SIZE - NCP_PAGE_SIZE)
            memset(at(mb_addrs[i]), 0, NCP_PAGE_SIZE);
        ring_log("NCMB", mb_addrs[i], 0x1234u);
        CHECK(dev_init(&M, 3));
        CHECK(!M.reused);
        dev_poll(&M);
        nc_mb_shutdown(&M);
    }
    /* A well-formed ring header where the whole ring is not RAM. */
    for (i = 0; i < 2; i++) {
        uint32_t ra = i ? RAM_BASE + RAM_SIZE - 16u : RAM_BASE + RAM_SIZE - NC_MB_TRACE_BYTES + 16u;
        boot();
        wr32(at(ra), NC_MB_TRACE_MAGIC);
        wr32(at(ra) + 4, 1);
        wr32(at(ra) + 8, 1);
        g_ring_addr = ra;
        CHECK(dev_init(&M, 3));
        CHECK(!M.reused);
        nc_mb_shutdown(&M);
    }
    /* Header garbage: bad magic, index out of range, count not matching. */
    for (i = 0; i < 4; i++) {
        uint8_t *r = at(RING_ADDR);
        boot();
        ring_log("NCMB", HEAP_START + 0x1000u, 5);
        if (i == 0) wr32(r, 0x11111111u);
        if (i == 1) wr32(r + 4, 300u);
        if (i == 2) wr32(r + 8, 0xFFFFFFFFu);
        if (i == 3) { wr32(r + 4, 255u); wr32(r + 8, 0xFFFFFFFFu); }   /* consistent, huge */
        CHECK(dev_init(&M, 3));
        CHECK(!M.reused);
        nc_mb_shutdown(&M);
    }
    /* Random rings. Whatever an entry names, the device writes only page 0
     * of the block it ends up with (DEV checks every call). */
    for (k = 0; k < 1000; k++) {
        uint8_t *r;
        boot();
        r = at(RING_ADDR);
        for (i = 0; i < NC_MB_TRACE_BYTES; i++) {
            x = x * 1664525u + 1013904223u;
            r[i] = (uint8_t)(x >> 24);
        }
        x = x * 1664525u + 1013904223u;
        if (x & 1u) {                       /* a well-formed header, garbage entries */
            uint32_t cnt = x >> 8;
            wr32(r, NC_MB_TRACE_MAGIC);
            wr32(r + 4, cnt & 255u);
            wr32(r + 8, cnt);
            for (i = 0; i < 256; i += 7) memcpy(r + 16 + 16 * i, "NCMB    ", 8);
            if (x & 2u) {                   /* some plausible addresses too */
                wr32(r + 16 + 16 * ((cnt - 1u) & 255u) + 8,
                     RAM_BASE + ((x >> 3) & (RAM_SIZE - 1u) & ~511u));
            }
        }
        if (dev_init(&M, 3)) {
            dev_frame(&M);
            dev_poll(&M);
            nc_mb_shutdown(&M);
        }
    }
}

static void test_status_texts(void)
{
    CHECK(strcmp(NC_MB_ST_WAITING, "Waiting for host") == 0);
    CHECK(strcmp(NC_MB_ST_CONNECTED, "Connected") == 0);
    CHECK(strcmp(NC_MB_ST_LOST, "Host lost") == 0);
}

int main(void)
{
    g_ram = malloc(RAM_SIZE);
    g_snap = malloc(RAM_SIZE);
    if (!g_ram || !g_snap) return 2;

    test_status_texts();
    test_init_publishes_fresh_block();
    test_alloc_failure_writes_nothing();
    test_heartbeat_every_tick();
    test_status_transitions();
    test_exchange_in_order();
    test_error_then_end();
    test_cancel_sends_cancel();
    test_long_prompt_fragments();
    test_send_fails_when_ring_full();
    test_prompt_payload_before_counter();
    test_torn_host_write_not_consumed();
    test_duplicate_and_gap();
    test_debug_frames_negotiated();
    test_debug_frames_ignored_unless_negotiated();
    test_version_mismatch();
    test_new_host_ends_exchange();
    test_ping_and_reentrant_callbacks();
    test_shutdown_clears_magic_and_keeps_block();
    test_relaunch_reuses_with_ring_proof();
    test_late_teardown_of_old_instance();
    test_no_reuse_without_proof();
    test_nonce_never_zero_or_repeated();
    test_republish_before_scrolling_out();
    test_cache_sync_points();
    test_hostile_ring();

    free(g_ram);
    free(g_snap);
    printf("mailbox: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
