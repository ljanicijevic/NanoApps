/*
 * ext_registry.c — see ext_registry.h.
 * SPDX-License-Identifier: MIT
 */
#include "ext_registry.h"

#define SUFFIX      ".hbapp"
#define SUFFIX_LEN  6u

static char lower(char c) { return (c >= 'A' && c <= 'Z') ? (char)(c - 'A' + 'a') : c; }

/* Bytewise, like strcmp on unsigned chars: the order is the same on every host and on the
 * device, whatever the signedness of char. */
static int name_cmp(const char *a, const char *b)
{
    const unsigned char *x = (const unsigned char *)a, *y = (const unsigned char *)b;
    while (*x && *x == *y) { x++; y++; }
    return (int)*x - (int)*y;
}

static void name_copy(char *d, const char *s)
{
    uint32_t i = 0;
    for (; s[i]; i++) d[i] = s[i];
    d[i] = 0;
}

int ext_name_ok(const char *name)
{
    if (!name || name[0] == '.') return 0;   /* also macOS's "._x.hbapp" AppleDouble files */
    uint32_t len = 0;
    while (name[len]) {
        if (++len > HB_EXTENSION_NAME_MAX) return 0;   /* stop reading: the name is too long */
    }
    if (len <= SUFFIX_LEN) return 0;
    for (uint32_t i = 0; i < SUFFIX_LEN; i++)
        if (lower(name[len - SUFFIX_LEN + i]) != SUFFIX[i]) return 0;
    return 1;
}

void ext_names_add(ext_names_t *n, const char *name)
{
    if (!n || !ext_name_ok(name)) return;
    if (n->count > HB_EXTENSION_MAX) n->count = HB_EXTENSION_MAX;

    /* Where it goes in the sorted list; an exact duplicate is the same file listed twice. */
    uint32_t at = 0;
    for (; at < n->count; at++) {
        int c = name_cmp(name, n->name[at]);
        if (c == 0) return;
        if (c < 0) break;
    }
    if (at == HB_EXTENSION_MAX) { n->dropped++; return; }   /* full, and after every kept name */

    /* Make room. When full, the largest kept name falls off the end. */
    uint32_t last = n->count;
    if (last == HB_EXTENSION_MAX) { n->dropped++; last--; } else n->count++;
    for (uint32_t i = last; i > at; i--) name_copy(n->name[i], n->name[i - 1]);
    name_copy(n->name[at], name);
}

int ext_registry_add(ext_registry_t *r, const hb_extension_t *e)
{
    /* Check the header words before reading anything else: a descriptor smaller than v1 may
     * end before `id`. */
    if (!r || !e || e->magic != HB_EXTENSION_MAGIC || e->version < HB_EXTENSION_VERSION ||
        e->size < HB_EXTENSION_V1_SIZE)
        return EXT_REG_BAD_DESC;
    /* Read each v1 field once: what was checked is what gets stored. */
    uint32_t id = e->id;
    void (*poll)(void) = e->poll;
    void *state = e->state;
    if (id == 0) return EXT_REG_BAD_DESC;

    for (uint32_t i = 0; i < r->count && i < HB_EXTENSION_MAX; i++)
        if (r->ext[i].id == id) return EXT_REG_DUP_ID;
    if (r->count >= HB_EXTENSION_MAX) return EXT_REG_FULL;

    ext_record_t *x = &r->ext[r->count];
    x->id = id;
    x->poll = poll;
    x->state = state;
    r->count++;
    return EXT_REG_OK;
}

void *ext_registry_find(const ext_registry_t *r, uint32_t id)
{
    if (!r || id == 0) return 0;
    for (uint32_t i = 0; i < r->count && i < HB_EXTENSION_MAX; i++)
        if (r->ext[i].id == id) return r->ext[i].state;
    return 0;
}

void ext_registry_poll(ext_registry_t *r)
{
    /* A poll that ends up back in Home dispatch (a modal, a nested event loop) must not poll
     * itself and the others again before it returns. */
    if (!r || r->polling) return;
    r->polling = 1;
    /* Only the extensions registered when this pass began: one registered by a poll waits
     * for the next pass. */
    uint32_t n = r->count;
    if (n > HB_EXTENSION_MAX) n = HB_EXTENSION_MAX;
    for (uint32_t i = 0; i < n; i++)
        if (r->ext[i].poll) r->ext[i].poll();
    r->polling = 0;
}
