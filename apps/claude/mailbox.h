/*
 * mailbox.h - the device side of the NanoClaude USB mailbox (issue #7).
 *
 * All of the transport logic lives in mailbox.c: finding or allocating the
 * mailbox block, the nonce, publication, the protocol cycle through
 * lib/ncproto, the exchange and debug-frame handling, status, re-publication
 * and teardown. It makes no hb_* call. Everything that touches the device
 * comes in through nc_mb_env as function pointers, so the same file builds
 * for the iPod (transport_usb.c fills the env with hb_* glue) and for the
 * host unit test (apps/claude/tests/test_mailbox.c fills it with a fake RAM,
 * a fake trace ring and a fake clock, under ASan and UBSan).
 *
 * Memory rules (docs/protocol.md sections 2 and 9.1, docs/link.md):
 *   - The block comes from env.alloc (hb_os_alloc on the device), never from
 *     HB_APP_AUX_BLOCK, and is never freed while the iPod stays booted.
 *   - A block from an earlier launch is reused only when the newest "NCMB"
 *     entry in the current boot's trace ring names it, and its page 0 is
 *     either still that entry's session or all zero (torn down). Otherwise a
 *     new block is allocated and the old one is leaked.
 *   - Device code writes only page 0 of its own mailbox, and nothing else
 *     outside the app's static data. Pages 1 to 7 are the host's.
 *   - Every device address is turned into a pointer through env.map, which
 *     refuses anything that is not plain RAM; nothing read from the trace
 *     ring or from memory is dereferenced without it.
 *   - Teardown is ncp_dev_teardown: it clears the magic and zeroes page 0
 *     only while page 0 still carries this instance's nonce.
 */
#ifndef NC_MAILBOX_H
#define NC_MAILBOX_H

#include <stdbool.h>
#include <stdint.h>

#include "ncproto.h"
#include "transport.h"

/* Bytes requested from env.alloc: the mailbox plus room to align it to 512.
 * This is also what leaks per launch when the old block cannot be proven. */
#define NC_MB_ALLOC_SIZE   (NCP_MAILBOX_SIZE + NCP_MAILBOX_ALIGN - 1u)

/* Longest prompt send_prompt accepts and longest DEBUG_INJECT text kept (the
 * UI's own limit is 512 bytes). */
#define NC_MB_TEXT_MAX     1024u

/* Control frames (HELLO, CANCEL, ERROR, PING and screenshot replies) waiting
 * for room in the D2H ring. More than this are dropped and counted. A power
 * of two (the queue index is masked, not divided). */
#define NC_MB_CTL_QUEUE    8u

/* The trace ring (sdk/hb_trace.c): 16-byte header, 256 entries of 16 bytes. */
#define NC_MB_TRACE_MAGIC   0x48425452u   /* 'HBTR' */
#define NC_MB_TRACE_SLOTS   256u
#define NC_MB_TRACE_BYTES   (16u + 16u * NC_MB_TRACE_SLOTS)

/* Re-publish "NCMB" when this many trace entries were logged since the last
 * publication (the ring holds 256), checked every NC_MB_REPUB_CHECK_MS. */
#define NC_MB_REPUB_ENTRIES   192u
#define NC_MB_REPUB_CHECK_MS  1000u

/* The UI calls the host lost when its heartbeat has not moved this long. */
#define NC_MB_HOST_LOST_MS    NCP_PEER_TIMEOUT_MS

/* Delay between calling on_screenshot() and answering DEBUG_SCREENSHOT. The
 * UI captures SHOT_DELAY_MS (300 ms) after the callback (claude.c); the
 * transport cannot see the capture finish, so it answers after this. */
#define NC_MB_SHOT_REPLY_MS   1000u

/* Write a "NCMBSTAT" trace entry at most this often, and only on change. */
#define NC_MB_STAT_MS         10000u

/* Status texts shown through on_status(). */
#define NC_MB_ST_WAITING   "Waiting for host"
#define NC_MB_ST_CONNECTED "Connected"
#define NC_MB_ST_LOST      "Host lost"
#define NC_MB_ST_VERSION   "Host version mismatch"

/* Everything device-specific. ctx is passed back to every call. */
typedef struct {
    void *ctx;
    /* Allocate size bytes; return the block's device address, 0 on failure.
     * The block is never freed. */
    uint32_t (*alloc)(void *ctx, uint32_t size);
    /* A pointer through which [addr, addr + len) can be accessed, or NULL if
     * that range is not plain RAM (or wraps). The only way mailbox.c turns
     * a device address into a pointer. */
    void *(*map)(void *ctx, uint32_t addr, uint32_t len);
    /* Device address of the current boot's trace ring, 0 if there is none
     * (no resident boot report). Its contents are validated here. */
    uint32_t (*ring_addr)(void *ctx);
    /* Monotonic milliseconds (wraps modulo 2^32). */
    uint32_t (*now_ms)(void *ctx);
    /* Entropy for the session nonce. Need not be uniform: it is mixed with
     * the block address, and a nonce equal to the previous one is skipped. */
    uint32_t (*random32)(void *ctx);
    /* hb_trace_log. tag is at most 8 characters. */
    void (*log)(void *ctx, const char *tag, uint32_t v1, uint32_t v2);
    /* Data-cache maintenance for [p, p + len) of the mailbox: clean, then
     * invalidate (docs/protocol.md section 7). NULL: no maintenance. Called
     * on the whole mailbox before init, on pages 1 to 7 before each poll,
     * and on page 0 after each commit and after teardown. */
    void (*cache_sync)(void *ctx, void *p, uint32_t len);
} nc_mb_env;

typedef enum {
    NC_MB_OFF = 0,        /* not initialised, or shut down */
    NC_MB_WAITING,        /* published, no host session with a HELLO yet */
    NC_MB_CONNECTED,      /* host HELLO received, heartbeat moving */
    NC_MB_LOST,           /* host was there; detached or heartbeat stopped */
    NC_MB_VERSION         /* host HELLO with another version: silent */
} nc_mb_state;

typedef struct {
    uint8_t  type, flags;
    uint16_t len;
    uint32_t ref, arg;
    uint8_t  payload[NCP_MAX_PAYLOAD];
} nc_mb_ctl;

typedef struct {
    /* Set by nc_mb_init, never changed after. */
    nc_mb_env              env;
    const nc_transport_cb *cb;
    void                  *ui;
    uint32_t               caps;
    const char            *hello;    /* HELLO payload (software name) */

    /* The mailbox. mb is env.map(mb_addr, NCP_MAILBOX_SIZE). */
    ncp_session  s;
    uint8_t     *mb;
    uint32_t     mb_addr;
    uint32_t     nonce;
    uint32_t     reused;             /* 1 if the block came from an earlier launch */
    nc_mb_state  state;
    bool         was_connected;      /* a host said HELLO in this session */

    /* Host liveness, for the status line only. */
    uint32_t     peer_hb, peer_hb_ms;

    /* Outgoing queue: control frames first, then the prompt's fragments. */
    nc_mb_ctl    ctl[NC_MB_CTL_QUEUE];
    uint32_t     ctl_head, ctl_count;
    uint8_t      prompt[NC_MB_TEXT_MAX];
    uint32_t     prompt_len, prompt_off;   /* off < len: fragments left */
    uint32_t     prompt_xid;

    /* Exchange state (docs/protocol.md section 12). */
    uint32_t     xid;                /* last xid used in this host session */
    bool         open;               /* xid sent, no END and no CANCEL yet */
    bool         reported;           /* on_error already ended it for the UI */

    /* DEBUG_INJECT reassembly and the pending screenshot answer. */
    uint8_t      inject[NC_MB_TEXT_MAX];
    uint32_t     inject_len;
    bool         inject_more;
    bool         shot_pending;
    uint32_t     shot_ref, shot_due_ms;

    /* Housekeeping. */
    uint32_t     pub_count;          /* trace ring count after our last NCMB */
    uint32_t     pub_check_ms;
    uint32_t     stat_ms, stat_torn, stat_sync;
    uint32_t     cache_syncs;        /* env.cache_sync calls */
    uint32_t     ctl_dropped;        /* control frames dropped, queue full */
    uint32_t     resets;             /* NCP_E_CORRUPT re-initialisations */
    uint8_t      rx[NCP_FRAME_MAX];
} nc_mb;

/* What the trace ring says about an earlier launch. */
typedef struct {
    uint32_t addr, nonce;            /* newest "NCMB" entry, 0 if none */
    uint32_t count;                  /* ring entry count, 0 if no valid ring */
} nc_mb_ring_info;

/* Read the current boot's trace ring through env: its entry count and the
 * newest "NCMB" entry. Every pointer comes from env.map; garbage in the ring
 * yields zeros. Exposed for tests. */
void nc_mb_ring_scan(const nc_mb_env *env, nc_mb_ring_info *out);

/* Find or allocate the block, initialise page 0 with a fresh nonce, publish
 * "NCMB" (address, nonce) and report "Waiting for host". Returns false (and
 * writes nothing) if no block could be had. caps: NCP_CAP_* advertised in
 * HELLO. hello: the HELLO payload, a static string. */
bool nc_mb_init(nc_mb *m, const nc_mb_env *env, const nc_transport_cb *cb,
                void *ui, uint32_t caps, const char *hello);

/* Every UI frame: commit (heartbeat + 1) and clean page 0. Nothing else. */
void nc_mb_frame(nc_mb *m);

/* The poll timer: one full protocol cycle (docs/protocol.md 9.1 step 3) with
 * all callbacks, then commit. */
void nc_mb_poll(nc_mb *m);

/* nc_transport semantics (transport.h). */
bool nc_mb_send_prompt(nc_mb *m, const char *utf8, uint32_t len);
void nc_mb_cancel(nc_mb *m);

/* Teardown: ncp_dev_teardown (instance-scoped, magic first), clean page 0,
 * forget the block. The block is not freed. Idempotent. */
void nc_mb_shutdown(nc_mb *m);

#endif /* NC_MAILBOX_H */
