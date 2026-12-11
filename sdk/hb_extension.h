/*
 * hb_extension.h — resident extensions.
 *
 * An extension is a separately installed image that runs in the resident's
 * context for the rest of the boot. It is for code whose callbacks and buffers
 * must outlive every app (a Bluetooth channel, a firmware hook), so that a
 * project needing such code does not have to ship its own resident.hbapp.
 *
 * On disk: /Library/Extensions/<name>.hbapp, in the same checked slot format as
 * /Library/resident.hbapp and /Library/netd.hbapp (an HRL1 image, then the
 * ABI/firmware/version words, then an FNV-1a checksum; tools/wrap_resident_slot.py
 * writes it). The checksum finds accidental corruption. It does not authenticate
 * the publisher: an extension runs with the resident's full privileges, exactly
 * like a replaced resident would. The slot's ABI and firmware words must match
 * the resident's, so an old-style slot without them is refused; its version
 * word (the SDK's source timestamp) is not compared with anything, so an
 * extension versions its own state instead.
 *
 * Loading. Once per boot, on the UI task, the resident loads extensions in its
 * first Home action dispatch, after its own firmware fixes are applied (not at
 * its own entry, which runs earlier). It:
 *   1. checks that HB_EXTENSION_DIR exists; without it nothing else happens: one
 *      file-system call, nothing written;
 *   2. loads nothing if HB_EXTENSION_OFF_PATH or HB_EXTENSION_GUARD_PATH exists;
 *   3. lists HB_EXTENSION_DIR and keeps the regular files whose name is one or
 *      more characters from [A-Za-z0-9._-], does not start with '.', ends in
 *      ".hbapp" in any letter case, and is at most HB_EXTENSION_NAME_MAX
 *      characters long; it sorts those names bytewise and keeps the first
 *      HB_EXTENSION_MAX. With none, nothing is written;
 *   4. writes the guard file (`starting`, HB_EXTENSION_GUARD_PATH). If that
 *      fails, nothing is loaded, and a guard file the failed write left half
 *      created is removed;
 *   5. for each name, loads the image into its own OS-heap block, calls its
 *      entry with a hb_extension_host_t and registers the hb_extension_t the
 *      entry returns. Before any of its code runs, the image passes the checked
 *      loader's checks (sdk/hb_reloc_file.c): checksum; ABI and firmware words
 *      equal to the resident's; a well-formed header and relocation table; a
 *      span of at most 1 MB and an alignment of at most 32 bytes; and a largest
 *      free OS-heap block of at least max(span, file size) + alignment + 256 KB.
 *      An old-style slot without the ABI/firmware/version words, which the
 *      loader accepts for the resident's own image, is refused. A file that
 *      fails any of this is skipped, its block freed, and none of its code runs;
 *   6. polls every registered extension once, then removes the guard file,
 *      trying a second time at once if the first removal fails. If both fail,
 *      the guard file stays and the next boot starts without extensions.
 * File I/O can let another Home dispatch in. While steps 1 to 6 run, the
 * resident passes any such dispatch straight to the firmware and polls nothing,
 * so an entry never runs alongside a poll or the resident's own setup.
 * A boot that dies between writing and removing the guard file leaves it behind,
 * so the next boot starts without extensions instead of failing the same way.
 * The guard file covers an extension's entry and its first poll, not a later
 * crash. It stays until someone removes it (the installer does when it installs
 * or removes an extension). The off file is the user's own switch: nothing
 * creates or removes it for them.
 *
 * From then on, the resident calls each registered extension's poll on every
 * Home action dispatch, after its own Bluetooth upkeep, in registration order:
 * not in a dispatch that arrives while extensions are being loaded, and never
 * re-entrantly (a dispatch nested inside a poll polls no extension).
 *
 * An extension is never unloaded. If its entry ran but returned no usable
 * descriptor, or an id that is already registered, it is not registered and not
 * polled, but its memory is kept: it may already have installed something.
 *
 * An extension can only patch firmware functions that the resident and the
 * extensions loaded before it left stock: there is no hook chaining.
 *
 * sdk/hb_ext_lifecycle.h is unrelated apart from the word: it is a separate,
 * host-owned observer for app launch and Home return events, and nothing
 * produces those events yet. An extension gets no launch or Home-return event;
 * poll is all it is called with after its entry.
 *
 * /Library/disabled stops the bootstrap from loading the resident at all, which
 * also means no extension runs.
 */
#ifndef HB_EXTENSION_H
#define HB_EXTENSION_H

#include <stdint.h>

#define HB_EXTENSION_DIR         "/Library/Extensions"
#define HB_EXTENSION_OFF_PATH    "/Library/Extensions/disabled"
#define HB_EXTENSION_GUARD_PATH  "/Library/Extensions/starting"
#define HB_EXTENSION_MAX         4u
/* Longest file name considered, including ".hbapp" and excluding the NUL. */
#define HB_EXTENSION_NAME_MAX    47u

/* A four-character id, e.g. HB_EXTENSION_ID('A','A','P','2'). Never zero. */
#define HB_EXTENSION_ID(a, b, c, d) \
    ((uint32_t)(uint8_t)(a) | ((uint32_t)(uint8_t)(b) << 8) | \
     ((uint32_t)(uint8_t)(c) << 16) | ((uint32_t)(uint8_t)(d) << 24))

struct hb_shared;

/* ---- What the resident hands an extension's entry ---------------------------- */

#define HB_EXTENSION_HOST_MAGIC    0x48545845u   /* 'EXTH' */
#define HB_EXTENSION_HOST_VERSION  1u
typedef struct {
    uint32_t magic;               /* HB_EXTENSION_HOST_MAGIC                     */
    uint32_t version;             /* HB_EXTENSION_HOST_VERSION                   */
    uint32_t size;                /* sizeof(hb_extension_host_t) in the resident */
    /* The resident's shared block. An extension that links SDK code must set its
     * own `hb_shared` to this first: hb_trace_log() and the other SDK lookups go
     * through it. */
    struct hb_shared *shared;
    /* The resident's version (its source timestamp; 0 for a legacy slot). */
    uint32_t resident_version;
} hb_extension_host_t;

/* ---- What an extension's entry returns --------------------------------------- */

#define HB_EXTENSION_MAGIC    0x4e545845u   /* 'EXTN' */
#define HB_EXTENSION_VERSION  1u
typedef struct {
    uint32_t magic;               /* HB_EXTENSION_MAGIC                          */
    uint32_t version;             /* HB_EXTENSION_VERSION                        */
    uint32_t size;                /* sizeof(hb_extension_t) in the extension     */
    uint32_t id;                  /* HB_EXTENSION_ID(...), unique, never zero    */
    /* Optional. Called on the UI task on each Home action dispatch (see
     * "Loading" above). It must be cheap when idle and must not block. Home dispatch is quiet
     * while an app is in the foreground: an extension that needs upkeep then
     * puts a function pointer in its state for its own app to call. */
    void (*poll)(void);
    /* Optional. What hb_extension_find(id) returns to apps. The layout is the
     * extension's own; it should start with a magic, an ABI number and a size so
     * its app can check them before reading anything else. It lives in the
     * extension's image, so it is valid for the rest of the boot. */
    void *state;
} hb_extension_t;
#define HB_EXTENSION_V1_SIZE  24u
#if defined(__arm__)
_Static_assert(sizeof(hb_extension_t) == HB_EXTENSION_V1_SIZE, "hb_extension_t v1 layout");
#endif

/* The image's entry point (linker entry `payload_entry`, like every relocatable
 * image). Called once per boot on the UI task. File I/O is allowed. An extension
 * that patches firmware must check for, and build its trampolines from, the
 * known stock bytes on every boot (the hb_silver_patch_function_*_stock calls):
 * firmware memory can outlive a warm reboot with a previous boot's patch in it.
 * Returns the descriptor, or NULL to stay loaded but unregistered. */
typedef const hb_extension_t *(*hb_extension_entry_t)(const hb_extension_host_t *host);

/* 1 when `host` is one this header's entry may use. */
static inline int hb_extension_host_ok(const hb_extension_host_t *host)
{
    return host && host->magic == HB_EXTENSION_HOST_MAGIC &&
           host->version >= HB_EXTENSION_HOST_VERSION &&
           host->size >= sizeof(hb_extension_host_t) && host->shared;
}

/* ---- How an app finds an extension ------------------------------------------- */

/* Appended to hb_shared_t (hb_shared.h) with its own magic. */
#define HB_EXTENSION_SLOT_MAGIC  0x53545845u   /* 'EXTS' */
typedef struct {
    uint32_t magic;
    /* The `state` of the registered extension with this id, or NULL. */
    void *(*find)(uint32_t id);
} hb_extension_slot_t;

/* The state pointer of the loaded extension `id`. NULL when the resident is too
 * old, the extension is not installed, it failed to load, or it has no state.
 * Check the state's own magic, ABI and size before using it. */
void *hb_extension_find(uint32_t id);

#endif /* HB_EXTENSION_H */
