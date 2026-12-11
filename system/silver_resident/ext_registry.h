/*
 * ext_registry.h — the pure logic of the resident's extension loader (hb_extension.h):
 *
 *   ext_names_t      which entries of HB_EXTENSION_DIR are extension images, and in what order
 *   ext_registry_t   the extensions that registered, what apps find and what Home dispatch polls
 *
 * No file I/O, no firmware calls and no allocation, so it runs on a desktop
 * (tools/test_ext_registry.c). The resident lists the directory and loads the
 * images; it feeds the names in here and registers the descriptor each image's entry point
 * returns. Single-threaded: everything runs on the UI task. Every function accepts a NULL
 * ext_names_t or ext_registry_t, and a corrupted `count` larger than HB_EXTENSION_MAX is
 * treated as HB_EXTENSION_MAX.
 * SPDX-License-Identifier: MIT
 */
#ifndef EXT_REGISTRY_H
#define EXT_REGISTRY_H

#include <stdint.h>
#include "hb_extension.h"

/* ---- Directory entries ------------------------------------------------------------------ */

/* Directory entries that are extension images, in load order. Zero-initialised = empty. */
typedef struct {
    char     name[HB_EXTENSION_MAX][HB_EXTENSION_NAME_MAX + 1];
    uint32_t count;     /* names kept, <= HB_EXTENSION_MAX                */
    uint32_t dropped;   /* acceptable names that did not fit              */
} ext_names_t;

/* 1 when `name` (a bare file name, no directory) is an extension image: it ends in ".hbapp"
 * in any ASCII case, has something before that, does not start with '.', and is at most
 * HB_EXTENSION_NAME_MAX characters long. */
int  ext_name_ok(const char *name);

/* Offer one file name from the directory listing. Keeps the HB_EXTENSION_MAX bytewise-smallest acceptable names,
 * sorted, whatever order the directory lists them in; counts the others in `dropped`.
 * Rejected names and exact duplicates of a kept name change nothing. A name that was dropped
 * is not remembered, so offering it again counts it again; a directory listing names each
 * file once. */
void ext_names_add(ext_names_t *n, const char *name);

/* ---- Registered extensions -------------------------------------------------------------- */

enum { EXT_REG_OK = 0, EXT_REG_BAD_DESC, EXT_REG_DUP_ID, EXT_REG_FULL };

/* What the registry keeps of a descriptor: a copy, so an extension that rewrites its descriptor
 * after its entry point returned cannot change what is polled or found. */
typedef struct {
    uint32_t id;
    void (*poll)(void);
    void *state;
} ext_record_t;

typedef struct {
    ext_record_t ext[HB_EXTENSION_MAX];   /* in registration order */
    uint32_t count;
    uint32_t polling;                    /* nonzero inside ext_registry_poll() */
} ext_registry_t;                        /* zero-initialised = empty */

/* Register the descriptor an extension's entry point returned. EXT_REG_OK, or why it was
 * refused: EXT_REG_BAD_DESC (NULL registry or descriptor, wrong magic, too old a version, too small, id 0), EXT_REG_DUP_ID
 * (that id is already registered) or EXT_REG_FULL (HB_EXTENSION_MAX already registered).
 * A newer descriptor (larger version and size) is accepted; only its v1 fields are read. */
int   ext_registry_add(ext_registry_t *r, const hb_extension_t *e);

/* The state of the registered extension `id`, or NULL (not registered, or it has none). */
void *ext_registry_find(const ext_registry_t *r, uint32_t id);

/* Call every registered poll once, in registration order. Does nothing when called from
 * inside one of those polls. */
void  ext_registry_poll(ext_registry_t *r);

#endif /* EXT_REGISTRY_H */
