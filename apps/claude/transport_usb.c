/*
 * transport_usb.c - the USB mailbox transport (issue #7): thin hb_* glue
 * around mailbox.c, which holds all the logic and is unit-tested on the host
 * (apps/claude/tests/test_mailbox.c).
 *
 * What this file decides, and nothing more:
 *   - where memory comes from: hb_os_alloc, never HB_APP_AUX_BLOCK, never
 *     freed (the resident frees the aux block at app exit, before
 *     prepare_unload runs; docs/link.md "App exit and the free hazard");
 *   - which addresses count as RAM: physical SDRAM, 0x08000000..0x0C000000;
 *   - where the current boot's trace ring is: the resident's boot report;
 *   - the clock (hb_time_uptime_ms), the nonce entropy, hb_trace_log;
 *   - the data-cache maintenance (NC_CACHE_SYNC, below);
 *   - when things run: nc_mb_frame() on every UI frame (heartbeat), and
 *     nc_mb_poll() from the app's poll timer (frames and callbacks).
 */
#include "hb_sdk.h"
#include "hb_heap.h"

#include "mailbox.h"
#include "transport.h"

/* NC_CACHE_SYNC=1 (default): clean + invalidate the mailbox's cache lines
 * around every access (mailbox.c cache_sync() lists the points). 0: none,
 * for comparing the echo latency at integration (#9). Set from the Makefile. */
#ifndef NC_CACHE_SYNC
#define NC_CACHE_SYNC 1
#endif

/* Debug capabilities advertised in HELLO (docs/protocol.md section 11). */
#ifndef NC_USB_CAPS
#define NC_USB_CAPS (NCP_CAP_DEBUG_INJECT | NCP_CAP_DEBUG_SCREENSHOT)
#endif

#if NC_CACHE_SYNC
#define NC_USB_HELLO "nanoclaude-app/0.1 usb cache-sync"
#else
#define NC_USB_HELLO "nanoclaude-app/0.1 usb no-cache-sync"
#endif

#define SDRAM_LO        0x08000000u
#define SDRAM_HI        0x0C000000u
/* The resident's boot report and its trace ring pointer (as apps/nclink,
 * ./start trace and the daemon's discovery read them). */
#define BOOT_REPORT     0x086c9b84u
#define BOOT_MAGIC_OFF  0x2cu
#define BOOT_MAGIC      0x32505452u
#define TRACE_PTR_OFF   0x150u
#define TRACE_LO        0x08D00000u

static nc_mb s_mb;
static bool  s_up;

static uint32_t usb_alloc(void *ctx, uint32_t size)
{
    (void)ctx;
    return (uint32_t)(uintptr_t)hb_os_alloc(size);   /* kept for the boot */
}

static void *usb_map(void *ctx, uint32_t addr, uint32_t len)
{
    (void)ctx;
    if (addr < SDRAM_LO || len > SDRAM_HI - SDRAM_LO || addr > SDRAM_HI - len)
        return 0;
    return (void *)(uintptr_t)addr;
}

static uint32_t usb_ring_addr(void *ctx)
{
    uint32_t ring;

    (void)ctx;
    if (*(const volatile uint32_t *)(BOOT_REPORT + BOOT_MAGIC_OFF) != BOOT_MAGIC)
        return 0;
    ring = *(const volatile uint32_t *)(BOOT_REPORT + TRACE_PTR_OFF);
    if (ring < TRACE_LO || ring > SDRAM_HI - NC_MB_TRACE_BYTES)
        return 0;
    return ring;
}

static uint32_t usb_now_ms(void *ctx)
{
    (void)ctx;
    return hb_time_uptime_ms();
}

/* Nonce entropy: the SoC's free-running microsecond counter at launch (its
 * low bits depend on when the user or the host launched the app), mixed with
 * the heap state. mailbox.c mixes this with the block address and never
 * repeats the previous nonce at that address. Not a secret, only a session
 * id. */
static uint32_t usb_random32(void *ctx)
{
    (void)ctx;
    return hb_time_uptime_us() ^ (hb_os_heap_free() << 7) ^ (hb_os_heap_largest() << 19);
}

static void usb_log(void *ctx, const char *tag, uint32_t v1, uint32_t v2)
{
    (void)ctx;
    hb_trace_log(tag, v1, v2);
}

#if NC_CACHE_SYNC
/* CACHE MAINTENANCE. The firmware's cache-maintenance SVC (svc #70, selector
 * 7 in r12) cleans and invalidates [p, p + len): the call sdk/hb_reloc.c and
 * sdk/lv_draw_compositor.c already make on heap buffers. The mailbox is
 * 512-aligned, so every cache line it touches lies inside the mailbox. */
static void usb_cache_sync(void *ctx, void *p, uint32_t len)
{
    register uint32_t r12 __asm__("r12") = 7;
    register uint32_t r0  __asm__("r0")  = (uint32_t)(uintptr_t)p;
    register uint32_t r1  __asm__("r1")  = len;

    (void)ctx;
    __asm__ volatile("svc #70" : "+r"(r12), "+r"(r0), "+r"(r1) :: "memory");
}
#define USB_CACHE_SYNC usb_cache_sync
#else
#define USB_CACHE_SYNC 0
#endif

/* Every UI frame: heartbeat. The host writes only while it sees it move. */
static void usb_frame(void)
{
    nc_mb_frame(&s_mb);
}

static bool usb_init(const nc_transport_cb *cb, void *ui)
{
    nc_mb_env env;

    if (s_up)
        return true;
    env.ctx = 0;
    env.alloc = usb_alloc;
    env.map = usb_map;
    env.ring_addr = usb_ring_addr;
    env.now_ms = usb_now_ms;
    env.random32 = usb_random32;
    env.log = usb_log;
    env.cache_sync = USB_CACHE_SYNC;
    if (!nc_mb_init(&s_mb, &env, cb, ui, NC_USB_CAPS, NC_USB_HELLO))
        return false;
    s_up = true;
    hb_lv_set_frame_cb(usb_frame);
    /* The host writes only while it sees the heartbeat move, and the frame
     * loop stops when the screen goes off (measured on the device: about
     * 90 s after launch with no touch). Keep the panel lit, as apps/nclink
     * does. No explicit release: shutdown runs from prepare_unload, and the
     * SDK releases the lock when the app's arena is freed on switch. */
    hb_wake_lock(true);
    return true;
}

static void usb_poll(void)
{
    if (s_up)
        nc_mb_poll(&s_mb);
}

static bool usb_send_prompt(const char *utf8, uint32_t len)
{
    return s_up && nc_mb_send_prompt(&s_mb, utf8, len);
}

static void usb_cancel(void)
{
    if (s_up)
        nc_mb_cancel(&s_mb);
}

/* From prepare_unload, possibly long after the frame loop stopped. Clears
 * the magic through ncp_dev_teardown (only while page 0 carries this
 * instance's nonce) and keeps the block: it is never freed. */
static void usb_shutdown(void)
{
    if (!s_up)
        return;
    s_up = false;
    hb_lv_set_frame_cb(0);
    nc_mb_shutdown(&s_mb);
}

const nc_transport nc_transport_usb = {
    usb_init,
    usb_poll,
    usb_send_prompt,
    usb_cancel,
    usb_shutdown,
};
