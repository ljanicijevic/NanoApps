APP_NAME   := ext_counter
SRCS       := ext_counter.c
LV_SURFACE := 1

# counter.h, the state layout, is shared with the extension.
COUNTER_DIR  := ../../system/extensions/counter
EXTRA_CFLAGS += -I$(COUNTER_DIR)

include ../../sdk/hb_app.mk

$(BUILD)/$(APP_NAME).reloc.elf: $(COUNTER_DIR)/counter.h
