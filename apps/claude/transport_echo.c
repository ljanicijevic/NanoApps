/*
 * transport_echo.c - a transport with no link at all: every prompt is
 * streamed straight back as the reply, a few bytes per chunk on the poll
 * timer, then on_end(). It exists so the UI's streaming path can be built and
 * checked before the USB transport (#7) lands.
 *
 * NC_SELFTEST=1 (a build flag, see the Makefile) adds a self-test: about two
 * seconds after launch the transport injects a fixed prompt through
 * on_inject(), and when that reply ends it calls on_screenshot(). The device
 * check then needs no typing. In the default build none of that code exists.
 *
 * No LVGL, no hb_*, no heap: builds unchanged for the host unit test.
 */
#include "transport.h"

#ifndef NC_SELFTEST
#define NC_SELFTEST 0
#endif

#define ECHO_MAX              512u   /* longest prompt echoed; longer is cut */
#define ECHO_CHUNK            6u     /* bytes per delta (rounded up to a char) */
#define ECHO_POLLS_PER_CHUNK  2u     /* one delta every 80 ms */

static const nc_transport_cb *s_cb;
static void    *s_ui;
static char     s_buf[ECHO_MAX];
static uint32_t s_len, s_pos, s_tick;
static bool     s_active;

#if NC_SELFTEST
#define SELFTEST_DELAY_POLLS (2000u / NC_POLL_PERIOD_MS)
static const char s_selftest_prompt[] =
    "Self-test: hello from NanoClaude, streamed back in chunks.";
static uint32_t s_st_polls;
static int      s_st_state;   /* 0 waiting, 1 injected, 2 done */
#endif

static int is_cont(uint8_t b) { return (b & 0xC0u) == 0x80u; }

static bool echo_init(const nc_transport_cb *cb, void *ui)
{
    if (!cb) return false;
    s_cb = cb;
    s_ui = ui;
    s_len = s_pos = s_tick = 0;
    s_active = false;
#if NC_SELFTEST
    s_st_polls = 0;
    s_st_state = 0;
    s_cb->on_status(s_ui, "Echo mode (self-test)");
#else
    s_cb->on_status(s_ui, "Echo mode");
#endif
    return true;
}

static void echo_poll(void)
{
    if (!s_cb) return;
#if NC_SELFTEST
    if (s_st_state == 0 && ++s_st_polls >= SELFTEST_DELAY_POLLS) {
        s_st_state = 1;
        s_cb->on_inject(s_ui, s_selftest_prompt, sizeof s_selftest_prompt - 1u);
        return;
    }
#endif
    if (!s_active) return;
    if (++s_tick < ECHO_POLLS_PER_CHUNK) return;
    s_tick = 0;

    uint32_t n = s_len - s_pos;
    if (n > ECHO_CHUNK) {
        n = ECHO_CHUNK;
        while (s_pos + n < s_len && is_cont((uint8_t)s_buf[s_pos + n])) n++;
    }
    if (n) s_cb->on_text_delta(s_ui, s_buf + s_pos, n);
    s_pos += n;
    if (s_pos >= s_len) {
        s_active = false;
        s_cb->on_end(s_ui, NC_END_OK);
#if NC_SELFTEST
        if (s_st_state == 1) {
            s_st_state = 2;
            s_cb->on_screenshot(s_ui);
        }
#endif
    }
}

static bool echo_send_prompt(const char *utf8, uint32_t len)
{
    if (!s_cb || s_active || !utf8) return false;
    if (len > ECHO_MAX) {
        len = ECHO_MAX;
        while (len > 0 && is_cont((uint8_t)utf8[len])) len--;
    }
    for (uint32_t i = 0; i < len; i++) s_buf[i] = utf8[i];
    s_len = len;
    s_pos = 0;
    s_tick = 0;
    s_active = true;
    return true;
}

static void echo_cancel(void)
{
    s_active = false;
}

static void echo_shutdown(void)
{
    s_active = false;
    s_cb = 0;
    s_ui = 0;
    s_len = s_pos = s_tick = 0;
}

const nc_transport nc_transport_echo = {
    echo_init,
    echo_poll,
    echo_send_prompt,
    echo_cancel,
    echo_shutdown,
};
