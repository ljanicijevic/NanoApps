APP_NAME := claude

# Build options (pass on the command line or in the environment, e.g.
# `NC_SELFTEST=1 ./start build claude`):
#   NC_TRANSPORT=echo  which transport_<name>.c to link (default echo)
#   NC_SELFTEST=1      echo transport injects a prompt ~2 s after launch and
#                      screenshots the reply (device check, no typing needed)
NC_TRANSPORT ?= echo
NC_SELFTEST  ?= 0

SRCS     := claude.c transcript.c transport_$(NC_TRANSPORT).c
LV_SURFACE := 1

EXTRA_CFLAGS += -DNC_TRANSPORT_IMPL=nc_transport_$(NC_TRANSPORT)
ifeq ($(NC_SELFTEST),1)
  EXTRA_CFLAGS += -DNC_SELFTEST=1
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
NC_CONFIG := v2 NC_TRANSPORT=$(NC_TRANSPORT) NC_SELFTEST=$(NC_SELFTEST)
NC_STAMP  := $(BUILD)/nc_variant_v2.stamp
NC_PREV   := $(shell cat $(NC_STAMP) 2>/dev/null)
ifneq ($(NC_PREV),$(NC_CONFIG))
NC_DROPPED := $(shell rm -f $(NC_STAMP) $(BUILD)/nc_config.stamp)
$(BUILD)/$(APP_NAME).reloc.elf: nc_force
endif
all: $(NC_STAMP)
$(NC_STAMP): $(APP_OUT)
	@echo "$(NC_CONFIG)" > $@.tmp && mv $@.tmp $@
.PHONY: nc_force
nc_force:
