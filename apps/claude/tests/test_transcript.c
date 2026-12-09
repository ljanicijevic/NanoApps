/*
 * Host unit test for apps/claude/transcript.c (plain cc, no LVGL).
 *
 * Built twice by the Makefile: with the default capacity and with a tiny one
 * (NC_TRANSCRIPT_CAP=64) so overflow is easy to drive. Tests are written
 * against NC_TRANSCRIPT_CAP, not a fixed number.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../transcript.h"

static int g_fail, g_checks;

#define CHECK(cond) do { g_checks++; if (!(cond)) { g_fail++; \
    fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #cond); } } while (0)

static nc_transcript T;   /* static: the struct holds the whole buffer */

/* Strict UTF-8 validity of a NUL-terminated buffer: no truncated or stray
 * sequences anywhere, in particular not at the start or the end. */
static int valid_utf8(const char *s, size_t n)
{
    const unsigned char *p = (const unsigned char *)s;
    size_t i = 0;
    while (i < n) {
        unsigned char b = p[i];
        size_t k;
        if (b < 0x80) k = 1;
        else if (b >= 0xC2 && b <= 0xDF) k = 2;
        else if (b >= 0xE0 && b <= 0xEF) k = 3;
        else if (b >= 0xF0 && b <= 0xF4) k = 4;
        else return 0;
        if (i + k > n) return 0;
        for (size_t j = 1; j < k; j++) if ((p[i + j] & 0xC0) != 0x80) return 0;
        /* No overlong forms, surrogates or code points above U+10FFFF. */
        if (b == 0xE0 && p[i + 1] < 0xA0) return 0;
        if (b == 0xED && p[i + 1] > 0x9F) return 0;
        if (b == 0xF0 && p[i + 1] < 0x90) return 0;
        if (b == 0xF4 && p[i + 1] > 0x8F) return 0;
        i += k;
    }
    return 1;
}

static void check_invariants(void)
{
    CHECK(T.len <= NC_TRANSCRIPT_CAP);
    CHECK(T.text[T.len] == 0);
    CHECK(strlen(T.text) == T.len);
    CHECK(valid_utf8(T.text, T.len));
}

static void test_empty(void)
{
    nc_transcript_init(&T);
    CHECK(T.len == 0);
    CHECK(strcmp(nc_transcript_text(&T), "") == 0);
    check_invariants();
}

static void test_append_and_roles(void)
{
    nc_transcript_init(&T);
    nc_transcript_begin(&T, NC_ROLE_USER);
    nc_transcript_append_str(&T, "hi");
    nc_transcript_begin(&T, NC_ROLE_REPLY);
    nc_transcript_append(&T, "hel", 3);
    nc_transcript_append(&T, "lo", 2);
    CHECK(strcmp(T.text, "> hi\n\nhello") == 0);

    nc_transcript_begin(&T, NC_ROLE_USER);
    nc_transcript_append_str(&T, "again");
    nc_transcript_begin(&T, NC_ROLE_REPLY);
    nc_transcript_append_str(&T, "ok\n");
    nc_transcript_begin(&T, NC_ROLE_NOTE);
    nc_transcript_append_str(&T, "[cancelled]");
    CHECK(strcmp(T.text, "> hi\n\nhello\n\n> again\n\nok\n[cancelled]") == 0);
    CHECK(nc_transcript_len(&T) == strlen(T.text));
    check_invariants();
}

static void test_sanitise(void)
{
    nc_transcript_init(&T);
    nc_transcript_append(&T, "a\tb\r\nc\x01\x7f" "d", 9);
    CHECK(strcmp(T.text, "a b\ncd") == 0);
    /* Stray continuation byte, invalid lead bytes, truncated sequence
     * followed by ASCII: all dropped, the ASCII kept. */
    nc_transcript_init(&T);
    nc_transcript_append(&T, "x\x80y\xC0\xFFz\xE2\x82q", 10);
    CHECK(strcmp(T.text, "xyzq") == 0);
    nc_transcript_append(&T, NULL, 5);       /* tolerated */
    CHECK(strcmp(T.text, "xyzq") == 0);
    check_invariants();

    /* Overlong (E0 80..9F, F0 80..8F), surrogate (ED A0..BF) and above
     * U+10FFFF (F4 90..BF): each whole sequence is dropped, the ASCII
     * around it kept. */
    static const struct { const char *in; uint32_t n; } bad[] = {
        { "a\xE0\x80\xAF" "b", 5 },            /* overlong '/' */
        { "a\xE0\x9F\xBF" "b", 5 },            /* overlong U+07FF */
        { "a\xED\xA0\x80" "b", 5 },            /* surrogate U+D800 */
        { "a\xED\xBF\xBF" "b", 5 },            /* surrogate U+DFFF */
        { "a\xF0\x80\x80\xAF" "b", 6 },       /* overlong 4-byte */
        { "a\xF0\x8F\xBF\xBF" "b", 6 },       /* overlong U+FFFF */
        { "a\xF4\x90\x80\x80" "b", 6 },       /* U+110000 */
        { "a\xF4\xBF\xBF\xBF" "b", 6 },       /* above range */
    };
    for (size_t i = 0; i < sizeof bad / sizeof bad[0]; i++) {
        nc_transcript_init(&T);
        nc_transcript_append(&T, bad[i].in, bad[i].n);
        CHECK(strcmp(T.text, "ab") == 0);
        check_invariants();
        /* Same, one byte per append. */
        nc_transcript_init(&T);
        for (uint32_t k = 0; k < bad[i].n; k++) nc_transcript_append(&T, bad[i].in + k, 1);
        CHECK(strcmp(T.text, "ab") == 0);
    }
    /* The boundary values just inside the ranges are kept. */
    static const char good[] =
        "\xE0\xA0\x80"          /* U+0800 */
        "\xED\x9F\xBF"          /* U+D7FF */
        "\xEE\x80\x80"          /* U+E000 */
        "\xF0\x90\x80\x80"     /* U+10000 */
        "\xF4\x8F\xBF\xBF";    /* U+10FFFF */
    nc_transcript_init(&T);
    nc_transcript_append_str(&T, good);
    CHECK(strcmp(T.text, good) == 0);
    check_invariants();
}

static void test_utf8_split_across_appends(void)
{
    /* "€" is E2 82 AC; "😀" is F0 9F 98 80. Feed them one byte at a time. */
    const char *s = "a\xE2\x82\xAC" "b\xF0\x9F\x98\x80" "c";
    nc_transcript_init(&T);
    for (size_t i = 0; s[i]; i++) {
        nc_transcript_append(&T, s + i, 1);
        check_invariants();               /* never holds a partial character */
    }
    CHECK(strcmp(T.text, s) == 0);

    /* A partial character at the end of an entry is discarded by begin(). */
    nc_transcript_init(&T);
    nc_transcript_append(&T, "x\xE2\x82", 3);
    CHECK(strcmp(T.text, "x") == 0);
    nc_transcript_begin(&T, NC_ROLE_NOTE);
    nc_transcript_append(&T, "\xAC" "y", 2);   /* orphan continuation dropped */
    CHECK(strcmp(T.text, "x\ny") == 0);
    check_invariants();
}

static void test_overflow_drops_whole_lines(void)
{
    char line[32];
    nc_transcript_init(&T);
    /* Lines "L0000\n", "L0001\n", ... (6 bytes each) until well past the cap. */
    unsigned total = NC_TRANSCRIPT_CAP * 3 / 6 + 10;
    for (unsigned i = 0; i < total; i++) {
        snprintf(line, sizeof line, "L%04u\n", i % 10000);
        nc_transcript_append_str(&T, line);
        check_invariants();
        /* Front is always the start of a line. */
        CHECK(T.len == 0 || T.text[0] == 'L');
        /* Every line still in the buffer is whole. */
        CHECK(T.len % 6 == 0);
    }
    CHECK(T.dropped > 0);
    CHECK(T.len > NC_TRANSCRIPT_CAP - 6);
    /* Newest line is last. */
    snprintf(line, sizeof line, "L%04u\n", (total - 1) % 10000);
    CHECK(strcmp(T.text + T.len - 6, line) == 0);
    /* Bytes are conserved. */
    CHECK(T.dropped + T.len == total * 6);
}

static void test_overflow_long_line_utf8(void)
{
    /* One unbroken line of 3-byte characters, much longer than the buffer,
     * appended in chunks that split characters. With no newline to cut at,
     * the drop falls back to a character boundary. */
    static char big[NC_TRANSCRIPT_CAP * 3 + 30];
    size_t n = 0;
    while (n + 3 < sizeof big) { big[n++] = (char)0xE2; big[n++] = (char)0x82; big[n++] = (char)0xAC; }
    nc_transcript_init(&T);
    nc_transcript_append_str(&T, "first line\n");
    for (size_t off = 0; off < n; ) {
        size_t c = 7;                 /* not a multiple of 3 */
        if (off + c > n) c = n - off;
        nc_transcript_append(&T, big + off, (uint32_t)c);
        off += c;
        check_invariants();
        CHECK(((unsigned char)T.text[0] & 0xC0) != 0x80);
    }
    CHECK(T.len % 3 == 0);
    CHECK(T.len > NC_TRANSCRIPT_CAP - 3);
    CHECK(strstr(T.text, "first") == NULL);   /* the old line went first */
}

static void test_single_append_larger_than_cap(void)
{
    static char big[NC_TRANSCRIPT_CAP * 2 + 5];
    size_t n = 0;
    /* 2-byte characters ("é" = C3 A9), odd total so the tail cut must adjust. */
    big[n++] = 'z';
    while (n + 2 < sizeof big) { big[n++] = (char)0xC3; big[n++] = (char)0xA9; }
    nc_transcript_init(&T);
    nc_transcript_append_str(&T, "old\n");
    nc_transcript_append(&T, big, (uint32_t)n);
    check_invariants();
    CHECK(T.len >= NC_TRANSCRIPT_CAP - 1);
    CHECK(strstr(T.text, "old") == NULL);
    CHECK((unsigned char)T.text[0] == 0xC3);
    CHECK(T.dropped + T.len == 4 + n);
}

static void test_drop_prefers_line_boundary(void)
{
    /* Fill with one long first line and short lines after it; the next
     * overflow must remove the first line entirely, not just a few bytes. */
    nc_transcript_init(&T);
    unsigned first = NC_TRANSCRIPT_CAP / 2;
    for (unsigned i = 0; i < first; i++) nc_transcript_append(&T, "a", 1);
    nc_transcript_append(&T, "\n", 1);
    while (T.len + 4 <= NC_TRANSCRIPT_CAP) nc_transcript_append_str(&T, "bb\n");
    /* pad to exactly full */
    while (T.len < NC_TRANSCRIPT_CAP) nc_transcript_append(&T, "c", 1);
    CHECK(T.len == NC_TRANSCRIPT_CAP);
    CHECK(T.text[0] == 'a');
    nc_transcript_append(&T, "d", 1);
    check_invariants();
    CHECK(T.text[0] == 'b');              /* whole "aaa...\n" line gone */
    CHECK(T.dropped == first + 1);
    CHECK(T.text[T.len - 1] == 'd');
}

/* A prompt long enough to wrap onto several label lines is kept apart from
 * the reply by a blank line (its continuation lines carry no "> "); notes
 * and replies that do not follow a prompt get no extra line. */
static void test_reply_separated_from_wrapped_prompt(void)
{
    const char *prompt = "this prompt is long enough to wrap onto three or four lines on the screen";
    const char *nl;
    nc_transcript_init(&T);
    nc_transcript_begin(&T, NC_ROLE_USER);
    nc_transcript_append_str(&T, prompt);
    nc_transcript_begin(&T, NC_ROLE_REPLY);
    nc_transcript_append_str(&T, "reply");
    if (NC_TRANSCRIPT_CAP >= 128u) {
        nl = strstr(T.text, prompt);
        CHECK(nl == T.text + 2);
        CHECK(strcmp(nl + strlen(prompt), "\n\nreply") == 0);
    }
    check_invariants();
    /* A reply that does not follow a prompt (a second REPLY begin, or one
     * after a note) starts on a fresh line only. */
    nc_transcript_init(&T);
    nc_transcript_begin(&T, NC_ROLE_NOTE);
    nc_transcript_append_str(&T, "[x]");
    nc_transcript_begin(&T, NC_ROLE_REPLY);
    nc_transcript_append_str(&T, "r");
    CHECK(strcmp(T.text, "[x]\nr") == 0);
    /* An empty transcript gets no leading blank line. */
    nc_transcript_init(&T);
    nc_transcript_begin(&T, NC_ROLE_REPLY);
    nc_transcript_append_str(&T, "r");
    CHECK(strcmp(T.text, "r") == 0);
    /* A note right after the prompt (send failed) is unchanged. */
    nc_transcript_init(&T);
    nc_transcript_begin(&T, NC_ROLE_USER);
    nc_transcript_append_str(&T, "p");
    nc_transcript_begin(&T, NC_ROLE_NOTE);
    nc_transcript_append_str(&T, "[n]");
    CHECK(strcmp(T.text, "> p\n[n]") == 0);
}

int main(void)
{
    test_empty();
    test_append_and_roles();
    test_reply_separated_from_wrapped_prompt();
    test_sanitise();
    test_utf8_split_across_appends();
    test_overflow_drops_whole_lines();
    test_overflow_long_line_utf8();
    test_single_append_larger_than_cap();
    test_drop_prefers_line_boundary();
    printf("transcript (cap %u): %d checks, %d failed\n",
           (unsigned)NC_TRANSCRIPT_CAP, g_checks, g_fail);
    return g_fail ? 1 : 0;
}
