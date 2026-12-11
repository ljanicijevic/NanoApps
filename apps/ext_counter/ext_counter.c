/*
 * Ext Counter: the app side of the counter extension (system/extensions/counter).
 *
 * An extension runs in the resident for the whole boot; an app reaches it with
 * hb_extension_find(), which returns the extension's state pointer, or NULL when
 * the resident is too old or the extension is not loaded. The state's layout is
 * the extension's own (counter.h), so the app checks its magic, ABI and size
 * before reading the counts: the installed extension may be older or newer than
 * this app.
 *
 * The extension counts the resident's Home action dispatches, which stop while
 * an app is in the foreground. Leave the app, use the Home screen and come back
 * to see the count grow.
 */
#include "hb_sdk.h"
#include "hb_extension.h"
#include "counter.h"
#include "lvgl/lvgl.h"

/* The counter's state, or NULL when it is missing or has a layout this app does
 * not know. */
static const counter_state_t *find_counter(void)
{
    const counter_state_t *state = hb_extension_find(COUNTER_EXTENSION_ID);
    if (!state || state->magic != COUNTER_STATE_MAGIC ||
        state->abi != COUNTER_STATE_ABI || state->size < sizeof(counter_state_t))
        return 0;
    return state;
}

HB_APP_ENTRY(payload_entry)
{
    const counter_state_t *state = find_counter();
    lv_obj_t *scr, *title, *status;

    hb_trace_log("EXTCNTRA", state ? state->polls : 0, state != 0);

    scr = lv_screen_active();
    lv_obj_set_style_bg_color(scr, lv_color_hex(0x0b1020), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);

    title = lv_label_create(scr);
    lv_label_set_text(title, "Ext Counter");
    lv_obj_set_style_text_font(title, &lv_font_montserrat_24, 0);
    lv_obj_set_style_text_color(title, lv_color_hex(0xffffff), 0);
    lv_obj_align(title, LV_ALIGN_TOP_MID, 0, 14);

    status = lv_label_create(scr);
    lv_obj_set_width(status, 216);
    lv_obj_set_pos(status, 12, 70);
    lv_obj_set_style_text_font(status, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(status, lv_color_hex(0xa5f3fc), 0);
    if (state)
        lv_label_set_text_fmt(status, "The counter extension has been polled "
                              "%lu times this boot.\n\nGo Home and come back to "
                              "see it count.", (unsigned long)state->polls);
    else
        lv_label_set_text(status, "The counter extension is not loaded.\n\n"
                                  "Install it with\n./start extension install counter\n\n"
                                  "If it is installed, the EXT lines of "
                                  "./start trace say why.");
}
