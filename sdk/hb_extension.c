/*
 * hb_extension.c — find a resident extension's state through the resident
 * (see hb_extension.h).
 */
#include "hb_shared.h"
#include "hb_extension.h"

void *hb_extension_find(uint32_t id)
{
    if (!id || !hb_shared || hb_shared->magic != HB_SHARED_MAGIC)
        return 0;
    if (hb_shared->ext.magic != HB_EXTENSION_SLOT_MAGIC || !hb_shared->ext.find)
        return 0;
    return hb_shared->ext.find(id);
}
