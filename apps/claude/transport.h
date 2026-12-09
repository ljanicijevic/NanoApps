/*
 * transport.h - the link between the chat UI (claude.c) and whatever carries
 * prompts to the host: transport_echo.c (no link), transport_usb.c (the
 * USB mailbox, #7), a Bluetooth transport in Phase 2.
 *
 * The two structs below are the shared contract from issue #6. Do not change
 * their shape; add new behaviour behind the existing members instead.
 *
 * Contract:
 *   - Everything runs on the LVGL/UI task. There are no threads.
 *   - init() is called once at launch. It stores cb and ui and may call
 *     cb->on_status() before it returns. It returns false if the transport
 *     cannot run; the UI then shows an error and never calls send_prompt().
 *   - poll() is called every NC_POLL_PERIOD_MS from an LVGL timer. Callbacks
 *     other than the first on_status normally fire from inside poll().
 *   - send_prompt() returns false if the prompt was not accepted (busy, not
 *     connected, too long). The text is borrowed for the call only.
 *   - A reply is any number of on_text_delta() calls followed by one on_end()
 *     or one on_error(). A delta may end in the middle of a UTF-8 character;
 *     the UI reassembles it.
 *   - cancel() asks the transport to stop the current reply. The UI treats
 *     the reply as finished at once and ignores every delta, on_end and
 *     on_error from then until the next send_prompt(), so cancel() does not
 *     have to call on_end(). An on_error() at any other time, even with no
 *     reply open, is shown in the transcript.
 *   - on_inject() and on_screenshot() are debug hooks (DEBUG_INJECT and the
 *     screenshot frame in the protocol; the echo transport's NC_SELFTEST).
 *   - shutdown() is called before the app exits (from prepare_unload, which
 *     may run long after the frame loop stopped, and may be called again).
 *     It must be idempotent. After it returns the transport must not call
 *     any callback and must hold no memory, with one deliberate exception:
 *     the USB transport's mailbox block is kept, never freed, for the rest
 *     of the boot (docs/protocol.md section 2).
 *   - Strings passed to callbacks are borrowed for the call only.
 */
#ifndef NC_TRANSPORT_H
#define NC_TRANSPORT_H

#include <stdbool.h>
#include <stdint.h>

/* apps/claude/transport.h */
typedef struct {
    void (*on_status)(void *ui, const char *text);          /* status line */
    void (*on_text_delta)(void *ui, const char *utf8, uint32_t len);
    void (*on_end)(void *ui, int status);
    void (*on_error)(void *ui, const char *reason);
    void (*on_inject)(void *ui, const char *utf8, uint32_t len); /* type into composer and send */
    void (*on_screenshot)(void *ui);
} nc_transport_cb;

typedef struct {
    bool (*init)(const nc_transport_cb *cb, void *ui);
    void (*poll)(void);                                      /* called from an LVGL timer */
    bool (*send_prompt)(const char *utf8, uint32_t len);
    void (*cancel)(void);
    void (*shutdown)(void);                                  /* called before the app exits */
} nc_transport;

/* How often the UI calls poll(). */
#define NC_POLL_PERIOD_MS 40u

/* on_end() status for a reply that completed normally. Any other value is
 * shown in the transcript as an abnormal end. */
#define NC_END_OK 0

/* Transport implementations. The Makefile compiles exactly one of them,
 * chosen with NC_TRANSPORT=<name> (default usb), and passes
 * -DNC_TRANSPORT_IMPL=nc_transport_<name> to claude.c. */
extern const nc_transport nc_transport_echo;
extern const nc_transport nc_transport_usb;

#endif /* NC_TRANSPORT_H */
