# counter — the example resident extension (sdk/hb_extension.h). It counts the
# resident's calls to it; apps/ext_counter shows the count.
#
# To start your own extension, copy this folder anywhere and set NANOAPPS to the
# NanoApps checkout, here or on the command line:
#     make NANOAPPS=/path/to/NanoApps
# The install-ready file is build/Extensions/$(APP_NAME).hbapp, and
#     ./start extension install /path/to/your/extension
# builds it and copies it to /Library/Extensions/ on the iPod.
APP_NAME  := counter
SRCS      := counter.c
EXTENSION := 1

NANOAPPS  ?= ../../..

# Link only the SDK files the extension calls: the shared-block pointer and the
# trace forwarder. Everything an extension links stays in the resident's heap
# for the rest of the boot.
SDK_SRCS_ONLY := $(NANOAPPS)/sdk/hb_shared.c $(NANOAPPS)/sdk/hb_trace.c

include $(NANOAPPS)/sdk/hb_app.mk
