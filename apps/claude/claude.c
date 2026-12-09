/*
 * claude - NanoClaude chat screen (LVGL surface app).
 *
 * One screen, 240 x 432, top to bottom (T9 in abc or 123 mode, the default):
 *
 *   y   0..21   status line   one label, text from the transport's on_status
 *   y  22..205  transcript    a scrolling container holding ONE label that
 *                             shows the bounded buffer in transcript.c (184 px)
 *   y 206..237  composer      one-line textarea (x 4..175) + Send / Cancel
 *                             (x 180..235), drawn over the T9 suggestion strip,
 *                             which hb_t9 hides in these modes
 *   y 240..431  T9 keys       hb_t9 container at y 206..431 (226 px: 32 px
 *                             strip + 2 + 4 rows of 48 px keys)
 *
 * In the T9 "Pred" mode the suggestion strip is visible at y 206..237, so the
 * composer moves up to y 174..205 and the transcript shrinks to y 22..173
 * (152 px). poll_cb() watches the strip and relays out.
 *
 * The app keeps no history beyond the transcript buffer and allocates nothing
 * per message: the transcript, prompt and status text live in static buffers
 * and are handed to LVGL with lv_label_set_text_static. The transport behind
 * transport.h is picked at build time (NC_TRANSPORT, default usb).
 *
 * Exit: the resident has no quit callback for LVGL apps, but it calls
 * hb_shared->prepare_unload before it unloads the app: always before the next
 * launch, and on Home return only when its app refresh runs (it skips that,
 * for example, while /iPod_Control is unreadable). So shutdown() can come
 * late; until then the app is not framing and its timers do not fire.
 * claude_prepare_unload() stops the poll timer, shuts the transport down and
 * deletes the UI.
 */
#include "hb_sdk.h"
#include "hb_prefs.h"
#include "hb_shared.h"
#include "hb_t9.h"
#include "lvgl/lvgl.h"

#include "transcript.h"
#include "transport.h"

#ifndef NC_TRANSPORT_IMPL
#define NC_TRANSPORT_IMPL nc_transport_usb
#endif
extern const nc_transport NC_TRANSPORT_IMPL;

/* App data directory. The app writes no files today; anything it does write
 * in future goes under here. */
#define NC_DATA_DIR "/Data/NanoClaude"

/* ---- layout (pixels) ---- */
#define SCR_W        240
#define SCR_H        432
#define STATUS_H     22
#define KB_H         226          /* hb_t9: 32 strip + 2 + 4 x 48 keys = 226 */
#define KB_Y         (SCR_H - KB_H)                         /* 206 */
#define COMPOSER_H   32           /* = the hb_t9 suggestion strip height */
#define TRANSCRIPT_Y STATUS_H                               /* 22  */
#define TA_X         4
#define TA_W         172
#define TA_H         30
#define BTN_X        180
#define BTN_W        56
#define BTN_H        28
#define FONT_14_LINE 16           /* lv_font_montserrat_14 line height */

#define PROMPT_MAX   512u
#define STATUS_MAX   47u
#define SHOT_DELAY_MS 300u        /* let a few frames reach the compositor */

static nc_transcript s_tr;
static const nc_transport *const s_tp = &NC_TRANSPORT_IMPL;

static lv_obj_t   *s_status;      /* status line label */
static lv_obj_t   *s_view;        /* transcript scroll container */
static lv_obj_t   *s_text;        /* transcript label */
static lv_obj_t   *s_ta;          /* composer textarea */
static lv_obj_t   *s_send;        /* Send (a clickable label: one widget) */
static lv_obj_t   *s_cancel;      /* Cancel, shown instead of Send while streaming */
static lv_obj_t   *s_strip;       /* hb_t9's suggestion strip (first child of kb) */
static lv_timer_t *s_poll_timer;
/* Layout state: 0 not laid out yet, 1 strip hidden, 2 strip shown. (Zero
 * means "unset" because .bss is re-zeroed on every launch, .data is not.) */
static uint8_t     s_layout;

static bool     s_alive;          /* UI built and not yet unloaded */
static bool     s_tp_up;          /* transport init() succeeded */
static bool     s_streaming;      /* a reply is in progress */
static bool     s_cancelled;      /* the last reply was cancelled by the UI */
static bool     s_in_poll;        /* inside poll_cb: deltas are coalesced */
static bool     s_dirty;          /* transcript changed, label not yet refreshed */
static uint32_t s_shot_ticks;     /* poll ticks until a pending screenshot */

static char s_status_buf[STATUS_MAX + 1];
static char s_prompt[PROMPT_MAX + 1];

static int is_cont(uint8_t b) { return (b & 0xC0u) == 0x80u; }

/* Copy at most max bytes of src (length n) into dst, never splitting a UTF-8
 * character, and NUL-terminate. Returns the bytes copied. */
static uint32_t copy_utf8(char *dst, uint32_t max, const char *src, uint32_t n)
{
    if (n > max) {
        n = max;
        while (n > 0 && is_cont((uint8_t)src[n])) n--;
    }
    for (uint32_t i = 0; i < n; i++) dst[i] = src[i];
    dst[n] = 0;
    return n;
}

/* ---- view updates ---- */

static void refresh_transcript(void)
{
    /* Same pointer, new contents: set_text_static re-measures and redraws.
     * It must run before LVGL next renders whenever the buffer has changed,
     * because the label caches line offsets into it. */
    s_dirty = false;
    lv_label_set_text_static(s_text, nc_transcript_text(&s_tr));
    lv_obj_update_layout(s_view);
    lv_obj_scroll_to_y(s_view, LV_COORD_MAX, LV_ANIM_OFF);
}

/* Put the composer in the T9 strip band when the strip is hidden, or just
 * above it when it is shown, and give the transcript the rest. */
static void apply_layout(void)
{
    bool shown = !s_strip || !lv_obj_has_flag(s_strip, LV_OBJ_FLAG_HIDDEN);
    uint8_t want = shown ? 2 : 1;
    if (want == s_layout) return;
    s_layout = want;

    int32_t y = shown ? KB_Y - COMPOSER_H : KB_Y;
    lv_obj_set_y(s_ta, y + (COMPOSER_H - TA_H) / 2);
    lv_obj_set_y(s_send, y + (COMPOSER_H - BTN_H) / 2);
    lv_obj_set_y(s_cancel, y + (COMPOSER_H - BTN_H) / 2);
    lv_obj_set_height(s_view, y - TRANSCRIPT_Y);
    refresh_transcript();
}

static void set_streaming(bool on)
{
    s_streaming = on;
    if (on) {
        lv_obj_add_state(s_send, LV_STATE_DISABLED);
        lv_obj_add_flag(s_send, LV_OBJ_FLAG_HIDDEN);
        lv_obj_remove_flag(s_cancel, LV_OBJ_FLAG_HIDDEN);
    } else {
        lv_obj_add_flag(s_cancel, LV_OBJ_FLAG_HIDDEN);
        lv_obj_remove_state(s_send, LV_STATE_DISABLED);
        lv_obj_remove_flag(s_send, LV_OBJ_FLAG_HIDDEN);
    }
}

static void add_note(const char *a, const char *b)
{
    nc_transcript_begin(&s_tr, NC_ROLE_NOTE);
    nc_transcript_append_str(&s_tr, a);
    if (b) nc_transcript_append_str(&s_tr, b);
    nc_transcript_append_str(&s_tr, "]");
}

static void end_reply(const char *note)
{
    if (note) add_note(note, 0);
    set_streaming(false);
    refresh_transcript();
}

/* ---- sending ---- */

static void do_send(void)
{
    if (!s_alive || s_streaming || !s_tp_up) return;

    const char *txt = lv_textarea_get_text(s_ta);
    uint32_t n = 0;
    while (txt[n]) n++;
    /* Trim surrounding blanks. */
    uint32_t a = 0;
    while (a < n && (txt[a] == ' ' || txt[a] == '\n')) a++;
    while (n > a && (txt[n - 1] == ' ' || txt[n - 1] == '\n')) n--;
    if (n == a) return;
    n = copy_utf8(s_prompt, PROMPT_MAX, txt + a, n - a);

    nc_transcript_begin(&s_tr, NC_ROLE_USER);
    nc_transcript_append(&s_tr, s_prompt, n);
    nc_transcript_begin(&s_tr, NC_ROLE_REPLY);

    s_cancelled = false;
    set_streaming(true);
    if (!s_tp->send_prompt(s_prompt, n)) {
        end_reply("[not sent");
        return;
    }
    lv_textarea_set_text(s_ta, "");
    refresh_transcript();
}

static void on_send_clicked(lv_event_t *e)
{
    (void)e;
    if (lv_obj_has_state(s_send, LV_STATE_DISABLED)) return;
    do_send();
}

static void on_cancel_clicked(lv_event_t *e)
{
    (void)e;
    if (!s_streaming) return;
    s_tp->cancel();
    s_cancelled = true;
    end_reply("[cancelled");
}

/* ---- transport callbacks ---- */

static void cb_status(void *ui, const char *text)
{
    (void)ui;
    uint32_t n = 0;
    if (!s_alive || !text) return;
    while (text[n]) n++;
    copy_utf8(s_status_buf, STATUS_MAX, text, n);
    lv_label_set_text_static(s_status, s_status_buf);
}

static void cb_text_delta(void *ui, const char *utf8, uint32_t len)
{
    (void)ui;
    if (!s_alive || !s_streaming) return;     /* late delta after cancel */
    nc_transcript_append(&s_tr, utf8, len);
    /* Re-measuring up to 4 KB of wrapped text is the costly part, so deltas
     * that arrive during one poll() are refreshed once, at the end of
     * poll_cb, before control returns to LVGL. */
    if (s_in_poll) s_dirty = true;
    else refresh_transcript();
}

static void cb_end(void *ui, int status)
{
    (void)ui;
    if (!s_alive || !s_streaming) return;
    if (status != NC_END_OK) {
        char num[16];
        lv_snprintf(num, sizeof num, "%d", status);
        add_note("[ended with status ", num);
    }
    end_reply(0);
}

static void cb_error(void *ui, const char *reason)
{
    (void)ui;
    if (!s_alive) return;
    /* After a cancel, errors are dropped until the next send, like late
     * deltas and on_end (transport.h). Any other error is shown, even with
     * no reply open. */
    if (!s_streaming && s_cancelled) return;
    add_note("[error: ", reason ? reason : "unknown");
    set_streaming(false);
    refresh_transcript();
}

static void cb_inject(void *ui, const char *utf8, uint32_t len)
{
    (void)ui;
    if (!s_alive || !utf8) return;
    if (s_streaming) {
        s_tp->cancel();
        s_cancelled = true;
        end_reply("[cancelled");
    }
    copy_utf8(s_prompt, PROMPT_MAX, utf8, len);
    lv_textarea_set_text(s_ta, s_prompt);     /* typed into the composer ... */
    do_send();                                /* ... and sent */
}

static void cb_screenshot(void *ui)
{
    (void)ui;
    if (!s_alive) return;
    /* Deltas from the same poll() may still be pending: put them in the
     * label before rendering (the label caches offsets into the buffer). */
    if (s_dirty) refresh_transcript();
    /* Render now, then capture a few frames later so the OS compositor has
     * the current picture (see poll_cb). */
    lv_refr_now(NULL);
    s_shot_ticks = SHOT_DELAY_MS / NC_POLL_PERIOD_MS + 1u;
}

static const nc_transport_cb s_cb = {
    cb_status,
    cb_text_delta,
    cb_end,
    cb_error,
    cb_inject,
    cb_screenshot,
};

static void poll_cb(lv_timer_t *t)
{
    (void)t;
    if (!s_alive) return;
    apply_layout();               /* follows the T9 mode key (strip shown/hidden) */
    if (s_tp_up) {
        s_in_poll = true;
        s_tp->poll();
        s_in_poll = false;
    }
    if (s_dirty && s_alive) refresh_transcript();
    if (s_shot_ticks && --s_shot_ticks == 0) {
        bool ok = hb_screenshot_take();
        hb_trace_log("NCSHOT  ", ok ? 1u : 0u, 0);
    }
}

/* ---- exit ---- */

static int claude_prepare_unload(void)
{
    if (!s_alive) return 1;
    s_alive = false;
    if (s_poll_timer) {
        lv_timer_delete(s_poll_timer);
        s_poll_timer = 0;
    }
    if (s_tp_up) {
        s_tp->shutdown();
        s_tp_up = false;
    }
    /* Everything else the app holds is static (.bss) or in LVGL's pool, which
     * lives in the app image's own .bss. Deleting the widgets returns the pool
     * to empty. The USB transport's mailbox block (hb_os_alloc) is kept on
     * purpose, never freed while the iPod stays booted (transport_usb.c). */
    lv_obj_clean(lv_screen_active());
    s_status = s_view = s_text = s_ta = s_send = s_cancel = s_strip = 0;
    hb_trace_log("NCEXIT  ", 0, 0);
    return 1;
}

/* ---- build ---- */

static uint32_t count_objs(lv_obj_t *o)
{
    uint32_t n = 1, c = lv_obj_get_child_count(o);
    for (uint32_t i = 0; i < c; i++) n += count_objs(lv_obj_get_child(o, (int32_t)i));
    return n;
}

static lv_obj_t *make_button(lv_obj_t *parent, const char *text, uint32_t bg,
                             uint32_t fg, lv_event_cb_t cb)
{
    /* A styled, clickable label instead of button + label: half the widgets. */
    lv_obj_t *b = lv_label_create(parent);
    lv_label_set_text_static(b, text);
    lv_label_set_long_mode(b, LV_LABEL_LONG_CLIP);
    lv_obj_set_pos(b, BTN_X, KB_Y + (COMPOSER_H - BTN_H) / 2);
    lv_obj_set_size(b, BTN_W, BTN_H);
    lv_obj_set_style_text_font(b, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_align(b, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(b, lv_color_hex(fg), 0);
    lv_obj_set_style_pad_top(b, (BTN_H - FONT_14_LINE) / 2, 0);
    lv_obj_set_style_bg_color(b, lv_color_hex(bg), 0);
    lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
    lv_obj_set_style_bg_opa(b, LV_OPA_70, LV_STATE_PRESSED);
    lv_obj_set_style_radius(b, 6, 0);
    lv_obj_add_flag(b, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_remove_flag(b, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(b, cb, LV_EVENT_CLICKED, 0);
    return b;
}

HB_APP_ENTRY(payload_entry)
{
    hb_trace_init();

    lv_obj_t *scr = lv_screen_active();
    lv_obj_set_style_bg_color(scr, lv_color_hex(hb_color_bg()), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    lv_obj_remove_flag(scr, LV_OBJ_FLAG_SCROLLABLE);

    nc_transcript_init(&s_tr);

    /* Status line. */
    s_status = lv_label_create(scr);
    lv_obj_set_pos(s_status, 0, 0);
    lv_obj_set_size(s_status, SCR_W, STATUS_H);
    lv_obj_set_style_pad_left(s_status, 8, 0);
    lv_obj_set_style_pad_right(s_status, 8, 0);
    lv_obj_set_style_pad_top(s_status, (STATUS_H - FONT_14_LINE) / 2, 0);
    lv_obj_set_style_bg_color(s_status, lv_color_hex(hb_color_surface()), 0);
    lv_obj_set_style_bg_opa(s_status, LV_OPA_COVER, 0);
    lv_obj_set_style_text_color(s_status, lv_color_hex(hb_color_text_dim()), 0);
    lv_obj_set_style_text_font(s_status, &lv_font_montserrat_14, 0);
    /* CLIP, not DOT: LVGL does not draw dots on static text. */
    lv_label_set_long_mode(s_status, LV_LABEL_LONG_CLIP);
    s_status_buf[0] = 0;
    lv_label_set_text_static(s_status, s_status_buf);

    /* Transcript: one scrolling container, one label. Height set by
     * apply_layout(). */
    s_view = lv_obj_create(scr);
    lv_obj_set_pos(s_view, 0, TRANSCRIPT_Y);
    lv_obj_set_size(s_view, SCR_W, KB_Y - TRANSCRIPT_Y);
    lv_obj_set_style_radius(s_view, 0, 0);
    lv_obj_set_style_border_width(s_view, 0, 0);
    lv_obj_set_style_bg_color(s_view, lv_color_hex(hb_color_bg()), 0);
    lv_obj_set_style_pad_hor(s_view, 6, 0);
    lv_obj_set_style_pad_ver(s_view, 4, 0);
    lv_obj_set_scroll_dir(s_view, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(s_view, LV_SCROLLBAR_MODE_ACTIVE);

    s_text = lv_label_create(s_view);
    lv_obj_set_width(s_text, lv_pct(100));
    lv_label_set_long_mode(s_text, LV_LABEL_LONG_WRAP);
    lv_obj_set_style_text_color(s_text, lv_color_hex(hb_color_text()), 0);
    lv_obj_set_style_text_font(s_text, &lv_font_montserrat_16, 0);
    lv_label_set_text_static(s_text, nc_transcript_text(&s_tr));

    /* T9 keyboard (hb_t9 builds its own widget tree inside kb). Created
     * before the composer so the composer draws over the strip band. */
    lv_obj_t *kb = lv_obj_create(scr);
    lv_obj_set_pos(kb, 0, KB_Y);
    lv_obj_set_size(kb, SCR_W, KB_H);
    lv_obj_set_style_radius(kb, 0, 0);
    lv_obj_set_style_bg_color(kb, lv_color_hex(hb_color_surface()), 0);
    lv_obj_set_style_border_width(kb, 0, 0);
    lv_obj_set_style_pad_all(kb, 0, 0);
    lv_obj_remove_flag(kb, LV_OBJ_FLAG_SCROLLABLE);

    /* Composer: a one-line textarea. */
    s_ta = lv_textarea_create(scr);
    lv_textarea_set_one_line(s_ta, true);
    lv_obj_set_pos(s_ta, TA_X, KB_Y + (COMPOSER_H - TA_H) / 2);
    lv_obj_set_size(s_ta, TA_W, TA_H);
    lv_obj_set_style_pad_hor(s_ta, 6, 0);
    lv_obj_set_style_pad_ver(s_ta, 5, 0);
    lv_obj_set_style_radius(s_ta, 6, 0);
    lv_obj_set_style_bg_color(s_ta, lv_color_hex(hb_color_bg()), 0);
    lv_obj_set_style_text_color(s_ta, lv_color_hex(hb_color_text()), 0);
    lv_obj_set_style_border_color(s_ta, lv_color_hex(hb_color_text_dim()), 0);
    lv_obj_set_style_border_width(s_ta, 1, 0);
    lv_obj_set_style_text_font(s_ta, &lv_font_montserrat_16, 0);
    lv_textarea_set_placeholder_text(s_ta, "Message");
    lv_textarea_set_max_length(s_ta, PROMPT_MAX);

    s_send   = make_button(scr, "Send", hb_color_primary(),
                           hb_color_on_primary(), on_send_clicked);
    s_cancel = make_button(scr, "Cancel", hb_color_danger(), 0xffffff,
                           on_cancel_clicked);
    lv_obj_add_flag(s_cancel, LV_OBJ_FLAG_HIDDEN);

    hb_t9_create(kb, s_ta);
    /* hb_t9_create() makes the suggestion strip first (sdk/hb_t9.c), so it
     * is kb's first child. If that ever changes, the strip is treated as
     * always shown, which is a safe layout (the composer never covers it). */
    s_strip = lv_obj_get_child(kb, 0);
    apply_layout();

    s_alive = true;
    if (hb_shared) hb_shared->prepare_unload = claude_prepare_unload;

    s_tp_up = s_tp->init(&s_cb, 0);
    if (!s_tp_up) cb_status(0, "Transport failed to start");
    s_poll_timer = lv_timer_create(poll_cb, NC_POLL_PERIOD_MS, 0);

    hb_trace_log("NCWIDGET", count_objs(scr), NC_TRANSCRIPT_CAP);
}
