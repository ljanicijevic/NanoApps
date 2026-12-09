# Host unit tests for apps/claude (plain cc, no LVGL, no device).
#
#   make -C apps/claude/tests test
#
# transcript.c is tested at the default capacity and at a tiny one,
# transport_echo.c with and without NC_SELFTEST, and mailbox.c (the USB
# transport's logic) against lib/ncproto playing the host.

CC      ?= cc
CFLAGS  ?= -std=c99 -O1 -g
CFLAGS  += -Wall -Wextra -Werror -fsanitize=address,undefined -fno-omit-frame-pointer
LDFLAGS += -fsanitize=address,undefined

BUILD := build
TESTS := $(BUILD)/test_transcript $(BUILD)/test_transcript_cap64 \
         $(BUILD)/test_echo $(BUILD)/test_echo_selftest $(BUILD)/test_mailbox

NCPROTO := ../../../lib/ncproto

.PHONY: test clean
test: $(TESTS)
	@set -e; for t in $(TESTS); do ./$$t; done
	@echo "apps/claude tests: all passed"

$(BUILD):
	@mkdir -p $@

$(BUILD)/test_transcript: test_transcript.c ../transcript.c ../transcript.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_transcript.c ../transcript.c $(LDFLAGS)

$(BUILD)/test_transcript_cap64: test_transcript.c ../transcript.c ../transcript.h | $(BUILD)
	$(CC) $(CFLAGS) -DNC_TRANSCRIPT_CAP=64u -o $@ test_transcript.c ../transcript.c $(LDFLAGS)

$(BUILD)/test_echo: test_echo.c ../transport_echo.c ../transport.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_echo.c ../transport_echo.c $(LDFLAGS)

$(BUILD)/test_echo_selftest: test_echo.c ../transport_echo.c ../transport.h | $(BUILD)
	$(CC) $(CFLAGS) -DNC_SELFTEST=1 -o $@ test_echo.c ../transport_echo.c $(LDFLAGS)

$(BUILD)/test_mailbox: test_mailbox.c ../mailbox.c ../mailbox.h ../transport.h $(NCPROTO)/ncproto.c $(NCPROTO)/ncproto.h | $(BUILD)
	$(CC) $(CFLAGS) -I$(NCPROTO) -o $@ test_mailbox.c ../mailbox.c $(NCPROTO)/ncproto.c $(LDFLAGS)

clean:
	rm -rf $(BUILD)
