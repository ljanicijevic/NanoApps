/*
 * ncproto.c - NanoClaude protocol core. See ncproto.h and docs/protocol.md.
 *
 * Pure C99: no I/O, no allocation, no globals, no division (so the device
 * build needs no libgcc helpers). All multi-byte fields are little-endian and
 * accessed bytewise, so nothing here depends on alignment or host byte order.
 */
#include "ncproto.h"

#include <string.h>

/* Internal session state bits. */
#define ST_INIT      0x01u   /* session initialised */
#define ST_ATTACHED  0x02u   /* device: valid host header; host: epoch acked */
#define ST_HELLO_TX  0x04u   /* own HELLO sent */
#define ST_HELLO_RX  0x08u   /* peer HELLO received */
#define ST_TORN_POLL 0x10u   /* a torn frame was already counted since the last poll */
#define ST_REPLACED  0x20u   /* host: the device acknowledged our epoch, then moved on */

/* ---- Little-endian helpers ----------------------------------------------- */

static uint16_t rd16(const uint8_t *p)
{
    return (uint16_t)(p[0] | (p[1] << 8));
}

static uint32_t rd32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void wr16(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

static void wr32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

/* ---- Utilities ----------------------------------------------------------- */

uint32_t ncp_crc32(uint32_t crc, const uint8_t *data, size_t len)
{
    size_t i;
    int k;

    crc = ~crc;
    for (i = 0; i < len; i++) {
        crc ^= data[i];
        for (k = 0; k < 8; k++)
            crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
    }
    return ~crc;
}

bool ncp_utf8_valid(const uint8_t *s, size_t len)
{
    size_t i = 0;

    if (len && !s)
        return false;
    while (i < len) {
        uint8_t c = s[i];
        uint32_t need, min, cp, k;

        if (c == 0)
            return false;
        if (c < 0x80) {
            i++;
            continue;
        }
        if ((c & 0xE0) == 0xC0) {
            need = 1; cp = c & 0x1Fu; min = 0x80;
        } else if ((c & 0xF0) == 0xE0) {
            need = 2; cp = c & 0x0Fu; min = 0x800;
        } else if ((c & 0xF8) == 0xF0) {
            need = 3; cp = c & 0x07u; min = 0x10000;
        } else {
            return false;
        }
        if (len - i <= need)
            return false;
        for (k = 1; k <= need; k++) {
            uint8_t b = s[i + k];
            if ((b & 0xC0) != 0x80)
                return false;
            cp = (cp << 6) | (b & 0x3Fu);
        }
        if (cp < min || cp > 0x10FFFFu || (cp >= 0xD800u && cp <= 0xDFFFu))
            return false;
        i += need + 1;
    }
    return true;
}

size_t ncp_utf8_cut(const uint8_t *s, size_t len, size_t max)
{
    size_t k;

    if (max >= len)
        return len;
    k = max;
    while (k > 0 && (s[k] & 0xC0) == 0x80)
        k--;
    return k;
}

int ncp_seq_check(uint32_t *expected, uint32_t seq, uint32_t *gap)
{
    uint32_t diff;

    if (!expected)
        return NCP_E_ARG;
    diff = seq - *expected;            /* modulo 2^32 */
    if (gap)
        *gap = 0;
    if (diff == 0) {
        *expected = seq + 1;
        return NCP_SEQ_OK;
    }
    if (diff & 0x80000000u)            /* seq is behind expected */
        return NCP_SEQ_DUP;
    if (gap)
        *gap = diff;
    *expected = seq + 1;
    return NCP_SEQ_GAP;
}

uint32_t ncp_ring_used(uint32_t head, uint32_t tail, uint32_t size)
{
    return head >= tail ? head - tail : size - tail + head;
}

uint32_t ncp_ring_free(uint32_t head, uint32_t tail, uint32_t size)
{
    return size - 1 - ncp_ring_used(head, tail, size);
}

static uint32_t ring_adv(uint32_t off, uint32_t n, uint32_t size)
{
    off += n;                          /* n < size, off < size */
    if (off >= size)
        off -= size;
    return off;
}

static void ring_put(uint8_t *ring, uint32_t size, uint32_t off,
                     const uint8_t *src, uint32_t n)
{
    uint32_t first = size - off;

    if (first > n)
        first = n;
    if (first)
        memcpy(ring + off, src, first);
    if (n > first)
        memcpy(ring, src + first, n - first);
}

static void ring_get(const uint8_t *ring, uint32_t size, uint32_t off,
                     uint8_t *dst, uint32_t n)
{
    uint32_t first = size - off;

    if (first > n)
        first = n;
    if (first)
        memcpy(dst, ring + off, first);
    if (n > first)
        memcpy(dst + first, ring, n - first);
}

/* ---- Frames -------------------------------------------------------------- */

static int flags_ok(uint8_t type, uint8_t flags)
{
    uint8_t allowed = 0;

    switch (type) {
    case NCP_T_PROMPT:
    case NCP_T_DEBUG_INJECT:
        allowed = NCP_F_MORE;
        break;
    case NCP_T_PING:
    case NCP_T_DEBUG_SCREENSHOT:
        allowed = NCP_F_REPLY;
        break;
    default:
        break;
    }
    return (flags & (uint8_t)~allowed) == 0;
}

static int type_known(uint8_t type)
{
    return type >= NCP_T_HELLO && type <= NCP_T_DEBUG_SCREENSHOT;
}

int ncp_frame_check_dir(uint8_t type, uint8_t flags, uint32_t sender_role)
{
    if (!type_known(type))
        return NCP_E_TYPE;
    if (!flags_ok(type, flags))
        return NCP_E_FLAGS;
    switch (type) {
    case NCP_T_HELLO:
    case NCP_T_ERROR:
    case NCP_T_PING:
        return (sender_role == NCP_ROLE_DEVICE || sender_role == NCP_ROLE_HOST)
               ? NCP_OK : NCP_E_DIR;
    case NCP_T_PROMPT:
    case NCP_T_CANCEL:
        return sender_role == NCP_ROLE_DEVICE ? NCP_OK : NCP_E_DIR;
    case NCP_T_TEXT_DELTA:
    case NCP_T_END:
    case NCP_T_DEBUG_INJECT:
        return sender_role == NCP_ROLE_HOST ? NCP_OK : NCP_E_DIR;
    case NCP_T_DEBUG_SCREENSHOT:
        /* Host sends the request, the device sends the reply. */
        if (sender_role == NCP_ROLE_HOST)
            return (flags & NCP_F_REPLY) ? NCP_E_DIR : NCP_OK;
        if (sender_role == NCP_ROLE_DEVICE)
            return (flags & NCP_F_REPLY) ? NCP_OK : NCP_E_DIR;
        return NCP_E_DIR;
    default:
        return NCP_E_TYPE;
    }
}

/* Validate a frame for sending; returns NCP_OK or an error. */
static int frame_valid(const ncp_frame *f)
{
    if (!type_known(f->type))
        return NCP_E_TYPE;
    if (!flags_ok(f->type, f->flags))
        return NCP_E_FLAGS;
    if (f->len > NCP_MAX_PAYLOAD)
        return NCP_E_TOO_BIG;
    if (f->len && !f->payload)
        return NCP_E_ARG;
    if (!ncp_utf8_valid(f->payload, f->len))
        return NCP_E_UTF8;
    return NCP_OK;
}

uint32_t ncp_frame_seed(uint32_t nonce, uint32_t epoch)
{
    uint8_t b[8];

    wr32(b, nonce);
    wr32(b + 4, epoch);
    return ncp_crc32(0, b, sizeof b);
}

static void frame_hdr(uint8_t h[NCP_FRAME_HDR_SIZE], const ncp_frame *f, uint32_t seed)
{
    uint32_t crc;

    h[NCP_FRAME_TYPE] = f->type;
    h[NCP_FRAME_FLAGS] = f->flags;
    wr16(h + NCP_FRAME_LEN, f->len);
    wr32(h + NCP_FRAME_SEQ, f->seq);
    wr32(h + NCP_FRAME_REF, f->ref);
    wr32(h + NCP_FRAME_ARG, f->arg);
    crc = ncp_crc32(seed, h, NCP_FRAME_CRC);
    crc = ncp_crc32(crc, f->payload, f->len);
    wr32(h + NCP_FRAME_CRC, crc);
}

int ncp_frame_encode(uint8_t *out, size_t cap, const ncp_frame *f, uint32_t seed)
{
    int r;

    if (!out || !f)
        return NCP_E_ARG;
    r = frame_valid(f);
    if (r != NCP_OK)
        return r;
    if (cap < (size_t)NCP_FRAME_HDR_SIZE + f->len)
        return NCP_E_ARG;
    frame_hdr(out, f, seed);
    if (f->len)
        memcpy(out + NCP_FRAME_HDR_SIZE, f->payload, f->len);
    return NCP_FRAME_HDR_SIZE + f->len;
}

int ncp_frame_decode(const uint8_t *in, size_t avail, ncp_frame *f, uint32_t seed)
{
    uint16_t len;
    uint32_t crc;

    if (!in || !f)
        return NCP_E_ARG;
    if (avail < NCP_FRAME_HDR_SIZE)
        return NCP_E_TORN;
    len = rd16(in + NCP_FRAME_LEN);
    if (len > NCP_MAX_PAYLOAD)
        return NCP_E_TOO_BIG;
    if (avail < (size_t)NCP_FRAME_HDR_SIZE + len)
        return NCP_E_TORN;
    crc = ncp_crc32(seed, in, NCP_FRAME_CRC);
    crc = ncp_crc32(crc, in + NCP_FRAME_HDR_SIZE, len);
    if (crc != rd32(in + NCP_FRAME_CRC))
        return NCP_E_TORN;
    f->type = in[NCP_FRAME_TYPE];
    f->flags = in[NCP_FRAME_FLAGS];
    f->len = len;
    f->seq = rd32(in + NCP_FRAME_SEQ);
    f->ref = rd32(in + NCP_FRAME_REF);
    f->arg = rd32(in + NCP_FRAME_ARG);
    f->payload = in + NCP_FRAME_HDR_SIZE;
    if (!type_known(f->type))
        return NCP_E_TYPE;
    if (!flags_ok(f->type, f->flags))
        return NCP_E_FLAGS;
    if (!ncp_utf8_valid(f->payload, len))
        return NCP_E_UTF8;
    return NCP_FRAME_HDR_SIZE + len;
}

/* ---- Headers ------------------------------------------------------------- */

typedef struct hdr_view {
    uint32_t nonce, heartbeat, head, tail, epoch;
} hdr_view;

/* Snapshot and validate a side header. The magic is checked before the
 * checksum: it never changes while a session is live, so a wrong magic means
 * "no session here" (not yet published, or torn down), never a torn read. */
static int hdr_read(const uint8_t *src, uint32_t magic, hdr_view *v)
{
    uint8_t h[NCP_HDR_SIZE];

    memcpy(h, src, sizeof h);
    if (rd32(h + NCP_HDR_MAGIC) != magic)
        return NCP_E_MAGIC;
    if (ncp_crc32(0, h, NCP_HDR_CRC) != rd32(h + NCP_HDR_CRC))
        return NCP_E_TORN;
    if (rd16(h + NCP_HDR_VERSION) != NCP_PROTO_VERSION ||
        rd16(h + NCP_HDR_PAGES) != NCP_MAILBOX_PAGES)
        return NCP_E_VERSION;
    v->nonce = rd32(h + NCP_HDR_NONCE);
    v->heartbeat = rd32(h + NCP_HDR_HEARTBEAT);
    v->head = rd32(h + NCP_HDR_HEAD);
    v->tail = rd32(h + NCP_HDR_TAIL);
    v->epoch = rd32(h + NCP_HDR_EPOCH);
    return NCP_OK;
}

static void hdr_build(const ncp_session *s, uint8_t h[NCP_HDR_SIZE])
{
    memset(h, 0, NCP_HDR_SIZE);
    wr32(h + NCP_HDR_MAGIC,
         s->role == NCP_ROLE_DEVICE ? NCP_DEV_MAGIC : NCP_HOST_MAGIC);
    wr16(h + NCP_HDR_VERSION, NCP_PROTO_VERSION);
    wr16(h + NCP_HDR_PAGES, NCP_MAILBOX_PAGES);
    wr32(h + NCP_HDR_NONCE, s->nonce);
    wr32(h + NCP_HDR_HEARTBEAT, s->heartbeat);
    wr32(h + NCP_HDR_HEAD, s->tx_head);
    wr32(h + NCP_HDR_TAIL, s->rx_tail);
    wr32(h + NCP_HDR_EPOCH, s->epoch);
    wr32(h + NCP_HDR_CRC, ncp_crc32(0, h, NCP_HDR_CRC));
}

int ncp_mailbox_check(const uint8_t *page0, uint32_t nonce)
{
    hdr_view v;
    int r;

    if (!page0)
        return NCP_E_ARG;
    r = hdr_read(page0 + NCP_DEV_HDR_OFF, NCP_DEV_MAGIC, &v);
    if (r != NCP_OK)
        return r;
    if (v.nonce == 0 || (nonce != 0 && v.nonce != nonce))
        return NCP_E_NONCE;
    if (v.head >= NCP_D2H_RING_SIZE || v.tail >= NCP_H2D_RING_SIZE)
        return NCP_E_CORRUPT;
    return NCP_OK;
}

int ncp_host_write_ok(const uint8_t *page0, uint32_t nonce, uint32_t *heartbeat)
{
    const uint8_t *h;

    if (!page0 || nonce == 0)
        return NCP_E_ARG;
    h = page0 + NCP_DEV_HDR_OFF;
    if (heartbeat)
        *heartbeat = rd32(h + NCP_HDR_HEARTBEAT);
    if (rd32(h + NCP_HDR_MAGIC) != NCP_DEV_MAGIC)
        return NCP_E_MAGIC;
    if (rd16(h + NCP_HDR_VERSION) != NCP_PROTO_VERSION ||
        rd16(h + NCP_HDR_PAGES) != NCP_MAILBOX_PAGES)
        return NCP_E_VERSION;
    if (rd32(h + NCP_HDR_NONCE) != nonce)
        return NCP_E_NONCE;
    return NCP_OK;
}

/* Ring geometry by role. */
static uint8_t *tx_ring(const ncp_session *s)
{
    return s->mb + (s->role == NCP_ROLE_DEVICE ? NCP_D2H_RING_OFF : NCP_H2D_RING_OFF);
}

static uint32_t tx_size(const ncp_session *s)
{
    return s->role == NCP_ROLE_DEVICE ? NCP_D2H_RING_SIZE : NCP_H2D_RING_SIZE;
}

static const uint8_t *rx_ring(const ncp_session *s)
{
    return s->mb + (s->role == NCP_ROLE_DEVICE ? NCP_H2D_RING_OFF : NCP_D2H_RING_OFF);
}

static uint32_t rx_size(const ncp_session *s)
{
    return s->role == NCP_ROLE_DEVICE ? NCP_H2D_RING_SIZE : NCP_D2H_RING_SIZE;
}

/* A validated peer header moved: check it is consistent with our view.
 * The peer tail may only advance towards our head; the peer head may only
 * advance away from our tail. */
static int peer_moves_ok(const ncp_session *s, uint32_t head, uint32_t tail)
{
    uint32_t ts = tx_size(s), rs = rx_size(s);

    if (head >= rs || tail >= ts)
        return 0;
    if (ncp_ring_used(tail, s->peer_tail, ts) > ncp_ring_used(s->tx_head, s->peer_tail, ts))
        return 0;
    if (ncp_ring_used(head, s->rx_tail, rs) < ncp_ring_used(s->peer_head, s->rx_tail, rs))
        return 0;
    return 1;
}

/* A CRC-valid header whose heartbeat is behind the last one accepted is an
 * older copy of the peer header (a stale read), never a new state: the
 * owner increments the heartbeat on every commit. */
static int heartbeat_behind(uint32_t hb, uint32_t last)
{
    return ((hb - last) & 0x80000000u) != 0;
}

/* Host role: ncp_session.retired[] is a device-only list, so the host keeps
 * the device epoch it saw at attach in retired[0] (no layout change). */
#define HOST_ATTACH_DEV_EPOCH(s) ((s)->retired[0])

static void reset_stream(ncp_session *s)
{
    s->tx_seq = 1;
    s->rx_seq = 1;
    s->peer_version = 0;
    s->peer_caps = 0;
    s->seed = ncp_frame_seed(s->nonce, s->epoch);
    s->rx_torn = 0;
    s->torn_tail = 0;
    s->torn_count = 0;
    s->state &= ~(ST_HELLO_TX | ST_HELLO_RX | ST_TORN_POLL);
}

/* ---- Device role --------------------------------------------------------- */

static int epoch_retired(const ncp_session *s, uint32_t epoch)
{
    uint32_t i;

    for (i = 0; i < NCP_RETIRED_EPOCHS; i++)
        if (s->retired[i] == epoch)
            return 1;
    return 0;
}

int ncp_dev_init(ncp_session *s, uint8_t *mb, uint32_t nonce, uint32_t caps)
{
    uint8_t h[NCP_HDR_SIZE];

    if (!s || !mb || nonce == 0 || caps > 0xFFFFu)
        return NCP_E_ARG;
    memset(s, 0, sizeof *s);
    s->mb = mb;
    s->role = NCP_ROLE_DEVICE;
    s->nonce = nonce;
    s->caps = caps;
    s->state = ST_INIT;
    reset_stream(s);

    /* Clear the magic first, then the rest of page 0; publish the magic last. */
    wr32(mb + NCP_HDR_MAGIC, 0);
    memset(mb + 4, 0, NCP_DEV_AREA_SIZE - 4);
    hdr_build(s, h);
    memcpy(mb + 4, h + 4, NCP_HDR_SIZE - 4);
    memcpy(mb, h, 4);
    return NCP_OK;
}

int ncp_dev_poll(ncp_session *s)
{
    hdr_view v;
    int r;

    if (!s || !(s->state & ST_INIT) || s->role != NCP_ROLE_DEVICE)
        return NCP_E_ARG;
    s->state &= ~ST_TORN_POLL;
    r = hdr_read(s->mb + NCP_HOST_HDR_OFF, NCP_HOST_MAGIC, &v);
    if (r == NCP_E_TORN)
        return (s->state & ST_ATTACHED) ? NCP_E_TORN : NCP_E_DETACHED;
    if (r != NCP_OK || v.nonce != s->nonce) {
        s->state &= ~ST_ATTACHED;
        return NCP_E_DETACHED;
    }
    if (v.head >= NCP_H2D_RING_SIZE || v.tail >= NCP_D2H_RING_SIZE || v.epoch == 0)
        return NCP_E_CORRUPT;
    if (epoch_retired(s, v.epoch))
        return NCP_E_DETACHED;         /* a replaced host wrote once more: ignore it */
    if (v.epoch == s->epoch && heartbeat_behind(v.heartbeat, s->peer_heartbeat))
        /* An older copy of the header we hold: keep the previous view. */
        return (s->state & ST_ATTACHED) ? NCP_E_TORN : NCP_E_DETACHED;

    if (!(s->state & ST_ATTACHED) && v.epoch == s->epoch) {
        /* The host we already hold is back after a spell in which its header
         * did not read as this session (magic 0, another nonce, ...). Resume
         * the session exactly as it was: nothing was sent or consumed while
         * detached. Re-adopting it would retire our own live epoch and
         * restart the sequence numbers under the same seed, the one way a
         * stale frame of this session could pass the exact-seq rule. */
        if (!peer_moves_ok(s, v.head, v.tail))
            return NCP_E_CORRUPT;
        s->peer_head = v.head;
        s->peer_tail = v.tail;
        s->peer_heartbeat = v.heartbeat;
        s->state |= ST_ATTACHED;
        return NCP_OK;
    }
    if (!(s->state & ST_ATTACHED) || v.epoch != s->epoch) {
        /* New host session: adopt its view of both rings. Anything we had
         * queued for an earlier host is dropped, and that host's epoch is
         * never adopted again. */
        if (s->epoch != 0) {               /* never v.epoch: see the resume case above */
            s->retired[s->retired_next] = s->epoch;
            if (++s->retired_next >= NCP_RETIRED_EPOCHS)
                s->retired_next = 0;
        }
        s->epoch = v.epoch;
        s->rx_tail = v.head;
        s->peer_head = v.head;
        s->tx_head = v.tail;
        s->peer_tail = v.tail;
        s->peer_heartbeat = v.heartbeat;
        reset_stream(s);
        s->state |= ST_ATTACHED;
        return NCP_NEW_PEER;
    }
    if (!peer_moves_ok(s, v.head, v.tail))
        return NCP_E_CORRUPT;
    s->peer_head = v.head;
    s->peer_tail = v.tail;
    s->peer_heartbeat = v.heartbeat;
    return NCP_OK;
}

void ncp_dev_teardown(ncp_session *s)
{
    if (!s || !s->mb || s->role != NCP_ROLE_DEVICE)
        return;
    /* Instance-scoped: a late teardown from an earlier app instance must not
     * clear a session a later instance started in the same block. */
    if (s->nonce != 0 && rd32(s->mb + NCP_DEV_HDR_OFF + NCP_HDR_NONCE) == s->nonce) {
        wr32(s->mb + NCP_HDR_MAGIC, 0);    /* magic first */
        memset(s->mb + 4, 0, NCP_DEV_AREA_SIZE - 4);
    }
    s->state = 0;
}

/* ---- Host role ----------------------------------------------------------- */

int ncp_host_attach(ncp_session *s, uint8_t *mb, uint32_t nonce,
                    uint32_t epoch, uint32_t caps)
{
    hdr_view v;
    int r;

    if (!s || !mb || nonce == 0 || epoch == 0 || caps > 0xFFFFu)
        return NCP_E_ARG;
    r = hdr_read(mb + NCP_DEV_HDR_OFF, NCP_DEV_MAGIC, &v);
    if (r != NCP_OK)
        return r;
    if (v.nonce != nonce)
        return NCP_E_NONCE;
    if (v.head >= NCP_D2H_RING_SIZE || v.tail >= NCP_H2D_RING_SIZE)
        return NCP_E_CORRUPT;
    if (v.epoch == epoch)
        return NCP_E_ARG;

    memset(s, 0, sizeof *s);
    s->mb = mb;
    s->role = NCP_ROLE_HOST;
    s->nonce = nonce;
    s->epoch = epoch;
    s->caps = caps;
    s->state = ST_INIT;
    s->tx_head = v.tail;               /* H2D ring starts empty at the device's tail */
    s->peer_tail = v.tail;
    s->rx_tail = v.head;               /* skip anything already in the D2H ring */
    s->peer_head = v.head;
    s->peer_heartbeat = v.heartbeat;
    HOST_ATTACH_DEV_EPOCH(s) = v.epoch;
    reset_stream(s);

    memset(mb + NCP_HOST_AREA_OFF, 0, NCP_HOST_AREA_SIZE);
    return ncp_commit(s);
}

int ncp_host_poll(ncp_session *s)
{
    hdr_view v;
    int r;

    if (!s || !(s->state & ST_INIT) || s->role != NCP_ROLE_HOST)
        return NCP_E_ARG;
    s->state &= ~ST_TORN_POLL;
    r = hdr_read(s->mb + NCP_DEV_HDR_OFF, NCP_DEV_MAGIC, &v);
    if (r != NCP_OK)
        return r;
    if (v.nonce != s->nonce)
        return NCP_E_NONCE;
    if (v.head >= NCP_D2H_RING_SIZE || v.tail >= NCP_H2D_RING_SIZE)
        return NCP_E_CORRUPT;
    if (s->state & ST_REPLACED)
        return NCP_E_DETACHED;         /* final: never back to PENDING */
    if (v.epoch != s->epoch) {
        if (s->state & ST_ATTACHED) {
            /* The device adopted another host's epoch. That is final: this
             * epoch is retired on the device and will never be acked again. */
            s->state &= ~ST_ATTACHED;
            s->state |= ST_REPLACED;
            return NCP_E_DETACHED;
        }
        if (v.epoch != HOST_ATTACH_DEV_EPOCH(s)) {
            /* Not acknowledged yet, and the device has adopted an epoch
             * that is neither ours nor the one it held when we attached:
             * another host attached after us and won. Stop, as replaced. */
            s->state |= ST_REPLACED;
            return NCP_E_DETACHED;
        }
        return NCP_E_PENDING;
    }
    if (heartbeat_behind(v.heartbeat, s->peer_heartbeat))
        return NCP_E_TORN;             /* older copy of the device header */
    if (!(s->state & ST_ATTACHED)) {
        /* First acknowledgement. The device rebased its H2D tail on our
         * head, and we send nothing before this point, so they must match. */
        if (v.tail != s->tx_head)
            return NCP_E_CORRUPT;
        s->peer_head = v.head;
        s->peer_tail = v.tail;
        s->peer_heartbeat = v.heartbeat;
        s->state |= ST_ATTACHED;
        return NCP_NEW_PEER;
    }
    if (!peer_moves_ok(s, v.head, v.tail))
        return NCP_E_CORRUPT;
    s->peer_head = v.head;
    s->peer_tail = v.tail;
    s->peer_heartbeat = v.heartbeat;
    return NCP_OK;
}

/* ---- Both roles ---------------------------------------------------------- */

static int not_attached(const ncp_session *s)
{
    if (s->role == NCP_ROLE_HOST && !(s->state & ST_REPLACED))
        return NCP_E_PENDING;
    return NCP_E_DETACHED;
}

int ncp_send(ncp_session *s, ncp_frame *f)
{
    uint8_t h[NCP_FRAME_HDR_SIZE];
    ncp_frame out;
    uint32_t size, need;
    int r;

    if (!s || !f || !(s->state & ST_INIT))
        return NCP_E_ARG;
    if (!(s->state & ST_ATTACHED))
        return not_attached(s);
    out = *f;
    if (out.type == NCP_T_HELLO)
        out.arg = ((uint32_t)NCP_PROTO_VERSION << 16) | s->caps;
    r = ncp_frame_check_dir(out.type, out.flags, s->role);
    if (r != NCP_OK)
        return r;
    r = frame_valid(&out);
    if (r != NCP_OK)
        return r;
    if (out.type != NCP_T_HELLO && !(s->state & ST_HELLO_TX))
        return NCP_E_PROTO;
    if (s->role == NCP_ROLE_HOST &&
        ((out.type == NCP_T_DEBUG_INJECT && !(s->peer_caps & NCP_CAP_DEBUG_INJECT)) ||
         (out.type == NCP_T_DEBUG_SCREENSHOT && !(s->peer_caps & NCP_CAP_DEBUG_SCREENSHOT))))
        return NCP_E_UNSUPPORTED;

    size = tx_size(s);
    need = NCP_FRAME_HDR_SIZE + (uint32_t)out.len;
    if (need > ncp_ring_free(s->tx_head, s->peer_tail, size))
        return NCP_E_FULL;

    out.seq = s->tx_seq;
    frame_hdr(h, &out, s->seed);
    ring_put(tx_ring(s), size, s->tx_head, h, NCP_FRAME_HDR_SIZE);
    ring_put(tx_ring(s), size, ring_adv(s->tx_head, NCP_FRAME_HDR_SIZE, size),
             out.payload, out.len);
    s->tx_head = ring_adv(s->tx_head, need, size);
    s->tx_seq++;
    if (out.type == NCP_T_HELLO)
        s->state |= ST_HELLO_TX;
    f->seq = out.seq;
    f->arg = out.arg;
    return NCP_OK;
}

static int torn(ncp_session *s)
{
    if (s->state & ST_TORN_POLL)
        return NCP_E_TORN;             /* already counted since the last poll */
    s->state |= ST_TORN_POLL;
    s->rx_torn++;
    if (s->torn_count && s->torn_tail == s->rx_tail) {
        s->torn_count++;
    } else {
        s->torn_tail = s->rx_tail;
        s->torn_count = 1;
    }
    return s->torn_count > NCP_TORN_RETRIES ? NCP_E_CORRUPT : NCP_E_TORN;
}

int ncp_recv(ncp_session *s, uint8_t *buf, size_t cap, ncp_frame *f)
{
    const uint8_t *ring;
    uint32_t size;

    if (!s || !buf || !f || cap < NCP_FRAME_MAX || !(s->state & ST_INIT))
        return NCP_E_ARG;
    if (!(s->state & ST_ATTACHED))
        return not_attached(s);
    ring = rx_ring(s);
    size = rx_size(s);

    {
        uint32_t used = ncp_ring_used(s->peer_head, s->rx_tail, size);
        uint32_t len, expected, peer;
        int r, d;

        if (used == 0)
            return NCP_E_EMPTY;
        if (used < NCP_FRAME_HDR_SIZE)
            return torn(s);
        ring_get(ring, size, s->rx_tail, buf, NCP_FRAME_HDR_SIZE);
        len = rd16(buf + NCP_FRAME_LEN);
        if (len > NCP_MAX_PAYLOAD || NCP_FRAME_HDR_SIZE + len > used)
            return torn(s);
        ring_get(ring, size, ring_adv(s->rx_tail, NCP_FRAME_HDR_SIZE, size),
                 buf + NCP_FRAME_HDR_SIZE, len);
        r = ncp_frame_decode(buf, NCP_FRAME_HDR_SIZE + len, f, s->seed);
        if (r == NCP_E_TORN || r == NCP_E_TOO_BIG || r == NCP_E_ARG)
            return torn(s);            /* incomplete, or from another session */

        /* The rings deliver every frame exactly once and in order, so the
         * frame at our tail must carry exactly the next sequence number. A
         * valid frame with any other number is a stale lap read under a new
         * header (or a broken writer): leave it, as for a torn read. */
        expected = s->rx_seq;
        if (ncp_seq_check(&expected, f->seq, NULL) != NCP_SEQ_OK)
            return torn(s);

        /* Checksum and sequence are right: consume it whatever it contains. */
        s->torn_count = 0;
        s->rx_seq = expected;
        s->rx_tail = ring_adv(s->rx_tail, NCP_FRAME_HDR_SIZE + len, size);
        if (r < 0)
            return r;                  /* NCP_E_TYPE, NCP_E_FLAGS, NCP_E_UTF8 */
        peer = s->role == NCP_ROLE_DEVICE ? NCP_ROLE_HOST : NCP_ROLE_DEVICE;
        d = ncp_frame_check_dir(f->type, f->flags, peer);
        if (d != NCP_OK)
            return d;
        if (f->type == NCP_T_HELLO) {
            s->peer_version = f->arg >> 16;
            s->peer_caps = f->arg & 0xFFFFu;
            if (s->peer_version != NCP_PROTO_VERSION)
                return NCP_E_VERSION;
            s->state |= ST_HELLO_RX;
        } else if (!(s->state & ST_HELLO_RX)) {
            return NCP_E_PROTO;
        }
        if (s->role == NCP_ROLE_DEVICE &&
            ((f->type == NCP_T_DEBUG_INJECT && !(s->caps & NCP_CAP_DEBUG_INJECT)) ||
             (f->type == NCP_T_DEBUG_SCREENSHOT && !(s->caps & NCP_CAP_DEBUG_SCREENSHOT))))
            return NCP_E_UNSUPPORTED;
        return NCP_OK;
    }
}

int ncp_commit(ncp_session *s)
{
    uint8_t h[NCP_HDR_SIZE];

    if (!s || !(s->state & ST_INIT))
        return NCP_E_ARG;
    s->heartbeat++;
    hdr_build(s, h);
    memcpy(s->mb + (s->role == NCP_ROLE_DEVICE ? NCP_DEV_HDR_OFF : NCP_HOST_HDR_OFF),
           h, sizeof h);
    return NCP_OK;
}

size_t ncp_session_size(void)
{
    return sizeof(ncp_session);
}

size_t ncp_info_size(void)
{
    return sizeof(ncp_info);
}

size_t ncp_frame_size(void)
{
    return sizeof(ncp_frame);
}

void ncp_session_info(const ncp_session *s, ncp_info *out)
{
    if (!out)
        return;
    memset(out, 0, sizeof *out);
    if (!s || !(s->state & ST_INIT))
        return;
    out->role = s->role;
    out->attached = (s->state & ST_ATTACHED) ? 1u : 0u;
    out->nonce = s->nonce;
    out->epoch = s->epoch;
    out->heartbeat = s->heartbeat;
    out->peer_heartbeat = s->peer_heartbeat;
    out->peer_version = s->peer_version;
    out->peer_caps = s->peer_caps;
    out->tx_free = ncp_ring_free(s->tx_head, s->peer_tail, tx_size(s));
    out->rx_used = ncp_ring_used(s->peer_head, s->rx_tail, rx_size(s));
    out->tx_seq = s->tx_seq;
    out->rx_seq = s->rx_seq;
    out->rx_torn = s->rx_torn;
    out->hello_rx = (s->state & ST_HELLO_RX) ? 1u : 0u;
}
