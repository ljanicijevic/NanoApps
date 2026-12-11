/*
 * counter.h — the state the counter extension shares with its app.
 *
 * Both sides include this header: the extension (counter.c) owns the struct, and
 * apps/ext_counter reads it through hb_extension_find(). An app may be newer or
 * older than the extension installed next to it, so the struct starts with a
 * magic, an ABI number and a size, and the app checks all three before it reads
 * anything else. Add fields only at the end and keep the ABI number; change the
 * ABI number when an existing field changes meaning.
 */
#ifndef COUNTER_H
#define COUNTER_H

#include <stdint.h>
#include "hb_extension.h"

#define COUNTER_EXTENSION_ID  HB_EXTENSION_ID('C', 'N', 'T', 'R')

#define COUNTER_STATE_MAGIC   0x53544e43u   /* 'CNTS' */
#define COUNTER_STATE_ABI     1u

typedef struct {
    uint32_t magic;                 /* COUNTER_STATE_MAGIC                   */
    uint32_t abi;                   /* COUNTER_STATE_ABI                     */
    uint32_t size;                  /* sizeof(counter_state_t) in the extension */
    /* Calls to the entry this boot. The resident calls it once, so this is 1
     * whenever the extension is loaded. */
    volatile uint32_t entry_calls;
    /* Calls to poll(): one per Home action dispatch. Home dispatch is quiet while
     * an app is in the foreground, so this does not move while you watch it. */
    volatile uint32_t polls;
} counter_state_t;

#endif /* COUNTER_H */
