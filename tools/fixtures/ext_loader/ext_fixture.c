/*
 * ext_fixture.c — a resident extension for tools/test_extension_loader.py only.
 *
 * One image serves every loader case. The test patches ext_fixture_config in
 * the built image, then wraps it in a slot, to choose what the entry does and
 * which id it reports. The state lets the test count the resident's calls.
 */
#include "hb_shared.h"
#include "hb_sdk.h"

enum {
    FIXTURE_REGISTER = 1,   /* return a good descriptor                  */
    FIXTURE_NULL,           /* return NULL: stay loaded, unregistered    */
    FIXTURE_BAD_MAGIC,      /* return a descriptor with the wrong magic  */
    FIXTURE_DIE,            /* crash inside the entry                    */
};

#define FIXTURE_STATE_MAGIC 0x53584946u   /* 'FIXS' */

/* { what the entry does, the id it reports }. In .data, so the test can patch it. */
volatile uint32_t ext_fixture_config[2] = { FIXTURE_REGISTER, HB_EXTENSION_ID('F', 'I', 'X', '0') };

typedef struct {
    uint32_t magic;
    volatile uint32_t entry_calls;
    volatile uint32_t polls;
    uint32_t resident_version;
} fixture_state_t;

static fixture_state_t s_state = { .magic = FIXTURE_STATE_MAGIC };
static hb_extension_t s_extension;

static void fixture_poll(void)
{
    s_state.polls++;
}

__attribute__((section(".text.entry"), used, noinline))
const hb_extension_t *payload_entry(const hb_extension_host_t *host)
{
    s_state.entry_calls++;
    if (!hb_extension_host_ok(host))
        return 0;
    hb_shared = host->shared;
    s_state.resident_version = host->resident_version;
    hb_trace_log("EXTFIX  ", ext_fixture_config[1], ext_fixture_config[0]);
    if (ext_fixture_config[0] == FIXTURE_NULL)
        return 0;
    if (ext_fixture_config[0] == FIXTURE_DIE)
        __builtin_trap();
    s_extension.magic = ext_fixture_config[0] == FIXTURE_BAD_MAGIC ? 0u : HB_EXTENSION_MAGIC;
    s_extension.version = HB_EXTENSION_VERSION;
    s_extension.size = sizeof s_extension;
    s_extension.id = ext_fixture_config[1];
    s_extension.poll = fixture_poll;
    s_extension.state = &s_state;
    return &s_extension;
}
