/*
 * counter.c — the smallest useful resident extension (sdk/hb_extension.h).
 *
 * The resident loads /Library/Extensions/counter.hbapp once per boot, calls
 * payload_entry() with its host block, and from then on calls poll() at the top
 * of every Home action dispatch. The extension counts both and publishes the
 * counts as its state, which apps/ext_counter finds with hb_extension_find().
 *
 * Copy this folder to start a real extension. The parts every extension needs:
 *   - check the host with hb_extension_host_ok() before using it;
 *   - set hb_shared from the host before calling any SDK code;
 *   - return a descriptor (and the state it points to) that lives in the image,
 *     never on the stack: the resident keeps the pointer for the whole boot;
 *   - keep poll() cheap and never block in it: it runs on the UI task.
 */
#include "hb_shared.h"
#include "hb_sdk.h"
#include "counter.h"

/* Statically initialised, so the header is valid before the entry runs and the
 * image needs no start-up code. */
static counter_state_t s_state = {
    .magic = COUNTER_STATE_MAGIC,
    .abi   = COUNTER_STATE_ABI,
    .size  = sizeof(counter_state_t),
};

static void counter_poll(void)
{
    s_state.polls++;
}

static const hb_extension_t s_extension = {
    .magic   = HB_EXTENSION_MAGIC,
    .version = HB_EXTENSION_VERSION,
    .size    = sizeof(hb_extension_t),
    .id      = COUNTER_EXTENSION_ID,
    .poll    = counter_poll,
    .state   = &s_state,
};

/* The image's entry (the linker entry of every relocatable image). Its own
 * section keeps it from being discarded by --gc-sections. */
__attribute__((section(".text.entry"), used, noinline))
const hb_extension_t *payload_entry(const hb_extension_host_t *host)
{
    /* A resident this header does not describe: stay loaded but unregistered
     * rather than guess at its layout. */
    if (!hb_extension_host_ok(host))
        return 0;
    /* SDK calls such as hb_trace_log() reach the resident through hb_shared, an
     * image-local pointer that is NULL until the extension sets it. */
    hb_shared = host->shared;
    s_state.entry_calls++;
    hb_trace_log("EXTCNTR ", s_state.entry_calls, host->resident_version);
    return &s_extension;
}
