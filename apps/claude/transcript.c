/*
 * transcript.c - bounded chat transcript buffer. See transcript.h.
 *
 * Plain C99 with no library calls, so the same file builds for the device
 * (freestanding, no libc) and for the host unit test.
 */
#include "transcript.h"

#define CAP ((uint32_t)NC_TRANSCRIPT_CAP)

static int is_cont(uint8_t b) { return (b & 0xC0u) == 0x80u; }

/* Range of the byte after a lead byte (Unicode Table 3-7). Rejects overlong
 * forms (E0 80..9F, F0 80..8F), UTF-16 surrogates (ED A0..BF) and code
 * points above U+10FFFF (F4 90..BF). */
static int second_byte_ok(uint8_t lead, uint8_t b)
{
    switch (lead) {
    case 0xE0u: return b >= 0xA0u && b <= 0xBFu;
    case 0xEDu: return b >= 0x80u && b <= 0x9Fu;
    case 0xF0u: return b >= 0x90u && b <= 0xBFu;
    case 0xF4u: return b >= 0x80u && b <= 0x8Fu;
    default:   return 1;
    }
}

static void move_down(char *dst, const char *src, uint32_t n)
{
    for (uint32_t i = 0; i < n; i++) dst[i] = src[i];
}

/* Drop at least `need` bytes (0 < need <= len) from the front. Cut just after
 * the first newline that removes enough; if no newline is left, cut on the
 * first character boundary at or after `need`. */
static void drop_front(nc_transcript *t, uint32_t need)
{
    uint32_t cut, i;
    for (i = need - 1; i < t->len; i++)
        if (t->text[i] == '\n') break;
    if (i < t->len) {
        cut = i + 1;
    } else {
        cut = need;
        while (cut < t->len && is_cont((uint8_t)t->text[cut])) cut++;
    }
    move_down(t->text, t->text + cut, t->len - cut);
    t->len -= cut;
    t->text[t->len] = 0;
    t->dropped += cut;
}

/* Store bytes that are already whole, sanitised characters. */
static void put(nc_transcript *t, const uint8_t *s, uint32_t n)
{
    if (n == 0) return;
    if (n > CAP) {
        /* Longer than the whole buffer: keep only its tail, starting on a
         * character boundary. */
        uint32_t skip = n - CAP;
        while (skip < n && is_cont(s[skip])) skip++;
        t->dropped += t->len + skip;
        t->len = 0;
        s += skip;
        n -= skip;
    } else if (t->len + n > CAP) {
        drop_front(t, t->len + n - CAP);
    }
    for (uint32_t i = 0; i < n; i++) t->text[t->len + i] = (char)s[i];
    t->len += n;
    t->text[t->len] = 0;
}

static void put_str(nc_transcript *t, const char *s)
{
    uint32_t n = 0;
    while (s[n]) n++;
    put(t, (const uint8_t *)s, n);
}

void nc_transcript_init(nc_transcript *t)
{
    t->len = 0;
    t->dropped = 0;
    t->pend_len = 0;
    t->pend_need = 0;
    t->role = 0;
    t->text[0] = 0;
}

void nc_transcript_begin(nc_transcript *t, nc_role role)
{
    t->pend_len = 0;
    t->pend_need = 0;
    if (t->len > 0 && t->text[t->len - 1] != '\n') put_str(t, "\n");
    if (role == NC_ROLE_USER) {
        if (t->len > 0) put_str(t, "\n");
        put_str(t, NC_TRANSCRIPT_USER_PREFIX);
    } else if (role == NC_ROLE_REPLY && t->role == NC_ROLE_USER && t->len > 0) {
        /* Without this, the continuation lines of a wrapped prompt look
         * exactly like reply lines (QA of #15 on the device). */
        put_str(t, "\n");
    }
    t->role = (uint8_t)role;
}

#define STAGE 64u

void nc_transcript_append(nc_transcript *t, const char *utf8, uint32_t len)
{
    const uint8_t *in = (const uint8_t *)utf8;
    uint8_t stage[STAGE];
    uint32_t sl = 0;

    if (!utf8) return;
    for (uint32_t i = 0; i < len; i++) {
        uint8_t b = in[i];
        if (sl > STAGE - 4u) { put(t, stage, sl); sl = 0; }

        if (t->pend_need) {
            if (is_cont(b) && t->pend_len == 1 && !second_byte_ok(t->pend[0], b)) {
                /* Overlong, surrogate or above U+10FFFF: drop the lead and
                 * this byte; the rest of the sequence are stray
                 * continuation bytes and are skipped below. */
                t->pend_len = 0;
                t->pend_need = 0;
                continue;
            }
            if (is_cont(b)) {
                t->pend[t->pend_len++] = b;
                if (t->pend_len == t->pend_need) {
                    for (uint8_t k = 0; k < t->pend_len; k++) stage[sl++] = t->pend[k];
                    t->pend_len = 0;
                    t->pend_need = 0;
                }
                continue;
            }
            /* Malformed: the character never completed. Drop it and treat
             * this byte as the start of something new. */
            t->pend_len = 0;
            t->pend_need = 0;
        }

        if (b < 0x80u) {
            if (b == '\t') b = ' ';
            else if (b != '\n' && (b < 0x20u || b == 0x7Fu)) continue;
            stage[sl++] = b;
            continue;
        }

        uint8_t need;
        if (b >= 0xC2u && b <= 0xDFu)      need = 2;
        else if (b >= 0xE0u && b <= 0xEFu) need = 3;
        else if (b >= 0xF0u && b <= 0xF4u) need = 4;
        else continue;                     /* stray continuation or invalid lead */
        t->pend[0] = b;
        t->pend_len = 1;
        t->pend_need = need;
    }
    put(t, stage, sl);
}

void nc_transcript_append_str(nc_transcript *t, const char *s)
{
    uint32_t n = 0;
    if (!s) return;
    while (s[n]) n++;
    nc_transcript_append(t, s, n);
}
