/*
 * transcript.h - the chat transcript as one bounded, NUL-terminated UTF-8
 * buffer.
 *
 * The UI shows the whole buffer in a single LVGL label (set_text_static, so
 * LVGL never copies or allocates for it). When an append would overflow the
 * fixed capacity, the oldest text is dropped at a line boundary; only a single
 * line longer than what has to go is cut inside the line, and then always on a
 * UTF-8 character boundary. The buffer never holds a partial character: bytes
 * of a character split across two appends are held back until it completes.
 *
 * Roles are shown as plain-text markers, so one label is enough:
 *
 *     > what the user sent          (user turn: "> " prefix, blank line before)
 *
 *     the reply, as it streams      (reply: no prefix, blank line before it
 *                                    when it follows a user turn, so a prompt
 *                                    that wraps onto several lines stays
 *                                    apart from the reply below it)
 *     [cancelled]                   (note: on its own line)
 *
 * Input is sanitised: '\t' becomes a space, '\r' and other control bytes are
 * dropped, and malformed UTF-8 is skipped. No LVGL, no hb_*, no libc, no heap.
 */
#ifndef NC_TRANSCRIPT_H
#define NC_TRANSCRIPT_H

#include <stdint.h>

/* Capacity in bytes, excluding the terminating NUL. Overridable for tests. */
#ifndef NC_TRANSCRIPT_CAP
#define NC_TRANSCRIPT_CAP 4096u
#endif

#define NC_TRANSCRIPT_USER_PREFIX "> "

typedef enum {
    NC_ROLE_USER = 1,
    NC_ROLE_REPLY = 2,
    NC_ROLE_NOTE = 3
} nc_role;

typedef struct {
    char     text[NC_TRANSCRIPT_CAP + 1];
    uint32_t len;             /* bytes in text, excluding the NUL           */
    uint32_t dropped;         /* total bytes dropped from the front so far   */
    uint8_t  pend[4];         /* first bytes of an incomplete character      */
    uint8_t  pend_len;        /* bytes held in pend                          */
    uint8_t  pend_need;       /* total length of that character, 0 if none   */
    uint8_t  role;            /* role of the current entry, 0 if none        */
} nc_transcript;

void nc_transcript_init(nc_transcript *t);

/* Start a new entry. USER adds a blank line (unless the transcript is empty)
 * and the "> " prefix; REPLY starts after a blank line when it follows a
 * USER entry, otherwise on a fresh line, as NOTE does. Discards any
 * incomplete character left over from the previous entry. */
void nc_transcript_begin(nc_transcript *t, nc_role role);

/* Append text to the current entry. Safe for any byte sequence and any
 * length, including a len larger than the capacity. */
void nc_transcript_append(nc_transcript *t, const char *utf8, uint32_t len);

/* Append a NUL-terminated string. */
void nc_transcript_append_str(nc_transcript *t, const char *s);

static inline const char *nc_transcript_text(const nc_transcript *t) { return t->text; }
static inline uint32_t    nc_transcript_len(const nc_transcript *t)  { return t->len; }

#endif /* NC_TRANSCRIPT_H */
