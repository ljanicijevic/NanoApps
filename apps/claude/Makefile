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

# Rebuild when the options change, not only when a source does: the options
# are recorded in a stamp that is rewritten only when they differ.
NC_CONFIG := NC_TRANSPORT=$(NC_TRANSPORT) NC_SELFTEST=$(NC_SELFTEST)
NC_STAMP  := $(BUILD)/nc_config.stamp
$(BUILD)/$(APP_NAME).reloc.elf: $(NC_STAMP)
$(NC_STAMP): nc_force | $(BUILD)
	@[ "$$(cat $@ 2>/dev/null)" = "$(NC_CONFIG)" ] || echo "$(NC_CONFIG)" > $@
.PHONY: nc_force
nc_force:
