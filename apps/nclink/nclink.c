/*
 * NCLink — USB RAM link echo target for the P1-02 link spike (#2).
 *
 * Allocates one block from the OS heap and aligns two 512-byte pages inside
 * it:
 *   page 0  device-owned: magic, nonce, version, heartbeat, echo, heap stats
 *   page 1  host-owned:   word 0 is a counter, the rest is payload
 * The address goes out through hb_trace_log("NCLK", page0, nonce). Each frame
 * the app bumps the heartbeat and, when the host's counter changes, stores a
 * checksum of page 1 and then copies the counter into page 0 (counter last).
 *
 * The block is deliberately NOT the app's HB_APP_AUX_BLOCK and is never freed:
 * on the device the resident freed the aux block on a second exit-begin
 * (XEXIT twice when USB Connected mode took over) before prepare_unload ran,
 * so a host write in that window, or the clear below, would have hit freed
 * OS heap. Kept for the whole boot, the block stays ours, so a late host
 * write is harmless. The next launch reuses it when its NCLK entry is still
 * in the trace ring (one 1.5 KB block leaks per launch otherwise).
 *
 * prepare_unload clears the magic and logs "NCLKFREE" (released, not freed);
 * the heartbeat stops as soon as the app leaves the screen. The host refuses
 * to write on either.
 *
 * tools/nclink_bench.py is the host side; docs/link.md has the results.
 */
#include "hb_sdk.h"
#include "hb_heap.h"
#include "lvgl/lvgl.h"

#define NCLK_MAGIC   0x4b4c434eu   /* 'NCLK' */
#define NCLK_VERSION 2u   /* 2: block kept for the boot, never freed */
#define PAGE         512u

#define BOOT_REPORT       0x086c9b84u
#define BOOT_MAGIC        0x32505452u
#define TRACE_RING_PTR    (BOOT_REPORT + 0x150u)

enum {
    W_MAGIC, W_NONCE, W_VERSION, W_HEARTBEAT, W_ECHO_COUNTER, W_ECHO_SUM,
    W_HEAP_LARGEST, W_HEAP_FREE, W_UPTIME_MS, W_ECHO_COUNT, W_MAX_GAP_MS, W_TORN
};

static volatile uint32_t *s_p0, *s_p1;
static uint32_t s_nonce, s_last_counter, s_last_ms, s_last_heap_ms, s_last_ui_ms;
static uint32_t s_last_pub_ms, s_pub_count;
static lv_obj_t *s_info;

static void barrier(void)
{
    __asm__ volatile("dsb sy" : : : "memory");
}

static uint32_t mix(uint32_t x)
{
    x ^= x >> 16; x *= 0x7feb352du;
    x ^= x >> 15; x *= 0x846ca68bu;
    x ^= x >> 16;
    return x;
}

/* The resident's trace ring entry count, or 0 if the boot report is absent. */
static uint32_t ring_count(void)
{
    if (*(volatile uint32_t *)(BOOT_REPORT + 0x2cu) != BOOT_MAGIC)
        return 0;
    uint32_t ring = *(volatile uint32_t *)TRACE_RING_PTR;
    if (ring < 0x08d00000u || ring >= 0x0c000000u - 4112u || (ring & 3u))   /* same bound as the host */
        return 0;
    return ((volatile uint32_t *)ring)[2];
}

/* Newest NCLK block published earlier in this boot (the ring resets per
 * boot, and these blocks are never freed), if its page 0 still carries the
 * nonce the entry names. */
static volatile uint32_t *previous_block(void)
{
    if (!ring_count())
        return 0;
    const volatile uint32_t *h = (const volatile uint32_t *)*(volatile uint32_t *)TRACE_RING_PTR;
    uint32_t idx = h[1], n = h[2] < 256u ? h[2] : 256u;
    for (uint32_t k = 0; k < n && idx < 256u; k++) {
        const volatile uint32_t *e = h + 4u + 4u * ((idx + 255u - k) % 256u);
        if (e[0] != 0x4b4c434eu || e[1] != 0x20202020u)     /* "NCLK    " */
            continue;
        uint32_t a = e[2], nonce = e[3];
        if ((a & (PAGE - 1u)) || a < 0x08000000u || a > 0x0c000000u - 2u * PAGE)
            return 0;
        volatile uint32_t *p = (volatile uint32_t *)a;
        return p[W_NONCE] == nonce && p[W_VERSION] == NCLK_VERSION ? p : 0;
    }
    return 0;
}

static void publish(void)
{
    hb_trace_log("NCLK", (uint32_t)(uintptr_t)s_p0, s_nonce);
    s_pub_count = ring_count();
}

static int nclink_prepare_unload(void)
{
    if (s_p0) {
        s_p0[W_MAGIC] = 0;
        barrier();
        hb_trace_log("NCLKFREE", (uint32_t)(uintptr_t)s_p0, s_nonce);
        s_p0 = s_p1 = 0;
    }
    return 1;
}

static void on_frame(void)
{
    uint32_t now = hb_time_uptime_ms();
    if (!s_p0)
        return;
    if (s_last_ms && now - s_last_ms > s_p0[W_MAX_GAP_MS])
        s_p0[W_MAX_GAP_MS] = now - s_last_ms;
    s_last_ms = now;
    s_p0[W_UPTIME_MS] = now;
    s_p0[W_HEARTBEAT]++;

    uint32_t c = s_p1[0];
    if (c != s_last_counter) {
        uint32_t sum = 0;
        for (uint32_t i = 0; i < PAGE / 4u; i++)
            sum += s_p1[i];
        if (s_p1[0] != c)                     /* host write landed mid-sum */
            s_p0[W_TORN]++;
        s_p0[W_ECHO_SUM] = sum;
        s_p0[W_ECHO_COUNT]++;
        barrier();
        s_p0[W_ECHO_COUNTER] = c;             /* counter last */
        s_last_counter = c;
    }
    if (now - s_last_heap_ms >= 250u) {
        s_p0[W_HEAP_LARGEST] = hb_os_heap_largest();
        s_p0[W_HEAP_FREE] = hb_os_heap_free();
        s_last_heap_ms = now;
    }
    /* Re-publish before the 256-entry trace ring overwrites our entry. */
    if (now - s_last_pub_ms >= 1000u) {
        s_last_pub_ms = now;
        if (ring_count() - s_pub_count >= 192u)
            publish();
    }
    barrier();
    if (now - s_last_ui_ms >= 500u) {
        s_last_ui_ms = now;
        lv_label_set_text_fmt(s_info,
            "block %08lx\nheartbeat %lu\necho %lu (%lu)\nlargest %lu KB\nfree %lu KB",
            (unsigned long)(uintptr_t)s_p0, (unsigned long)s_p0[W_HEARTBEAT],
            (unsigned long)s_p0[W_ECHO_COUNTER], (unsigned long)s_p0[W_ECHO_COUNT],
            (unsigned long)(s_p0[W_HEAP_LARGEST] / 1024u),
            (unsigned long)(s_p0[W_HEAP_FREE] / 1024u));
    }
}

HB_APP_ENTRY(payload_entry)
{
    lv_obj_t *scr = lv_screen_active(), *title;
    hb_trace_log("NCLKUP", hb_os_heap_largest(), hb_os_heap_free());
    lv_obj_set_style_bg_color(scr, lv_color_hex(0x111827), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    title = lv_label_create(scr);
    lv_label_set_text(title, "NCLink");
    lv_obj_set_style_text_font(title, &lv_font_montserrat_24, 0);
    lv_obj_set_style_text_color(title, lv_color_hex(0xffffff), 0);
    lv_obj_align(title, LV_ALIGN_TOP_MID, 0, 14);
    s_info = lv_label_create(scr);
    lv_obj_set_style_text_font(s_info, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_info, lv_color_hex(0xfde68a), 0);
    lv_obj_set_pos(s_info, 12, 60);
    lv_label_set_text(s_info, "allocating");

    s_p0 = s_p1 = 0;
    s_last_counter = s_last_ms = s_last_heap_ms = s_last_ui_ms = s_last_pub_ms = 0;
    volatile uint32_t *p0 = previous_block();
    if (p0) {
        p0[W_MAGIC] = 0;                 /* no stale "live" block while we reset it */
        barrier();
        hb_trace_log("NCLKREUS", (uint32_t)(uintptr_t)p0, 0);
    } else {
        uint8_t *raw = hb_os_alloc(3u * PAGE);   /* kept for the boot, never freed */
        if (!raw) {
            hb_trace_log("NCLKNOMEM", hb_os_heap_largest(), 0);
            lv_label_set_text(s_info, "no memory");
            return;
        }
        p0 = (volatile uint32_t *)(((uintptr_t)raw + PAGE - 1u) & ~(uintptr_t)(PAGE - 1u));
    }
    for (uint32_t i = 0; i < 2u * PAGE / 4u; i++)
        p0[i] = 0;
    s_nonce = mix(hb_time_uptime_us() ^ (uint32_t)(uintptr_t)p0 ^ (hb_os_heap_free() << 7));
    if (!s_nonce)
        s_nonce = 1;
    p0[W_NONCE] = s_nonce;
    p0[W_VERSION] = NCLK_VERSION;
    p0[W_HEAP_LARGEST] = hb_os_heap_largest();
    p0[W_HEAP_FREE] = hb_os_heap_free();
    barrier();
    p0[W_MAGIC] = NCLK_MAGIC;            /* magic last */
    barrier();
    s_p1 = p0 + PAGE / 4u;
    s_p0 = p0;
    hb_shared->prepare_unload = nclink_prepare_unload;
    publish();
    hb_wake_lock(true);
    hb_lv_set_frame_cb(on_frame);
}
