APP_NAME := claude

# Build options (pass on the command line or in the environment, e.g.
# `NC_TRANSPORT=echo NC_SELFTEST=1 ./start build claude`):
#   NC_TRANSPORT=usb   which transport_<name>.c to link: usb (default, the USB
#                      mailbox, links lib/ncproto) or echo (no link at all)
#   NC_SELFTEST=1      echo transport only: injects a prompt ~2 s after launch
#                      and screenshots the reply (device check, no typing).
#                      With NC_TRANSPORT=usb it is a build error: the USB
#                      transport's equivalent is the host's DEBUG_INJECT.
#   NC_CACHE_SYNC=0    usb only: no data-cache maintenance on the mailbox
#                      (default 1: clean + invalidate, docs/protocol.md 7)
NC_TRANSPORT  ?= usb
NC_SELFTEST   ?= 0
NC_CACHE_SYNC ?= 1

ifeq ($(filter $(NC_TRANSPORT),usb echo),)
  $(error NC_TRANSPORT must be usb or echo, not "$(NC_TRANSPORT)")
endif
ifeq ($(filter $(NC_SELFTEST),0 1),)
  $(error NC_SELFTEST must be 0 or 1, not "$(NC_SELFTEST)")
endif
ifeq ($(filter $(NC_CACHE_SYNC),0 1),)
  $(error NC_CACHE_SYNC must be 0 or 1, not "$(NC_CACHE_SYNC)")
endif
ifeq ($(NC_TRANSPORT)$(NC_SELFTEST),usb1)
  $(error NC_SELFTEST=1 is an echo-transport self-test; build it with NC_TRANSPORT=echo NC_SELFTEST=1)
endif

NCPROTO_DIR := ../../lib/ncproto

SRCS     := claude.c transcript.c transport_$(NC_TRANSPORT).c
LV_SURFACE := 1

EXTRA_CFLAGS += -DNC_TRANSPORT_IMPL=nc_transport_$(NC_TRANSPORT)
ifeq ($(NC_SELFTEST),1)
  EXTRA_CFLAGS += -DNC_SELFTEST=1
endif
ifeq ($(NC_TRANSPORT),usb)
  # The protocol library is compiled in from lib/ncproto, never copied.
  SRCS += mailbox.c $(NCPROTO_DIR)/ncproto.c
  EXTRA_CFLAGS += -I$(NCPROTO_DIR) -DNC_CACHE_SYNC=$(NC_CACHE_SYNC)
endif

include ../../sdk/hb_app.mk

# Which options were the files in build/ made with? A stamp answers that, and
# the rules below keep one invariant: the stamp exists only while
# claude.reloc.elf and claude.hbapp are both known to be built with the
# options it names.
#
# - At parse time the requested options are compared with the stamp's
#   contents (not its timestamp: make 3.81 compares those in whole seconds).
# - If they differ, or there is no stamp, the stamp is deleted right then,
#   before any rule runs, and the link is forced. A build that then stops at
#   any point (compile error, Ctrl-C, the packer failing) leaves no stamp, so
#   the next build of either variant relinks and repacks.
# - The stamp is written last, only after claude.hbapp has been packed from
#   the link made with these options.
# - If the options match the stamp, the existing reloc.elf is of this variant;
#   a source change may relink it, but only ever with these same options.
# - The stamp's name and contents carry a format version, so a build/ left by
#   an older version of this Makefile (whose stamp could be wrong) relinks.
#
# On an option change both the link and the pack are forced: a pack that
# make judges up to date by timestamp (an image newer than the new link, for
# example) must not survive a variant switch.
NC_CONFIG := v3 NC_TRANSPORT=$(NC_TRANSPORT) NC_SELFTEST=$(NC_SELFTEST) NC_CACHE_SYNC=$(NC_CACHE_SYNC)
NC_STAMP  := $(BUILD)/nc_variant_v3.stamp
NC_PREV   := $(shell cat $(NC_STAMP) 2>/dev/null)
ifneq ($(NC_PREV),$(NC_CONFIG))
NC_DROPPED := $(shell rm -f $(NC_STAMP) $(BUILD)/nc_variant_v2.stamp $(BUILD)/nc_config.stamp)
$(BUILD)/$(APP_NAME).reloc.elf $(APP_OUT): nc_force
endif
# hb_app.mk tracks only the app directory's own headers.
$(BUILD)/$(APP_NAME).reloc.elf: $(NCPROTO_DIR)/ncproto.h
all: $(NC_STAMP)
$(NC_STAMP): $(APP_OUT)
	@echo "$(NC_CONFIG)" > $@.tmp && mv $@.tmp $@
.PHONY: nc_force
nc_force:
