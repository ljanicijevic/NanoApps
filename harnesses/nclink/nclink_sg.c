/* nclink_sg — persistent C6/98 RAM link helper for tools/nclink_bench.py (macOS).
 *
 * Derived from tools/macos/ipod_sg_raw.c (same IOKit path: Apple's
 * SCSITaskDeviceInterface on com_apple_driver_iPodSBCNub). The difference is
 * that it opens the iPod once and serves many commands over stdin/stdout, so a
 * measurement sees the link and not process start-up, and that it can write
 * while the iPod is ejected (ipod_sg_raw's `auto` mode is read-only).
 *
 * Writes are guarded HERE as well as in the Python bench: every write names the
 * mailbox page 0, its magic and its nonce, and the helper re-reads page 0 right
 * before the write and refuses on any mismatch. It writes only page 0 + 512.
 * There is no unguarded write command. There is no execute command.
 *
 * Usage: nclink_sg DEV        DEV = auto (exactly one iPod nub) or /dev/diskN
 * Commands, one per line on stdin:
 *   R <addr>                          -> "OK <us>\n" + 512 bytes | "ERR ...\n"
 *   W <addr> <page0> <magic> <nonce>  followed by 512 raw bytes
 *                                     -> "OK <guard_us> <write_us>\n"
 *                                      | "REFUSED <why>\n" | "ERR ...\n"
 *   Q                                 -> exit
 * All numbers are hex without 0x. Addresses are 512-byte aligned.
 */
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/scsi/SCSITaskLib.h>
#include <mach/mach_time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

#define SECTOR 512u
#define RAM_LO 0x08000000u
#define RAM_HI 0x0C000000u   /* 64 MiB SDRAM; the heap reaches past 0x0A000000 */

static SCSITaskDeviceInterface **dev;
static SCSITaskInterface **task;
static IOCFPlugInInterface **plug;
static UInt8 *buf;
static mach_timebase_info_data_t tb;

static uint64_t now_us(void)
{
    return mach_absolute_time() * tb.numer / tb.denom / 1000u;
}

static uint64_t usb_parent(io_registry_entry_t entry)
{
    io_registry_entry_t current = entry, parent;
    IOObjectRetain(current);
    while (current) {
        if (IOObjectConformsTo(current, "IOUSBHostDevice") ||
            IOObjectConformsTo(current, "IOUSBDevice")) {
            uint64_t id = 0; IORegistryEntryGetRegistryEntryID(current, &id);
            IOObjectRelease(current); return id;
        }
        IOReturn rc = IORegistryEntryGetParentEntry(current, kIOServicePlane, &parent);
        IOObjectRelease(current);
        if (rc) break;
        current = parent;
    }
    return 0;
}

static int open_ipod(const char *disk)
{
    io_iterator_t it;
    if (IOServiceGetMatchingServices(kIOMainPortDefault,
            IOServiceMatching("com_apple_driver_iPodSBCNub"), &it))
        return -1;
    int auto_sel = strcmp(disk, "auto") == 0;
    const char *bsd = strrchr(disk, '/'); bsd = bsd ? bsd + 1 : disk;
    io_service_t media = auto_sel ? 0 : IOServiceGetMatchingService(kIOMainPortDefault,
        IOBSDNameMatching(kIOMainPortDefault, 0, bsd));
    uint64_t usb = media ? usb_parent(media) : 0;
    if (media) IOObjectRelease(media);
    io_service_t c, svc = 0;
    int n = 0;
    while ((c = IOIteratorNext(it))) {
        if (auto_sel || (usb && usb_parent(c) == usb)) {
            n++;
            if (svc) IOObjectRelease(svc);
            svc = c;
        } else IOObjectRelease(c);
    }
    IOObjectRelease(it);
    if (n != 1) {
        if (svc) IOObjectRelease(svc);
        fprintf(stderr, "nclink_sg: expected one iPod nub, found %d\n", n);
        return -1;
    }
    SInt32 score;
    IOReturn kr = IOCreatePlugInInterfaceForService(svc, kIOSCSITaskDeviceUserClientTypeID,
                                                    kIOCFPlugInInterfaceID, &plug, &score);
    IOObjectRelease(svc);
    if (kr || !plug) { fprintf(stderr, "nclink_sg: plug-in 0x%08x\n", kr); return -1; }
    HRESULT hr = (*plug)->QueryInterface(plug, CFUUIDGetUUIDBytes(kIOSCSITaskDeviceInterfaceID),
                                         (LPVOID *)&dev);
    if (hr || !dev) { fprintf(stderr, "nclink_sg: QueryInterface\n"); return -1; }
    kr = (*dev)->ObtainExclusiveAccess(dev);
    if (kr) { fprintf(stderr, "nclink_sg: ObtainExclusiveAccess 0x%08x (volume mounted?)\n", kr); return -1; }
    task = (*dev)->CreateSCSITask(dev);
    if (!task) { fprintf(stderr, "nclink_sg: CreateSCSITask\n"); return -1; }
    return 0;
}

/* sub = 1 write, 2 read. Returns 0 on success. */
static int c698(UInt8 sub, uint32_t addr, int write)
{
    UInt8 cdb[10] = {0xc6, 0x98, sub, (UInt8)(addr >> 24), (UInt8)(addr >> 16),
                     (UInt8)(addr >> 8), (UInt8)addr, 0, 0, 0};
    if ((*task)->ResetForNewTask(task)) return -1;
    if ((*task)->SetCommandDescriptorBlock(task, cdb, sizeof cdb)) return -1;
    SCSITaskSGElement sg = { (mach_vm_address_t)buf, SECTOR };
    if ((*task)->SetScatterGatherEntries(task, &sg, 1, SECTOR,
            write ? kSCSIDataTransfer_FromInitiatorToTarget
                  : kSCSIDataTransfer_FromTargetToInitiator)) return -1;
    (*task)->SetTimeoutDuration(task, 5000);
    SCSI_Sense_Data sense; memset(&sense, 0, sizeof sense);
    SCSITaskStatus status = 0xff; UInt64 realized = 0;
    IOReturn kr = (*task)->ExecuteTaskSync(task, &sense, &status, &realized);
    if (kr || status != kSCSITaskStatus_GOOD || realized != SECTOR) {
        fprintf(stderr, "nclink_sg: sub=%u addr=%08x kr=0x%08x status=0x%02x realized=%llu\n",
                sub, addr, kr, status, realized);
        return -1;
    }
    return 0;
}

static int read_exact(void *p, size_t n)
{
    return fread(p, 1, n, stdin) == n ? 0 : -1;
}

static int aligned_ram(uint32_t a)
{
    return (a & (SECTOR - 1u)) == 0 && a >= RAM_LO && a <= RAM_HI - 2u * SECTOR;
}

int main(int argc, char **argv)
{
    if (argc != 2) { fprintf(stderr, "usage: nclink_sg auto|/dev/diskN\n"); return 1; }
    mach_timebase_info(&tb);
    buf = valloc(SECTOR);
    if (!buf || open_ipod(argv[1])) return 2;
    printf("READY\n"); fflush(stdout);

    char line[256];
    UInt8 payload[SECTOR];
    while (fgets(line, sizeof line, stdin)) {
        unsigned addr = 0, page0 = 0, magic = 0, nonce = 0;
        if (line[0] == 'Q') break;
        if (line[0] == 'R' && sscanf(line + 1, "%x", &addr) == 1) {
            if (!aligned_ram(addr)) { printf("ERR range\n"); fflush(stdout); continue; }
            uint64_t t0 = now_us();
            if (c698(2, addr, 0)) { printf("ERR scsi\n"); fflush(stdout); continue; }
            printf("OK %llu\n", (unsigned long long)(now_us() - t0));
            fwrite(buf, 1, SECTOR, stdout); fflush(stdout);
        } else if (line[0] == 'W' &&
                   sscanf(line + 1, "%x %x %x %x", &addr, &page0, &magic, &nonce) == 4) {
            if (read_exact(payload, SECTOR)) break;
            if (!aligned_ram(page0) || addr != page0 + SECTOR) {
                printf("REFUSED address\n"); fflush(stdout); continue;
            }
            uint64_t t0 = now_us();
            if (c698(2, page0, 0)) { printf("ERR scsi\n"); fflush(stdout); continue; }
            uint32_t m, n;
            memcpy(&m, buf, 4); memcpy(&n, buf + 4, 4);   /* little-endian device words */
            if (m != magic || n != nonce) {
                printf("REFUSED guard %08x %08x\n", m, n); fflush(stdout); continue;
            }
            uint64_t t1 = now_us();
            memcpy(buf, payload, SECTOR);
            if (c698(1, addr, 1)) { printf("ERR scsi\n"); fflush(stdout); continue; }
            printf("OK %llu %llu\n", (unsigned long long)(t1 - t0),
                   (unsigned long long)(now_us() - t1));
            fflush(stdout);
        } else {
            printf("ERR syntax\n"); fflush(stdout);
        }
    }
    (*task)->Release(task);
    (*dev)->ReleaseExclusiveAccess(dev);
    (*dev)->Release(dev);
    IODestroyPlugInInterface(plug);
    return 0;
}
