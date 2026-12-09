/*
 * ncproto.h - NanoClaude protocol core (pure C99, no I/O, no allocation).
 *
 * The normative description of everything in this file is docs/protocol.md.
 * Every NCP_* numeric constant below appears in that document's constants
 * table, and lib/ncproto/tests/check_doc.py fails the build if they differ.
 *
 * The library works on caller-provided memory only:
 *   - a mailbox image of NCP_MAILBOX_SIZE bytes (on the device: the live
 *     mailbox in the app heap; on the host: a local image whose page 0 is a
 *     fresh read of the device and whose pages 1..7 are the host's shadow);
 *   - an ncp_session the caller allocates (stack, static or heap).
 *
 * It has no globals and uses nothing from libc beyond <stdint.h>, <stddef.h>,
 * <stdbool.h> and <string.h> (memcpy, memset, memcmp).
 *
 * Ownership: device-role calls write only page 0 of the mailbox; host-role
 * calls write only pages 1..7. Neither ever writes the other side's pages.
 */
#ifndef NCPROTO_H
#define NCPROTO_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ---- Version and mailbox geometry -------------------------------------- */

#define NCP_PROTO_VERSION      1

#define NCP_PAGE_SIZE          512
#define NCP_MAILBOX_PAGES      8
#define NCP_MAILBOX_SIZE       4096
#define NCP_MAILBOX_ALIGN      512

#define NCP_DEV_MAGIC          0x424D434Eu   /* bytes "NCMB" */
#define NCP_HOST_MAGIC         0x5348434Eu   /* bytes "NCHS" */

/* Device area = page 0. Host area = pages 1..7. */
#define NCP_DEV_AREA_OFF       0
#define NCP_DEV_AREA_SIZE      512
#define NCP_HOST_AREA_OFF      512
#define NCP_HOST_AREA_SIZE     3584

/* Both side headers are NCP_HDR_SIZE bytes with the same field layout. */
#define NCP_HDR_SIZE           64
#define NCP_DEV_HDR_OFF        0      /* start of page 0 */
#define NCP_D2H_RING_OFF       64
#define NCP_D2H_RING_SIZE      448
#define NCP_H2D_RING_OFF       512
#define NCP_H2D_RING_SIZE      3520
#define NCP_HOST_HDR_OFF       4032   /* last 64 bytes of page 7 */

/* Header field offsets, relative to the start of either header. */
#define NCP_HDR_MAGIC          0      /* u32 */
#define NCP_HDR_VERSION        4      /* u16 */
#define NCP_HDR_PAGES          6      /* u16 */
#define NCP_HDR_NONCE          8      /* u32 */
#define NCP_HDR_HEARTBEAT      12     /* u32 */
#define NCP_HDR_HEAD           16     /* u32: producer offset of the ring this side writes */
#define NCP_HDR_TAIL           20     /* u32: consumer offset of the ring this side reads */
#define NCP_HDR_EPOCH          24     /* u32: host epoch (host) / acknowledged epoch (device) */
#define NCP_HDR_RESERVED       28     /* 32 bytes, zero */
#define NCP_HDR_CRC            60     /* u32: CRC-32 of bytes 0..59 */

/* ---- Frames -------------------------------------------------------------- */

#define NCP_FRAME_HDR_SIZE     20
#define NCP_FRAME_TYPE         0      /* u8  */
#define NCP_FRAME_FLAGS        1      /* u8  */
#define NCP_FRAME_LEN          2      /* u16: payload length */
#define NCP_FRAME_SEQ          4      /* u32 */
#define NCP_FRAME_REF          8      /* u32 */
#define NCP_FRAME_ARG          12     /* u32 */
#define NCP_FRAME_CRC          16     /* u32: CRC-32 of header bytes 0..15 then payload */
#define NCP_MAX_PAYLOAD        256
#define NCP_FRAME_MAX          276    /* NCP_FRAME_HDR_SIZE + NCP_MAX_PAYLOAD */

/* Frame types. */
#define NCP_T_HELLO            0x01   /* both */
#define NCP_T_PROMPT           0x02   /* device -> host */
#define NCP_T_TEXT_DELTA       0x03   /* host -> device */
#define NCP_T_END              0x04   /* host -> device */
#define NCP_T_ERROR            0x05   /* both */
#define NCP_T_CANCEL           0x06   /* device -> host */
#define NCP_T_PING             0x07   /* both */
#define NCP_T_DEBUG_INJECT     0x08   /* host -> device */
#define NCP_T_DEBUG_SCREENSHOT 0x09   /* host -> device request; device -> host reply */

/* Frame flags. */
#define NCP_F_MORE             0x01   /* payload continues in the next frame (PROMPT, DEBUG_INJECT) */
#define NCP_F_REPLY            0x02   /* answer to a request (PING, DEBUG_SCREENSHOT) */

/* Capabilities, advertised in HELLO arg bits 0..15. */
#define NCP_CAP_DEBUG_INJECT     0x0001
#define NCP_CAP_DEBUG_SCREENSHOT 0x0002

/* DEBUG_INJECT arg bits. */
#define NCP_INJECT_SEND        0x0001

/* END status (END arg). */
#define NCP_END_OK             0
#define NCP_END_CANCELLED      1
#define NCP_END_ERROR          2
#define NCP_END_TRUNCATED      3
#define NCP_END_REJECTED       4

/* ERROR codes (ERROR arg). */
#define NCP_ERR_PROTOCOL       1
#define NCP_ERR_VERSION        2
#define NCP_ERR_UNSUPPORTED    3
#define NCP_ERR_BACKEND        4
#define NCP_ERR_BUSY           5
#define NCP_ERR_TOO_LONG       6
#define NCP_ERR_INTERNAL       7

/* Session roles. */
#define NCP_ROLE_DEVICE        1
#define NCP_ROLE_HOST          2

/* Sequence check results. */
#define NCP_SEQ_OK             0
#define NCP_SEQ_DUP            1
#define NCP_SEQ_GAP            2

/* Timing and limits (milliseconds / bytes / counts). The library has no
 * clock: callers enforce the times. See docs/protocol.md section 15. */
#define NCP_DEV_COMMIT_MS      50     /* device commits every UI frame, and at least this often */
#define NCP_WRITE_LIVE_MS      200    /* host writes only if it saw the device heartbeat move this recently */
#define NCP_HOST_COMMIT_MS     1000
#define NCP_ATTACH_TIMEOUT_MS  2000   /* host gives up on an unacknowledged epoch */
#define NCP_PEER_TIMEOUT_MS    5000   /* user-interface "peer offline" only, never a write window */
#define NCP_PING_INTERVAL_MS   10000
#define NCP_TORN_RETRIES       32     /* polls a frame may stay invalid before NCP_E_CORRUPT */
#define NCP_TORN_MIN_MS        500    /* host: ...and also this long, timed by the caller */
#define NCP_RETIRED_EPOCHS     4      /* abandoned host epochs the device refuses to re-adopt */
#define NCP_PROMPT_MAX         4096

/* ---- Return codes -------------------------------------------------------- */

#define NCP_OK                 0
#define NCP_NEW_PEER           1      /* poll: a new session with the peer started */
#define NCP_E_ARG              (-1)
#define NCP_E_MAGIC            (-2)   /* device magic missing or cleared: session over */
#define NCP_E_VERSION          (-3)
#define NCP_E_NONCE            (-4)   /* device nonce changed: session over */
#define NCP_E_TORN             (-5)   /* checksum or sequence mismatch: retry on the next poll */
#define NCP_E_FULL             (-6)   /* ring has no room: nothing written, retry later */
#define NCP_E_EMPTY            (-7)
#define NCP_E_TOO_BIG          (-8)
#define NCP_E_TYPE             (-9)
#define NCP_E_FLAGS            (-10)
#define NCP_E_UTF8             (-11)
#define NCP_E_CORRUPT          (-12)  /* validated state is impossible: session broken */
#define NCP_E_DETACHED         (-13)
#define NCP_E_PENDING          (-14)  /* host: device has not acknowledged the epoch yet */
#define NCP_E_DIR              (-15)  /* frame type not allowed in this direction */
#define NCP_E_UNSUPPORTED      (-16)  /* capability not advertised */
#define NCP_E_PROTO            (-17)  /* frame before HELLO */

/* ---- Types --------------------------------------------------------------- */

typedef struct ncp_frame {
    uint8_t        type;
    uint8_t        flags;
    uint16_t       len;      /* payload length, 0..NCP_MAX_PAYLOAD */
    uint32_t       seq;      /* assigned by ncp_send */
    uint32_t       ref;
    uint32_t       arg;
    const uint8_t *payload;  /* may be NULL when len == 0 */
} ncp_frame;

/* Session state. Allocate it yourself; treat the fields as private and use
 * ncp_session_info() to read them. */
typedef struct ncp_session {
    uint8_t  *mb;
    uint32_t  role;
    uint32_t  state;          /* NCP_ST_* bits (internal) */
    uint32_t  nonce;
    uint32_t  epoch;
    uint32_t  caps;
    uint32_t  heartbeat;
    uint32_t  tx_head;        /* own producer offset (published on commit) */
    uint32_t  rx_tail;        /* own consumer offset (published on commit) */
    uint32_t  peer_head;      /* peer producer offset, last validated */
    uint32_t  peer_tail;      /* peer consumer offset of our tx ring, last validated */
    uint32_t  peer_heartbeat;
    uint32_t  peer_version;
    uint32_t  peer_caps;
    uint32_t  tx_seq;         /* seq of the next frame sent */
    uint32_t  rx_seq;         /* seq expected next */
    uint32_t  seed;           /* frame CRC seed: ncp_frame_seed(nonce, epoch) */
    uint32_t  rx_torn;        /* polls on which the next frame did not validate */
    uint32_t  torn_tail;
    uint32_t  torn_count;
    uint32_t  retired[NCP_RETIRED_EPOCHS];  /* device: abandoned host epochs */
    uint32_t  retired_next;
} ncp_session;

/* Snapshot of a session, stable for bindings: 14 x uint32_t. */
typedef struct ncp_info {
    uint32_t role;
    uint32_t attached;        /* device: valid host seen; host: epoch acknowledged */
    uint32_t nonce;
    uint32_t epoch;
    uint32_t heartbeat;
    uint32_t peer_heartbeat;
    uint32_t peer_version;    /* 0 until a HELLO arrives */
    uint32_t peer_caps;
    uint32_t tx_free;         /* bytes free in the outbound ring */
    uint32_t rx_used;         /* bytes waiting in the inbound ring */
    uint32_t tx_seq;
    uint32_t rx_seq;
    uint32_t rx_torn;         /* polls on which the next frame did not validate */
    uint32_t hello_rx;        /* 1 once a valid HELLO arrived */
} ncp_info;

/* ---- Utilities ----------------------------------------------------------- */

/* CRC-32 (IEEE 802.3, reflected, as zlib). Chain with crc = previous result;
 * start with 0. */
uint32_t ncp_crc32(uint32_t crc, const uint8_t *data, size_t len);

/* Strict UTF-8: no overlongs, no surrogates, max U+10FFFF, no NUL byte. */
bool     ncp_utf8_valid(const uint8_t *s, size_t len);

/* Largest prefix length <= max that does not split a UTF-8 sequence. */
size_t   ncp_utf8_cut(const uint8_t *s, size_t len, size_t max);

/* Classify seq against *expected. OK and GAP advance *expected to seq + 1;
 * DUP leaves it. *gap (optional) receives the number of skipped frames.
 * ncp_recv delivers only NCP_SEQ_OK frames; GAP or DUP at the read position
 * is treated as a torn read (docs/protocol.md section 10). */
int      ncp_seq_check(uint32_t *expected, uint32_t seq, uint32_t *gap);

/* Ring arithmetic for offsets in [0, size). One byte is always left free. */
uint32_t ncp_ring_used(uint32_t head, uint32_t tail, uint32_t size);
uint32_t ncp_ring_free(uint32_t head, uint32_t tail, uint32_t size);

/* Is (type, flags) legal from a sender of this role? Returns NCP_OK,
 * NCP_E_TYPE, NCP_E_DIR or NCP_E_FLAGS. */
int      ncp_frame_check_dir(uint8_t type, uint8_t flags, uint32_t sender_role);

/* Frame CRC seed that binds frames to one session: the CRC-32 of the 8
 * bytes le32(nonce) || le32(epoch). A frame's CRC is then the CRC-32 of
 * those 8 bytes followed by header bytes 0..15 and the payload. */
uint32_t ncp_frame_seed(uint32_t nonce, uint32_t epoch);

/* Encode f (including f->seq) into out with the given seed (0 = unbound).
 * Returns bytes written or NCP_E_*. */
int      ncp_frame_encode(uint8_t *out, size_t cap, const ncp_frame *f, uint32_t seed);

/* Decode one frame from in, checking its CRC against seed. Returns bytes
 * consumed or NCP_E_*. f->payload points into in. NCP_E_TORN: truncated or
 * checksum mismatch (including a frame from another session). */
int      ncp_frame_decode(const uint8_t *in, size_t avail, ncp_frame *f, uint32_t seed);

/* Validate a device header (page 0). nonce 0 accepts any nonce. */
int      ncp_mailbox_check(const uint8_t *page0, uint32_t nonce);

/* Write guard, part 1: NCP_OK when a page 0 read shows the device magic,
 * this protocol version and this nonce (all constant for a session, so no
 * checksum is needed); NCP_E_MAGIC, NCP_E_VERSION or NCP_E_NONCE otherwise.
 * *heartbeat (optional) receives the heartbeat field as read, valid or not.
 * Part 2 is the caller's, since the library has no clock: time each page 0
 * read (issue and completion) on a clock that counts through system sleep;
 * a heartbeat change between two consecutive reads counts only if the later
 * read completed within NCP_WRITE_LIVE_MS of the earlier read's issue, and
 * is dated at that issue time; write only while the last counted change is
 * at most NCP_WRITE_LIVE_MS old, checked right before each sector write
 * (docs/protocol.md section 9.2). The Python binding's HostWriter does both. */
int      ncp_host_write_ok(const uint8_t *page0, uint32_t nonce, uint32_t *heartbeat);

/* ---- Session: device role ------------------------------------------------ */

/* Initialise page 0 of mb (NCP_MAILBOX_SIZE bytes, NCP_MAILBOX_ALIGN-aligned)
 * and publish it (magic written last). nonce must be non-zero. caps is the
 * device capability set (NCP_CAP_*). Never touches pages 1..7. */
int      ncp_dev_init(ncp_session *s, uint8_t *mb, uint32_t nonce, uint32_t caps);

/* Read and validate the host header. NCP_NEW_PEER: a new host epoch was
 * adopted (send HELLO). NCP_OK: the held session continues, including when
 * the epoch it holds comes back after NCP_E_DETACHED (resumed unchanged: no
 * rebase, no sequence restart, the epoch is not retired). NCP_E_DETACHED: no
 * valid host for this nonce, or the header carries an epoch this device
 * already abandoned (state unchanged). NCP_E_TORN: header did not validate;
 * state unchanged, also for an older copy of the held host header
 * (heartbeat behind). NCP_E_CORRUPT: impossible indices, or epoch 0. */
int      ncp_dev_poll(ncp_session *s);

/* If page 0 still carries this session's nonce: clear the magic, then zero
 * page 0. Otherwise (a later instance re-initialised the block) touch
 * nothing. Idempotent. The block itself is never freed (section 2). */
void     ncp_dev_teardown(ncp_session *s);

/* ---- Session: host role -------------------------------------------------- */

/* mb is the host image: page 0 must hold a fresh read of the device page.
 * Validates it against nonce, zeroes the host area of the image, and writes
 * a host header for the new epoch (non-zero, different from the device's
 * current acknowledged epoch). The caller then writes the host area. */
int      ncp_host_attach(ncp_session *s, uint8_t *mb, uint32_t nonce,
                         uint32_t epoch, uint32_t caps);

/* Call after copying a fresh device read into page 0 of the image. Returns
 * NCP_OK or NCP_NEW_PEER (first acknowledgement), NCP_E_PENDING (keep
 * committing, no frames yet; give up after NCP_ATTACH_TIMEOUT_MS),
 * NCP_E_TORN (do not write this cycle; also for an older copy of the device
 * header, recognised by its heartbeat), or a fatal NCP_E_MAGIC /
 * NCP_E_NONCE / NCP_E_VERSION / NCP_E_DETACHED / NCP_E_CORRUPT (stop
 * writing). NCP_E_DETACHED is final: later polls never return NCP_OK,
 * NCP_NEW_PEER or NCP_E_PENDING again (NCP_E_DETACHED, or a fatal code
 * checked earlier such as NCP_E_MAGIC), and recv and send return
 * NCP_E_DETACHED. A host that is not acknowledged yet also gets
 * NCP_E_DETACHED when the device adopts an epoch that is neither its own nor
 * the one the device held at attach (another host won). NCP_E_DETACHED
 * means another host owns the mailbox: do not attach to it again. Every write is still subject to the write
 * guard (section 9.2). */
int      ncp_host_poll(ncp_session *s);

/* ---- Session: both roles ------------------------------------------------- */

/* Append a frame to the outbound ring (not visible until ncp_commit).
 * Sets f->seq. NCP_E_FULL leaves everything unchanged. */
int      ncp_send(ncp_session *s, ncp_frame *f);

/* Take the next frame from the inbound ring into buf (cap >= NCP_FRAME_MAX).
 * NCP_OK: frame delivered. NCP_E_EMPTY: nothing new.
 * NCP_E_TORN: frame not valid yet (checksum, session or sequence number),
 * not consumed; retry next poll. NCP_E_CORRUPT: still not valid after
 * NCP_TORN_RETRIES polls (the host also waits NCP_TORN_MIN_MS, section 8).
 * NCP_E_TYPE / NCP_E_DIR / NCP_E_FLAGS / NCP_E_UTF8 / NCP_E_PROTO /
 * NCP_E_UNSUPPORTED / NCP_E_VERSION: frame consumed and rejected; f holds
 * its header; answer with ERROR. */
int      ncp_recv(ncp_session *s, uint8_t *buf, size_t cap, ncp_frame *f);

/* Publish own header: head, tail, epoch, heartbeat + 1, checksum last. */
int      ncp_commit(ncp_session *s);

size_t   ncp_session_size(void);
size_t   ncp_info_size(void);
size_t   ncp_frame_size(void);
void     ncp_session_info(const ncp_session *s, ncp_info *out);

#ifdef __cplusplus
}
#endif

#endif /* NCPROTO_H */
