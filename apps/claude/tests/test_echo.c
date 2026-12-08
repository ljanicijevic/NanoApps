/*
 * Host unit test for apps/claude/transport_echo.c (plain cc, no LVGL).
 * Built twice: default, and with NC_SELFTEST=1.
 */
#include <stdio.h>
#include <string.h>

#include "../transport.h"

#ifndef NC_SELFTEST
#define NC_SELFTEST 0
#endif

static int g_fail, g_checks;
#define CHECK(cond) do { g_checks++; if (!(cond)) { g_fail++; \
    fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #cond); } } while (0)

static char     g_status[64];
static char     g_reply[1024];
static uint32_t g_reply_len;
static int      g_deltas, g_ends, g_end_status = -1, g_errors, g_shots, g_injects;
static char     g_inject[256];
static void    *g_ui_seen;
static const nc_transport *tp = &nc_transport_echo;

static void on_status(void *ui, const char *t) { g_ui_seen = ui; snprintf(g_status, sizeof g_status, "%s", t); }
static void on_delta(void *ui, const char *s, uint32_t n)
{
    (void)ui;
    CHECK(n > 0);
    CHECK(((unsigned char)s[0] & 0xC0) != 0x80);  /* chunks start on a char */
    memcpy(g_reply + g_reply_len, s, n);
    g_reply_len += n;
    g_deltas++;
}
static void on_end(void *ui, int st) { (void)ui; g_ends++; g_end_status = st; }
static void on_error(void *ui, const char *r) { (void)ui; (void)r; g_errors++; }
static void on_inject(void *ui, const char *s, uint32_t n)
{
    (void)ui;
    g_injects++;
    memcpy(g_inject, s, n);
    g_inject[n] = 0;
    /* What the UI does: cancel any reply in progress, type it, send it. */
    tp->cancel();
    CHECK(tp->send_prompt(s, n));
}
static void on_shot(void *ui) { (void)ui; g_shots++; CHECK(g_ends > 0); }

static const nc_transport_cb CB = { on_status, on_delta, on_end, on_error, on_inject, on_shot };

static void reset_counts(void)
{
    g_reply_len = 0; g_deltas = g_ends = g_errors = g_shots = g_injects = 0; g_end_status = -1;
    memset(g_reply, 0, sizeof g_reply);
}

static int run_polls(int max)
{
    int i;
    for (i = 0; i < max && !g_ends; i++) tp->poll();
    return i;
}

static void test_echo_streams_in_chunks(void)
{
    int ui;
    const char *p = "hello there, iPod \xE2\x82\xAC\xE2\x82\xAC\xE2\x82\xAC!";
    CHECK(tp->init(&CB, &ui));
    CHECK(g_ui_seen == &ui);
#if NC_SELFTEST
    CHECK(strcmp(g_status, "Echo mode (self-test)") == 0);
#else
    CHECK(strcmp(g_status, "Echo mode") == 0);
#endif
    reset_counts();
    CHECK(tp->send_prompt(p, (uint32_t)strlen(p)));
    CHECK(!tp->send_prompt("x", 1));               /* busy while streaming */
    CHECK(g_deltas == 0);                          /* nothing until polled */
    run_polls(1000);
    CHECK(g_ends == 1 && g_end_status == NC_END_OK);
    CHECK(g_deltas >= 3);                          /* several chunks */
    CHECK(g_reply_len == strlen(p) && memcmp(g_reply, p, g_reply_len) == 0);
    CHECK(g_errors == 0);
    reset_counts();
    CHECK(tp->send_prompt("again", 5));            /* idle again */
    run_polls(1000);
    CHECK(g_ends == 1);
    CHECK(g_reply_len == 5 && memcmp(g_reply, "again", 5) == 0);
    tp->shutdown();
}

static void test_cancel_and_shutdown(void)
{
    int ui;
    CHECK(tp->init(&CB, &ui));
    reset_counts();
    CHECK(tp->send_prompt("a fairly long prompt to cancel", 30));
    tp->poll(); tp->poll();
    int before = g_deltas;
    tp->cancel();
    for (int i = 0; i < 20; i++) tp->poll();      /* < 2 s: no self-test inject */
    CHECK(g_deltas == before);                     /* no more deltas */
    CHECK(g_ends == 0);
    CHECK(tp->send_prompt("next", 4));             /* accepts a new prompt */
    tp->shutdown();
    reset_counts();
    for (int i = 0; i < 200; i++) tp->poll();      /* no callbacks after shutdown */
    CHECK(g_deltas == 0 && g_ends == 0 && g_injects == 0 && g_shots == 0);
    CHECK(!tp->send_prompt("x", 1));
}

#if !NC_SELFTEST
static void test_long_prompt_truncated_on_char_boundary(void)
{
    static char big[2000];
    size_t n = 0;
    /* "z" then "é" (C3 A9) repeated: byte 512 is the A9 of a pair, so a cut
     * at 512 would split a character. */
    big[n++] = 'z';
    while (n + 2 < sizeof big) { big[n++] = (char)0xC3; big[n++] = (char)0xA9; }
    int ui;
    CHECK(tp->init(&CB, &ui));
    reset_counts();
    CHECK(tp->send_prompt(big, (uint32_t)n));
    run_polls(5000);
    CHECK(g_ends == 1);
    CHECK(g_reply_len == 511);                     /* 512 backed off one byte */
    CHECK((unsigned char)g_reply[g_reply_len - 1] == 0xA9);
    CHECK(memcmp(g_reply, big, g_reply_len) == 0);
    tp->shutdown();
}
#endif

#if NC_SELFTEST
static void test_selftest_injects_then_screenshots(void)
{
    int ui;
    CHECK(tp->init(&CB, &ui));
    reset_counts();
    int polls_to_inject = 0;
    while (!g_injects && polls_to_inject < 1000) { tp->poll(); polls_to_inject++; }
    CHECK(g_injects == 1);
    /* about two seconds at NC_POLL_PERIOD_MS */
    CHECK(polls_to_inject * (int)NC_POLL_PERIOD_MS >= 1900);
    CHECK(polls_to_inject * (int)NC_POLL_PERIOD_MS <= 2100);
    CHECK(strlen(g_inject) > 20);
    CHECK(g_shots == 0);
    run_polls(1000);
    CHECK(g_ends == 1);
    CHECK(g_shots == 1);
    CHECK(g_reply_len == strlen(g_inject) && memcmp(g_reply, g_inject, g_reply_len) == 0);
    for (int i = 0; i < 500; i++) tp->poll();     /* one-shot */
    CHECK(g_injects == 1 && g_shots == 1);
    tp->shutdown();
}
#else
static void test_default_build_has_no_selftest(void)
{
    int ui;
    CHECK(tp->init(&CB, &ui));
    reset_counts();
    for (int i = 0; i < 500; i++) tp->poll();     /* 20 s of polls */
    CHECK(g_injects == 0 && g_shots == 0 && g_deltas == 0 && g_ends == 0);
    tp->shutdown();
}
#endif

int main(void)
{
#if NC_SELFTEST
    test_selftest_injects_then_screenshots();
#else
    test_default_build_has_no_selftest();
#endif
    test_echo_streams_in_chunks();
    test_cancel_and_shutdown();
#if !NC_SELFTEST
    /* Takes longer than 2 s of polls, so the self-test inject would cut in. */
    test_long_prompt_truncated_on_char_boundary();
#endif
    printf("echo transport (NC_SELFTEST=%d): %d checks, %d failed\n",
           NC_SELFTEST, g_checks, g_fail);
    return g_fail ? 1 : 0;
}
