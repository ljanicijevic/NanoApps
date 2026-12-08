# Prints the CFLAGS a relocatable device app gets from sdk/hb_app.mk, so
# `make device-check` compiles ncproto.c with exactly the device flags.
# Used only by lib/ncproto/Makefile; builds nothing itself.
APP_NAME := ncproto
SRCS     :=
RELOC    := 1
include $(dir $(lastword $(MAKEFILE_LIST)))../../sdk/hb_app.mk

.PHONY: print-device-cflags
print-device-cflags:
	@echo $(CFLAGS)
