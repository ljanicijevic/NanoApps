/*
 * mailbox.c - device side of the NanoClaude USB mailbox. See mailbox.h for
 * the memory rules and docs/protocol.md for the protocol.
 *
 * Plain C99 with no hb_* call and no allocation of its own: every device
 * service comes in through nc_mb_env. Protocol work is done by lib/ncproto
 * (compiled into the app, not copied), whose device-role calls write only
 * page 0 of the mailbox. The only stores this file makes itself are to the
 * nc_mb struct (the app's static data). No division or modulo by a variable,
 * so the device build needs no libgcc helpers.
 */
#include "mailbox.h"

#include <string.h>

/* ---- small helpers -------------------------------------------------------- */

static uint32_t rd32(const volatile uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint16_t rd16(const volatile uint8_t *p)
{
    return (uint16_t)(p[0] | (p[1] << 8));
}

/* A bijective 32-bit mixer (lowbias32). */
static uint32_t mix(uint32_t x)
{
    x ^= x >> 16; x *= 0x7feb352du;
    x ^= x >> 15; x *= 0x846ca68bu;
    x ^= x >> 16;
    return x;
}

static uint32_t now(const nc_mb *m)
{
    return m->env.now_ms(m->env.ctx);
}

static void tlog(const nc_mb *m, const char *tag, uint32_t v1, uint32_t v2)
{
    if (m->env.log)
        m->env.log(m->env.ctx, tag, v1, v2);
}

/* ---- the one cache-maintenance point (docs/protocol.md section 7) ---------
 *
 * Every data-cache operation on the mailbox goes through here, so #9 can
 * switch it on or off (NC_CACHE_SYNC in the Makefile selects env.cache_sync)
 * or tune where it runs without touching anything else. Called with:
 *   - the whole mailbox, before ncp_dev_init (drops stale lines; writes back
 *     any dirty line a previous owner of the memory left, before the host
 *     can know the address);
 *   - pages 1 to 7, before each poll reads the host's header and ring (the
 *     device never stores there, so this only invalidates);
 *   - page 0, after each commit and after teardown (makes the header and
 *     D2H frames visible to the USB read path).
 * cache_syncs is reported in the "NCMBSTAT" trace entry next to rx_torn, the
 * count of polls whose next H2D frame did not validate: a stale cache shows
 * up there first. */
static void cache_sync(nc_mb *m, uint32_t off, uint32_t len)
{
    if (!m->env.cache_sync || !m->mb)
        return;
    m->env.cache_sync(m->env.ctx, m->mb + off, len);
    m->cache_syncs++;
}

/* Does page 0 still carry this instance's session? Only this instance's own
 * code writes page 0 while it runs, so this holds unless some other instance
 * of the app re-initialised the block (an old instance whose frame loop or
 * timer somehow ran after a newer one started). Checked before every write
 * path, so such an instance goes quiet instead of overwriting the newer
 * session: the same rule ncp_dev_teardown applies. */
static bool owned(nc_mb *m)
{
    if (m->state == NC_MB_OFF || !m->mb)
        return false;
    if (rd32(m->mb + NCP_HDR_MAGIC) == NCP_DEV_MAGIC &&
        rd32(m->mb + NCP_HDR_NONCE) == m->nonce)
        return true;
    tlog(m, "NCMBGONE", m->mb_addr, m->nonce);
    m->state = NC_MB_OFF;              /* no callbacks, no writes from here on */
    m->mb = 0;
    m->cb = 0;
    return false;
}

static void commit(nc_mb *m)
{
    ncp_commit(&m->s);
    cache_sync(m, NCP_DEV_AREA_OFF, NCP_DEV_AREA_SIZE);
}

static void set_state(nc_mb *m, nc_mb_state st)
{
    const char *text;

    if (m->state == st)
        return;
    m->state = st;
    switch (st) {
    case NC_MB_WAITING:   text = NC_MB_ST_WAITING; break;
    case NC_MB_CONNECTED: text = NC_MB_ST_CONNECTED; break;
    case NC_MB_LOST:      text = NC_MB_ST_LOST; break;
    case NC_MB_VERSION:   text = NC_MB_ST_VERSION; break;
    default:              return;
    }
    if (m->cb && m->cb->on_status)
        m->cb->on_status(m->ui, text);
}

/* ---- the trace ring -------------------------------------------------------- */

static int is_ncmb_tag(const volatile uint8_t *t)
{
    uint32_t i;

    if (t[0] != 'N' || t[1] != 'C' || t[2] != 'M' || t[3] != 'B')
        return 0;
    for (i = 4; i < 8; i++)            /* hb_trace pads with spaces */
        if (t[i] != ' ' && t[i] != 0)
            return 0;
    return 1;
}

void nc_mb_ring_scan(const nc_mb_env *env, nc_mb_ring_info *out)
{
    const volatile uint8_t *r;
    uint32_t ra, idx, count, n, k;

    memset(out, 0, sizeof *out);
    if (!env || !env->ring_addr || !env->map)
        return;
    ra = env->ring_addr(env->ctx);
    if (ra == 0 || (ra & 3u))
        return;
    r = (const volatile uint8_t *)env->map(env->ctx, ra, NC_MB_TRACE_BYTES);
    if (!r)
        return;
    /* The invariant every hb_trace_log keeps (sdk/hb_trace.c ring_valid). */
    idx = rd32(r + 4);
    count = rd32(r + 8);
    if (rd32(r) != NC_MB_TRACE_MAGIC || idx >= NC_MB_TRACE_SLOTS || count == 0 ||
        (count & (NC_MB_TRACE_SLOTS - 1u)) != idx)
        return;
    out->count = count;
    /* Newest first. Only the last min(count, 256) slots were written in this
     * boot: the resident resets count to 0 when it attaches the ring. */
    n = count < NC_MB_TRACE_SLOTS ? count : NC_MB_TRACE_SLOTS;
    for (k = 0; k < n; k++) {
        uint32_t slot = (idx + NC_MB_TRACE_SLOTS - 1u - k) & (NC_MB_TRACE_SLOTS - 1u);
        const volatile uint8_t *e = r + 16u + 16u * slot;
        if (is_ncmb_tag(e)) {
            out->addr = rd32(e + 8);
            out->nonce = rd32(e + 12);
            return;
        }
    }
}

/* The block named by the newest NCMB entry of this boot's ring, if it may be
 * reused: the entry is the proof that this app allocated it in this boot,
 * and blocks are never freed, so it is still ours. As a second check its
 * page 0 must still be that entry's session (magic, version, pages, nonce),
 * or all zero (torn down by ncp_dev_teardown). Anything else: no reuse. */
static uint8_t *reusable(const nc_mb_env *env, const nc_mb_ring_info *ri)
{
    uint8_t *p;
    uint32_t i;

    if (ri->addr == 0 || ri->nonce == 0 || (ri->addr & (NCP_MAILBOX_ALIGN - 1u)))
        return 0;
    p = (uint8_t *)env->map(env->ctx, ri->addr, NCP_MAILBOX_SIZE);
    if (!p)
        return 0;
    if (rd32(p + NCP_HDR_MAGIC) == NCP_DEV_MAGIC &&
        rd16(p + NCP_HDR_VERSION) == NCP_PROTO_VERSION &&
        rd16(p + NCP_HDR_PAGES) == NCP_MAILBOX_PAGES &&
        rd32(p + NCP_HDR_NONCE) == ri->nonce)
        return p;
    for (i = 0; i < NCP_DEV_AREA_SIZE; i++)
        if (p[i] != 0)
            return 0;
    return p;
}

/* A non-zero nonce that differs from avoid1 and avoid2 (the previous
 * session's nonce at this address, from the ring entry and from page 0).
 *
 * Inputs: env.random32 (on the device the microsecond counter at launch),
 * the block address, and the trace ring's entry count, which only grows
 * within a boot (every launch logs at least "NCMB"). For a fixed random
 * input and address the candidate is a bijection of the count, so two
 * launches in one boot never draw the same first candidate even if the
 * clock repeated; across boots the clock differs. mix is a bijection, so the
 * candidates for i = 0, 1, 2 are pairwise distinct and the loop ends by its
 * third pass. */
static uint32_t pick_nonce(const nc_mb *m, uint32_t avoid1, uint32_t avoid2)
{
    nc_mb_ring_info ri;
    uint32_t r = m->env.random32 ? m->env.random32(m->env.ctx) : 0;
    uint32_t i, n = 1;

    nc_mb_ring_scan(&m->env, &ri);
    r ^= mix(ri.count * 0x9E3779B1u + 0x632BE5ABu);
    for (i = 0; i < 8u; i++) {
        n = mix(r ^ mix(m->mb_addr + i * 0x9E3779B9u));
        if (n != 0 && n != avoid1 && n != avoid2)
            return n;
    }
    return n ? n : 1u;                 /* not reached */
}

static void publish(nc_mb *m)
{
    nc_mb_ring_info ri;

    tlog(m, "NCMB", m->mb_addr, m->nonce);
    nc_mb_ring_scan(&m->env, &ri);
    m->pub_count = ri.count;
}

/* ---- outgoing queue -------------------------------------------------------- */

static void ctl_push(nc_mb *m, uint8_t type, uint8_t flags, uint32_t ref,
                     uint32_t arg, const void *payload, uint32_t len)
{
    nc_mb_ctl *c;

    if (m->ctl_count >= NC_MB_CTL_QUEUE) {
        m->ctl_dropped++;
        return;
    }
    if (len > NCP_MAX_PAYLOAD)
        len = (uint32_t)ncp_utf8_cut((const uint8_t *)payload, len, NCP_MAX_PAYLOAD);
    c = &m->ctl[(m->ctl_head + m->ctl_count) & (NC_MB_CTL_QUEUE - 1u)];
    c->type = type;
    c->flags = flags;
    c->len = (uint16_t)len;
    c->ref = ref;
    c->arg = arg;
    if (len)
        memcpy(c->payload, payload, len);
    m->ctl_count++;
}

static void ctl_error(nc_mb *m, uint32_t code, uint32_t ref, const char *reason)
{
    ctl_push(m, NCP_T_ERROR, 0, ref, code, reason, (uint32_t)strlen(reason));
}

static void clear_queue(nc_mb *m)
{
    m->ctl_head = m->ctl_count = 0;
    m->prompt_len = m->prompt_off = 0;
}

/* Send what fits, in order: control frames, then prompt fragments. A frame
 * that does not fit stays queued (NCP_E_FULL changes nothing in the ring). */
static void flush(nc_mb *m)
{
    ncp_frame f;
    int r;

    while (m->ctl_count) {
        nc_mb_ctl *c = &m->ctl[m->ctl_head];
        f.type = c->type;
        f.flags = c->flags;
        f.len = c->len;
        f.seq = 0;
        f.ref = c->ref;
        f.arg = c->arg;
        f.payload = c->payload;
        r = ncp_send(&m->s, &f);
        if (r == NCP_E_FULL || r == NCP_E_DETACHED)
            return;                    /* retry on a later poll */
        /* Sent, or unsendable (dropped rather than retried forever). */
        m->ctl_head = (m->ctl_head + 1u) & (NC_MB_CTL_QUEUE - 1u);
        m->ctl_count--;
    }
    while (m->prompt_off < m->prompt_len) {
        uint32_t rem = m->prompt_len - m->prompt_off;
        uint32_t n = (uint32_t)ncp_utf8_cut(m->prompt + m->prompt_off, rem, NCP_MAX_PAYLOAD);
        f.type = NCP_T_PROMPT;
        f.flags = n < rem ? NCP_F_MORE : 0;
        f.len = (uint16_t)n;
        f.seq = 0;
        f.ref = m->prompt_xid;
        f.arg = 0;
        f.payload = m->prompt + m->prompt_off;
        r = ncp_send(&m->s, &f);
        if (r == NCP_E_FULL || r == NCP_E_DETACHED)
            return;
        if (r != NCP_OK) {
            m->prompt_len = m->prompt_off = 0;
            return;
        }
        m->prompt_off += n;
    }
}

/* ---- session events -------------------------------------------------------- */

/* End an exchange in progress for the UI (protocol.md 9.1 step 4, 9.3). */
static void drop_exchange(nc_mb *m, const char *why)
{
    bool tell = m->open && !m->reported;

    m->open = false;
    m->reported = false;
    if (tell && m->cb && m->cb->on_error)
        m->cb->on_error(m->ui, why);
}

static void reset_exchange_state(nc_mb *m)
{
    clear_queue(m);
    m->xid = 0;
    m->inject_len = 0;
    m->inject_more = false;
    m->shot_pending = false;
}

static void new_peer(nc_mb *m)
{
    ncp_info inf;

    ncp_session_info(&m->s, &inf);
    tlog(m, "NCMBPEER", inf.epoch, m->nonce);
    m->peer_hb = inf.peer_heartbeat;
    m->peer_hb_ms = now(m);
    reset_exchange_state(m);
    ctl_push(m, NCP_T_HELLO, 0, 0, 0, m->hello, (uint32_t)strlen(m->hello));
    set_state(m, NC_MB_WAITING);
    drop_exchange(m, "host reconnected");
}

/* NCP_E_CORRUPT: the session is broken. Tear page 0 down and start a new
 * session in the same block with a new nonce (protocol.md 9.3). */
static void reset_session(nc_mb *m, int why)
{
    uint32_t old = m->nonce;

    m->resets++;
    tlog(m, "NCMBRST ", (uint32_t)(-why), m->resets);
    ncp_dev_teardown(&m->s);
    cache_sync(m, NCP_DEV_AREA_OFF, NCP_DEV_AREA_SIZE);
    m->nonce = pick_nonce(m, old, 0);
    ncp_dev_init(&m->s, m->mb, m->nonce, m->caps);
    cache_sync(m, NCP_DEV_AREA_OFF, NCP_DEV_AREA_SIZE);
    publish(m);
    reset_exchange_state(m);
    m->peer_hb_ms = now(m);
    set_state(m, NC_MB_WAITING);
    drop_exchange(m, "link reset");
}

static void handle(nc_mb *m, const ncp_frame *f)
{
    const nc_transport_cb *cb = m->cb;
    char reason[NCP_MAX_PAYLOAD + 1];

    switch (f->type) {
    case NCP_T_HELLO:
        tlog(m, "NCMBHELO", f->arg, m->nonce);
        m->was_connected = true;
        m->peer_hb_ms = now(m);
        set_state(m, NC_MB_CONNECTED);
        break;
    case NCP_T_TEXT_DELTA:
        if (m->open && !m->reported && f->ref == m->xid && f->len && cb->on_text_delta)
            cb->on_text_delta(m->ui, (const char *)f->payload, f->len);
        break;
    case NCP_T_END:
        if (m->open && f->ref == m->xid) {
            bool tell = !m->reported;
            m->open = false;
            m->reported = false;
            if (tell && cb->on_end)
                cb->on_end(m->ui, (int)f->arg);
        }
        break;
    case NCP_T_ERROR:
        memcpy(reason, f->payload, f->len);
        reason[f->len] = 0;
        if (f->len == 0) {
            reason[0] = '?';
            reason[1] = 0;
        }
        if (m->open && f->ref == m->xid) {
            /* The END that follows closes the exchange; the UI has ended it
             * already (transport.h: deltas, then one on_end OR one on_error). */
            if (!m->reported) {
                m->reported = true;
                if (cb->on_error)
                    cb->on_error(m->ui, reason);
            }
        } else if (f->arg == NCP_ERR_PROTOCOL || f->arg == NCP_ERR_VERSION ||
                   f->arg == NCP_ERR_UNSUPPORTED ||
                   (f->arg == NCP_ERR_INTERNAL && f->ref == 0)) {
            if (cb->on_error)
                cb->on_error(m->ui, reason);
        }
        /* Otherwise it refers to an exchange that is over: dropped. */
        break;
    case NCP_T_PING:
        if (!(f->flags & NCP_F_REPLY))
            ctl_push(m, NCP_T_PING, NCP_F_REPLY, f->ref, 0, f->payload, f->len);
        break;
    case NCP_T_DEBUG_INJECT:
        /* ncp_recv already refused it unless NCP_CAP_DEBUG_INJECT was
         * advertised. The first fragment replaces the text. */
        if (!m->inject_more)
            m->inject_len = 0;
        {
            uint32_t room = NC_MB_TEXT_MAX - m->inject_len;
            uint32_t n = (uint32_t)ncp_utf8_cut(f->payload, f->len, room);
            if (n)
                memcpy(m->inject + m->inject_len, f->payload, n);
            m->inject_len += n;
        }
        m->inject_more = (f->flags & NCP_F_MORE) != 0;
        /* on_inject types AND sends; text without NCP_INJECT_SEND has no
         * matching callback and is dropped (docs/DECISIONS.md). */
        if (!m->inject_more && (f->arg & NCP_INJECT_SEND) && cb->on_inject)
            cb->on_inject(m->ui, (const char *)m->inject, m->inject_len);
        break;
    case NCP_T_DEBUG_SCREENSHOT:
        /* A request (ncp_recv refused it unless advertised, and refuses the
         * REPLY form from the host). */
        if (m->shot_pending) {
            ctl_push(m, NCP_T_DEBUG_SCREENSHOT, NCP_F_REPLY, f->ref, NCP_ERR_INTERNAL, 0, 0);
            break;
        }
        m->shot_pending = true;
        m->shot_ref = f->ref;
        m->shot_due_ms = now(m) + NC_MB_SHOT_REPLY_MS;
        if (cb->on_screenshot)
            cb->on_screenshot(m->ui);
        break;
    default:
        break;                         /* ncp_recv rejects the rest by direction */
    }
}

/* Take every frame the host has published, up to a bound per poll. */
static void receive(nc_mb *m)
{
    uint32_t i;

    for (i = 0; i < 64u; i++) {
        ncp_frame f;
        int r = ncp_recv(&m->s, m->rx, sizeof m->rx, &f);

        if (r == NCP_OK) {
            if (m->state == NC_MB_VERSION)
                continue;              /* incompatible host: say nothing more */
            handle(m, &f);
            if (m->state == NC_MB_OFF)
                return;                /* a callback shut the transport down */
            continue;
        }
        switch (r) {
        case NCP_E_VERSION:
            /* HELLO with another version: answer once, then stay silent until
             * a new host session (protocol.md section 11). */
            clear_queue(m);
            ctl_error(m, NCP_ERR_VERSION, f.seq, "version mismatch");
            drop_exchange(m, "host version mismatch");
            set_state(m, NC_MB_VERSION);
            continue;
        case NCP_E_UNSUPPORTED:
            if (m->state != NC_MB_VERSION)
                ctl_error(m, NCP_ERR_UNSUPPORTED, f.seq, "unsupported");
            continue;
        case NCP_E_TYPE:
        case NCP_E_DIR:
        case NCP_E_FLAGS:
        case NCP_E_UTF8:
        case NCP_E_PROTO:
            if (m->state != NC_MB_VERSION)
                ctl_error(m, NCP_ERR_PROTOCOL, f.seq, "protocol error");
            continue;
        case NCP_E_CORRUPT:
            reset_session(m, r);
            return;
        default:                       /* EMPTY, TORN (retry next poll), DETACHED */
            return;
        }
    }
}

/* Host liveness for the status line: "Host lost" after NC_MB_HOST_LOST_MS
 * without a heartbeat change, or when the host header goes away. */
static void liveness(nc_mb *m, uint32_t t)
{
    ncp_info inf;

    ncp_session_info(&m->s, &inf);
    if (!inf.attached) {
        if (m->state == NC_MB_CONNECTED)
            set_state(m, NC_MB_LOST);
        return;
    }
    if (inf.peer_heartbeat != m->peer_hb) {
        m->peer_hb = inf.peer_heartbeat;
        m->peer_hb_ms = t;
        if (m->state == NC_MB_LOST && inf.hello_rx)
            set_state(m, NC_MB_CONNECTED);
    } else if (m->state == NC_MB_CONNECTED && t - m->peer_hb_ms >= NC_MB_HOST_LOST_MS) {
        tlog(m, "NCMBLOST", m->peer_hb, t - m->peer_hb_ms);
        set_state(m, NC_MB_LOST);
    }
}

static void housekeeping(nc_mb *m, uint32_t t)
{
    if (t - m->pub_check_ms >= NC_MB_REPUB_CHECK_MS) {
        nc_mb_ring_info ri;
        m->pub_check_ms = t;
        nc_mb_ring_scan(&m->env, &ri);
        /* Re-publish before our entry can scroll out of the 256-entry ring. */
        if (ri.count && ri.count - m->pub_count >= NC_MB_REPUB_ENTRIES)
            publish(m);
    }
    if (t - m->stat_ms >= NC_MB_STAT_MS) {
        ncp_info inf;
        m->stat_ms = t;
        ncp_session_info(&m->s, &inf);
        if (inf.rx_torn != m->stat_torn) {
            m->stat_torn = inf.rx_torn;
            tlog(m, "NCMBSTAT", inf.rx_torn, m->cache_syncs);
        }
    }
}

/* ---- public ---------------------------------------------------------------- */

bool nc_mb_init(nc_mb *m, const nc_mb_env *env, const nc_transport_cb *cb,
                void *ui, uint32_t caps, const char *hello)
{
    nc_mb_ring_info ri;
    uint8_t *p;
    uint32_t addr, t;

    if (!m)
        return false;
    memset(m, 0, sizeof *m);
    if (!env || !env->alloc || !env->map || !env->now_ms || !cb || !hello ||
        caps > 0xFFFFu || strlen(hello) > NCP_MAX_PAYLOAD)
        return false;
    m->env = *env;
    m->cb = cb;
    m->ui = ui;
    m->caps = caps;
    m->hello = hello;

    nc_mb_ring_scan(env, &ri);
    p = reusable(env, &ri);
    if (p) {
        addr = ri.addr;
        m->reused = 1;
        tlog(m, "NCMBREUS", addr, ri.nonce);
    } else {
        uint32_t raw = env->alloc(env->ctx, NC_MB_ALLOC_SIZE);
        if (!raw) {
            tlog(m, "NCMBNOMM", NC_MB_ALLOC_SIZE, 0);
            return false;
        }
        addr = (raw + (NCP_MAILBOX_ALIGN - 1u)) & ~(uint32_t)(NCP_MAILBOX_ALIGN - 1u);
        p = addr >= raw ? (uint8_t *)env->map(env->ctx, addr, NCP_MAILBOX_SIZE) : 0;
        if (!p) {
            tlog(m, "NCMBBADB", raw, NC_MB_ALLOC_SIZE);   /* leaked, never touched */
            return false;
        }
        tlog(m, "NCMBALOC", raw, NC_MB_ALLOC_SIZE);
    }
    m->mb = p;
    m->mb_addr = addr;
    m->nonce = pick_nonce(m, ri.nonce, rd32(p + NCP_HDR_NONCE));

    cache_sync(m, 0, NCP_MAILBOX_SIZE);
    ncp_dev_init(&m->s, p, m->nonce, caps);   /* page 0 only, magic last */
    cache_sync(m, NCP_DEV_AREA_OFF, NCP_DEV_AREA_SIZE);
    tlog(m, "NCMBCACH", env->cache_sync ? 1u : 0u, caps);
    publish(m);

    t = now(m);
    m->pub_check_ms = t;
    m->stat_ms = t;
    m->peer_hb_ms = t;
    set_state(m, NC_MB_WAITING);
    return true;
}

void nc_mb_frame(nc_mb *m)
{
    if (!m || !owned(m))
        return;
    commit(m);
}

void nc_mb_poll(nc_mb *m)
{
    uint32_t t;
    ncp_info inf;
    int r;

    if (!m || !owned(m))
        return;
    t = now(m);
    cache_sync(m, NCP_HOST_AREA_OFF, NCP_HOST_AREA_SIZE);
    r = ncp_dev_poll(&m->s);
    if (r == NCP_NEW_PEER) {
        new_peer(m);
    } else if (r == NCP_E_CORRUPT) {
        reset_session(m, r);
    }
    if (m->state == NC_MB_OFF)
        return;
    ncp_session_info(&m->s, &inf);
    if (inf.attached)
        receive(m);
    if (m->state == NC_MB_OFF)
        return;
    liveness(m, t);
    if (m->state == NC_MB_OFF)
        return;
    if (m->shot_pending && (int32_t)(t - m->shot_due_ms) >= 0) {
        m->shot_pending = false;
        ctl_push(m, NCP_T_DEBUG_SCREENSHOT, NCP_F_REPLY, m->shot_ref, 0, 0, 0);
    }
    flush(m);
    commit(m);
    housekeeping(m, t);
}

bool nc_mb_send_prompt(nc_mb *m, const char *utf8, uint32_t len)
{
    ncp_info inf;
    uint32_t first;

    if (!m || m->state != NC_MB_CONNECTED || !owned(m) || !utf8 || len == 0 ||
        len > NC_MB_TEXT_MAX || !ncp_utf8_valid((const uint8_t *)utf8, len))
        return false;
    if (m->open)
        nc_mb_cancel(m);               /* never two open exchanges (12.3) */
    flush(m);                          /* queued control frames go first */
    if (m->ctl_count || m->prompt_off < m->prompt_len)
        return false;
    first = (uint32_t)ncp_utf8_cut((const uint8_t *)utf8, len, NCP_MAX_PAYLOAD);
    ncp_session_info(&m->s, &inf);
    if (!inf.attached || inf.tx_free < NCP_FRAME_HDR_SIZE + first)
        return false;                  /* no room in the ring: not accepted */
    memcpy(m->prompt, utf8, len);
    m->prompt_len = len;
    m->prompt_off = 0;
    m->prompt_xid = ++m->xid;
    if (m->xid == 0)
        m->prompt_xid = m->xid = 1;    /* xids are non-zero */
    flush(m);                          /* payload into the ring ... */
    m->open = true;
    m->reported = false;
    commit(m);                         /* ... then the head, in the header */
    return true;
}

void nc_mb_cancel(nc_mb *m)
{
    if (!m || !owned(m) || !m->open)
        return;
    m->open = false;
    m->reported = false;
    /* Unsent fragments of this prompt are dropped; CANCEL goes alone. */
    m->prompt_len = m->prompt_off = 0;
    ctl_push(m, NCP_T_CANCEL, 0, m->xid, 0, 0, 0);
    flush(m);
    commit(m);
}

void nc_mb_shutdown(nc_mb *m)
{
    if (!m)
        return;
    if (m->state != NC_MB_OFF && m->mb) {
        /* Instance-scoped: touches page 0 only while it carries our nonce. */
        ncp_dev_teardown(&m->s);
        cache_sync(m, NCP_DEV_AREA_OFF, NCP_DEV_AREA_SIZE);
        tlog(m, "NCMBDOWN", m->mb_addr, m->nonce);
    }
    /* Forget the block (it is not freed: protocol.md section 2). */
    m->state = NC_MB_OFF;
    m->mb = 0;
    m->cb = 0;
    m->ui = 0;
    clear_queue(m);
    m->open = false;
}
