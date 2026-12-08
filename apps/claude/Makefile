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

# Rebuild when the options change, not only when a source does. The decision
# is made here, at parse time, by comparing the options with the ones recorded
# in a stamp by the last successful build; file timestamps play no part (macOS
# make 3.81 compares them in whole seconds, so a stamp written in the same
# second as the last link would look up to date). The stamp is written only
# after the image is built, so a failed build forces a relink next time too.
NC_CONFIG := NC_TRANSPORT=$(NC_TRANSPORT) NC_SELFTEST=$(NC_SELFTEST)
NC_STAMP  := $(BUILD)/nc_config.stamp
NC_PREV   := $(shell cat $(NC_STAMP) 2>/dev/null)
ifneq ($(NC_PREV),$(NC_CONFIG))
$(BUILD)/$(APP_NAME).reloc.elf: nc_force
endif
all: $(NC_STAMP)
$(NC_STAMP): $(APP_OUT)
	@echo "$(NC_CONFIG)" > $@
.PHONY: nc_force
nc_force:
