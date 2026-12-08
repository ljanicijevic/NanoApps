# lib/ncproto: NanoClaude protocol core.
#
#   make test          C unit tests, doc/header constant check, shared library,
#                      and device-check when arm-none-eabi-gcc is installed
#   make shared        build/libncproto.so (Linux) or build/libncproto.dylib (macOS)
#   make device-check  compile ncproto.c with the device toolchain and flags
#   make clean

HERE   := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
REPO   := $(abspath $(HERE)/../..)
BUILD  := $(HERE)/build

CC      ?= cc
PYTHON  ?= python3
STRICT  := -std=c99 -Wall -Wextra -Werror -pedantic
CFLAGS  ?= -O2 -g
HOST_CFLAGS := $(STRICT) $(CFLAGS)

UNAME_S := $(shell uname -s)
ifeq ($(UNAME_S),Darwin)
  SHLIB := $(BUILD)/libncproto.dylib
  SHFLAGS := -dynamiclib -install_name @rpath/libncproto.dylib
else
  SHLIB := $(BUILD)/libncproto.so
  SHFLAGS := -shared
endif

ARM_CC := arm-none-eabi-gcc
ARM_NM := arm-none-eabi-nm
HAVE_ARM := $(shell command -v $(ARM_CC) 2>/dev/null)
# Only these may stay undefined in the device object.
ALLOWED_UNDEF := memcpy memset memcmp

SRC  := $(HERE)/ncproto.c
HDR  := $(HERE)/ncproto.h
TEST := $(HERE)/tests/test_ncproto.c

.PHONY: test unit doc-check shared device-check device-check-skipped clean

test: unit doc-check shared $(if $(HAVE_ARM),device-check,device-check-skipped)

$(BUILD):
	@mkdir -p $(BUILD)

$(BUILD)/test_ncproto: $(SRC) $(HDR) $(TEST) | $(BUILD)
	$(CC) $(HOST_CFLAGS) -I$(HERE) -o $@ $(SRC) $(TEST)

unit: $(BUILD)/test_ncproto
	$(BUILD)/test_ncproto

doc-check:
	$(PYTHON) $(HERE)/tests/check_doc.py $(HDR) $(REPO)/docs/protocol.md
	$(PYTHON) $(HERE)/tests/test_check_doc.py

shared: $(SHLIB)

$(SHLIB): $(SRC) $(HDR) | $(BUILD)
	$(CC) $(HOST_CFLAGS) -fPIC $(SHFLAGS) -o $@ $(SRC)

device-check: | $(BUILD)
	@flags="$$($(MAKE) -s --no-print-directory -f $(HERE)/device_flags.mk print-device-cflags)"; \
	 test -n "$$flags" || { echo "device-check: could not read flags from sdk/hb_app.mk"; exit 1; }; \
	 echo "$(ARM_CC) $$flags -std=c99 -pedantic -Werror -c ncproto.c"; \
	 $(ARM_CC) $$flags -std=c99 -pedantic -Werror -c -o $(BUILD)/ncproto.arm.o $(SRC) || exit 1
	@undef="$$($(ARM_NM) -u $(BUILD)/ncproto.arm.o | awk '{print $$NF}' | sort -u | tr '\n' ' ')"; \
	 echo "device-check: undefined symbols: $${undef:-none}"; \
	 for sym in $$undef; do \
	   case " $(ALLOWED_UNDEF) " in *" $$sym "*) ;; \
	     *) echo "device-check: FAIL: unexpected undefined symbol $$sym"; exit 1;; esac; \
	 done; \
	 echo "device-check: OK"

device-check-skipped:
	@echo "device-check: SKIPPED ($(ARM_CC) not found)"

clean:
	rm -rf $(BUILD)
