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
 * Loading. Once per boot, on the UI task, in the resident's first Home action
 * dispatch and after its own firmware fixes are applied, the resident:
 *   1. does nothing if HB_EXTENSION_OFF_PATH or HB_EXTENSION_GUARD_PATH exists;
 *   2. lists HB_EXTENSION_DIR, keeps the regular files whose name ends in
 *      ".hbapp" (in any letter case) and does not start with '.', sorts the
 *      names bytewise and keeps the first HB_EXTENSION_MAX;
 *   3. writes HB_EXTENSION_GUARD_PATH, then for each name loads the image into
 *      its own OS-heap block with the checksum, ABI, firmware and relocation
 *      checks of the resident slot (a file that fails them is skipped and no
 *      code of it runs), calls its entry with a hb_extension_host_t, and
 *      registers the hb_extension_t the entry returns;
 *   4. polls every registered extension once, then removes the guard file.
 * File I/O can let another Home dispatch in. While steps 2 to 4 run, the
 * resident passes any such dispatch straight to the firmware and polls nothing,
 * so an entry never runs alongside a poll or the resident's own setup.
 * A boot that dies between writing and removing the guard file leaves it behind,
 * so the next boot starts without extensions instead of failing the same way.
 * The guard covers an extension's entry and its first poll, not a later crash.
 * It stays until someone removes it (the installer does when it installs or
 * removes an extension). With no extension files, nothing is written. The off
 * file is the user's own switch: nothing creates or removes it for them.
 *
 * An extension is never unloaded. If its entry ran but returned no usable
 * descriptor, or an id that is already registered, it is not registered and not
 * polled, but its memory is kept: it may already have installed something.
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
    /* Optional. Called on the UI task at the top of every Home action dispatch.
     * It must be cheap when idle and must not block. Home dispatch is quiet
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
