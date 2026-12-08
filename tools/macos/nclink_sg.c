/* nclink_sg — persistent C6/98 RAM link helper for tools/nclink_bench.py (macOS).
 *
 * Derived from tools/macos/ipod_sg_raw.c (same IOKit path: Apple's
 * SCSITaskDeviceInterface on com_apple_driver_iPodSBCNub). The difference is
 * that it opens the iPod once and serves many commands over stdin/stdout, so a
 * measurement sees the link and not process start-up, and that it can write
 * while the iPod is ejected (ipod_sg_raw's `auto` mode is read-only).
 *
 * What the helper itself enforces on a write (independent of its caller):
 *   - the target is page0 + 512, and page0 is 512-aligned inside SDRAM;
 *   - right before the write it reads page0 and requires word 0 == 'NCLK'
 *     (0x4B4C434E) and word 2 == version 2, both hard-coded here, and word 1
 *     == the caller's nonce, which must be non-zero.
 * So it writes only the sector after a sector that currently carries the
 * NCLink header (magic, version 2, that nonce). It does not check liveness
 * (the heartbeat) or publication (the trace ring): a stale header left in
 * memory would pass here. tools/nclink_bench.py (Mailbox) checks both before
 * it sends the command.
 *
 * Input hygiene: every command must be one complete newline-terminated line
 * of at most 255 bytes; numbers are 1 to 8 hex digits with no sign or 0x;
 * nothing may follow the arguments. A bad line ends the helper (exit 3), so
 * the 512 data bytes of a write can never be read as commands. There is no
 * execute command and no other write command.
 *
 * Usage: nclink_sg DEV        DEV = auto (exactly one iPod nub) or /dev/diskN
 * Commands, one per line on stdin:
 *   R <addr>             -> "OK <us>\n" + 512 bytes | "ERR ...\n"
 *   W <page0> <nonce>    followed by 512 raw bytes, written to page0 + 512
 *                        -> "OK <guard_us> <write_us>\n"
 *                         | "REFUSED <why>\n" | "ERR ...\n"
 *   Q                    -> exit
 * Addresses are 512-byte aligned.
 *
 * Built with -DNCLINK_SG_TEST, the IOKit part is replaced by a simulated RAM
 * window and a seeding command, so tools/test_nclink_sg.py can test the
 * parser and the write guard on any host without an iPod.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <ctype.h>

#define SECTOR 512u
#define RAM_LO 0x08000000u
#define RAM_HI 0x0C000000u   /* 64 MiB SDRAM; the heap reaches past 0x0A000000 */
#define NCLK_MAGIC   0x4B4C434Eu   /* apps/nclink/nclink.c */
#define NCLK_VERSION 2u

static unsigned char *buf;      /* one sector: the SCSI data buffer */

#ifndef NCLINK_SG_TEST
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/scsi/SCSITaskLib.h>
#include <mach/mach_time.h>

static SCSITaskDeviceInterface **dev;
static SCSITaskInterface **task;
static IOCFPlugInInterface **plug;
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

static int backend_init(const char *dev_arg)
{
    mach_timebase_info(&tb);
    return open_ipod(dev_arg);
}

static void backend_close(void)
{
    (*task)->Release(task);
    (*dev)->ReleaseExclusiveAccess(dev);
    (*dev)->Release(dev);
    IODestroyPlugInInterface(plug);
}

#else  /* NCLINK_SG_TEST: simulated RAM, no IOKit */

#define SIM_BASE 0x0A500000u
#define SIM_SIZE 0x00200000u     /* 2 MiB window; the rest of SDRAM reads as 0 */
static unsigned char *sim;

static uint64_t now_us(void) { return 0; }

/* Reads outside the window return zeros. Every write is logged to stderr as
 * "WRITE <addr>"; a write outside the window aborts the test binary. */
static int c698(unsigned char sub, uint32_t addr, int write)
{
    int inside = addr >= SIM_BASE && addr - SIM_BASE <= SIM_SIZE - SECTOR;
    if (write) {
        fprintf(stderr, "WRITE %08x\n", addr);
        if (sub != 1 || !inside) abort();
        memcpy(sim + (addr - SIM_BASE), buf, SECTOR);
    } else if (inside) {
        memcpy(buf, sim + (addr - SIM_BASE), SECTOR);
    } else {
        memset(buf, 0, SECTOR);
    }
    return 0;
}

static int backend_init(const char *dev_arg)
{
    (void)dev_arg;
    sim = calloc(1, SIM_SIZE);
    return sim ? 0 : -1;
}

static void backend_close(void) { free(sim); }
#endif

static int read_exact(void *p, size_t n)
{
    return fread(p, 1, n, stdin) == n ? 0 : -1;
}

static int aligned_ram(uint32_t a)
{
    return (a & (SECTOR - 1u)) == 0 && a >= RAM_LO && a <= RAM_HI - 2u * SECTOR;
}

/* One argument: spaces, then 1..8 hex digits, ending at a space or newline. */
static int hex_arg(const char **pp, uint32_t *out)
{
    const char *p = *pp;
    if (*p != ' ') return -1;
    while (*p == ' ') p++;
    const char *start = p;
    while (isxdigit((unsigned char)*p)) p++;
    size_t n = (size_t)(p - start);
    if (n < 1 || n > 8 || (*p != ' ' && *p != '\n')) return -1;
    *out = (uint32_t)strtoul(start, NULL, 16);
    *pp = p;
    return 0;
}

static int line_end(const char *p)
{
    while (*p == ' ') p++;
    return *p == '\n' && p[1] == '\0';
}

/* Parse "<cmd>[ <hex>]*\n" with exactly `nargs` arguments. */
static int parse(const char *line, int nargs, uint32_t *a, uint32_t *b)
{
    const char *p = line + 1;
    if (nargs >= 1 && hex_arg(&p, a)) return -1;
    if (nargs >= 2 && hex_arg(&p, b)) return -1;
    return line_end(p) ? 0 : -1;
}

static int bad_line(const char *why)
{
    printf("ERR %s; exiting\n", why);
    fflush(stdout);
    return 3;
}

int main(int argc, char **argv)
{
    if (argc != 2) { fprintf(stderr, "usage: nclink_sg auto|/dev/diskN\n"); return 1; }
    buf = malloc(SECTOR);
    if (!buf || backend_init(argv[1])) return 2;
    printf("READY\n"); fflush(stdout);

    char line[256];
    unsigned char payload[SECTOR];
    int rc = 0;
    while (fgets(line, sizeof line, stdin)) {
        uint32_t addr = 0, page0 = 0, nonce = 0;
        /* A line without its newline is too long, truncated or embeds a NUL:
         * stop rather than guess where the next command starts. */
        size_t len = strlen(line);
        if (len == 0 || line[len - 1] != '\n') { rc = bad_line("incomplete command line"); break; }
        if (line[0] == 'Q' && parse(line, 0, 0, 0) == 0) break;
        if (line[0] == 'R') {
            if (parse(line, 1, &addr, 0)) { rc = bad_line("malformed read"); break; }
            if (!aligned_ram(addr)) { printf("ERR range\n"); fflush(stdout); continue; }
            uint64_t t0 = now_us();
            if (c698(2, addr, 0)) { printf("ERR scsi\n"); fflush(stdout); continue; }
            printf("OK %llu\n", (unsigned long long)(now_us() - t0));
            fwrite(buf, 1, SECTOR, stdout); fflush(stdout);
        } else if (line[0] == 'W') {
            /* Its 512 data bytes follow; never parse them as commands. */
            if (parse(line, 2, &page0, &nonce)) { rc = bad_line("malformed write"); break; }
            if (read_exact(payload, SECTOR)) { rc = 3; break; }
            if (!aligned_ram(page0)) { printf("REFUSED address\n"); fflush(stdout); continue; }
            if (!nonce) { printf("REFUSED nonce\n"); fflush(stdout); continue; }
            addr = page0 + SECTOR;
            uint64_t t0 = now_us();
            if (c698(2, page0, 0)) { printf("ERR scsi\n"); fflush(stdout); continue; }
            uint32_t w[3];
            memcpy(w, buf, sizeof w);              /* little-endian device words */
            if (w[0] != NCLK_MAGIC || w[1] != nonce || w[2] != NCLK_VERSION) {
                printf("REFUSED guard %08x %08x %08x\n", w[0], w[1], w[2]); fflush(stdout); continue;
            }
            uint64_t t1 = now_us();
            memcpy(buf, payload, SECTOR);
            if (c698(1, addr, 1)) { printf("ERR scsi\n"); fflush(stdout); continue; }
            printf("OK %llu %llu\n", (unsigned long long)(t1 - t0),
                   (unsigned long long)(now_us() - t1));
            fflush(stdout);
#ifdef NCLINK_SG_TEST
        } else if (line[0] == 'S') {
            /* Test only: seed one sector of simulated RAM. */
            if (parse(line, 1, &addr, 0) || read_exact(payload, SECTOR) ||
                addr < SIM_BASE || addr - SIM_BASE > SIM_SIZE - SECTOR) {
                rc = bad_line("malformed seed"); break;
            }
            memcpy(sim + (addr - SIM_BASE), payload, SECTOR);
            printf("OK\n"); fflush(stdout);
#endif
        } else {
            rc = bad_line("unknown command");
            break;
        }
    }
    backend_close();
    free(buf);
    return rc;
}
