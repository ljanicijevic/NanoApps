/* ncmb_sg — persistent, guarded C6/98 RAM link for the NanoClaude daemon (macOS).
 *
 * Used by host/nanoclaude/transport.py (UsbTransport). Derived from the link
 * spike's tools/macos/nclink_sg.c (same IOKit path: Apple's
 * SCSITaskDeviceInterface on com_apple_driver_iPodSBCNub, opened once and
 * kept open), but its write guard is the NanoClaude mailbox guard of
 * docs/protocol.md section 9.2, enforced here whatever the caller sends:
 *
 *   - Writes go only to pages 1 to 7 of the one mailbox bound with `M`
 *     (512-aligned page 0 inside SDRAM, non-zero nonce). There is no other
 *     write command and no execute command.
 *   - Immediately before every write the helper reads page 0 itself and
 *     requires magic 'NCMB' (0x424D434E), version 1, 8 pages and the bound
 *     nonce. A mismatch latches: every later write is refused until a new `M`.
 *   - Liveness: the helper records the device heartbeat (page 0 word 3) from
 *     every page 0 read it makes for the bound mailbox (its guard reads and
 *     any `R` of page 0), with two times per read: `issue`, taken just before
 *     the SCSI read is issued, and `done`, taken just after it completes. For
 *     two consecutive such reads A then B whose heartbeats differ, the change
 *     counts only if done(B) - issue(A) <= 200 ms, and it is dated at
 *     issue(A): the device committed a frame no earlier than that. A write is
 *     allowed only if now - (date of the last counted change) <= 200 ms
 *     (NCP_WRITE_LIVE_MS), with "now" read immediately before the write is
 *     issued. A read that stalls (the SCSI timeout is 5 s) can therefore
 *     never move the proven time forward. This is the rule of
 *     ncproto.LivenessGuard, made conservative about read duration and
 *     re-implemented here so that a bug or a bypass above the helper still
 *     cannot write to a dead mailbox.
 *   - Any SCSI error ends the helper (exit 4). It never reopens the device:
 *     a reconnect would invalidate the mailbox address, so the daemon must
 *     start a new helper and rediscover.
 *
 * Input hygiene (as nclink_sg): every command is one newline-terminated line
 * of at most 255 bytes; numbers are 1 to 8 hex digits, no sign or 0x;
 * nothing may follow the arguments. A bad line ends the helper (exit 3), so
 * the 512 data bytes of a write are never parsed as commands.
 *
 * Usage: ncmb_sg DEV        DEV = auto (exactly one iPod nub) or /dev/diskN
 * Commands, one per line on stdin:
 *   R <addr>            -> "OK\n" + 512 bytes | "ERR ...\n"
 *   M <page0> <nonce>   bind the mailbox (resets liveness and the latch)
 *                       -> "OK\n" | "REFUSED address|nonce\n"
 *   W <k>               followed by 512 raw bytes, written to page0 + 512*k,
 *                       1 <= k <= 7
 *                       -> "OK\n"
 *                        | "REFUSED unbound|page|magic|version|nonce|stale ...\n"
 *                        | "REFUSED latched magic|version|nonce\n"
 *                        | "ERR ...\n"
 *   Q                   -> exit 0
 *
 * Built with -DNCMB_SG_TEST, IOKit is replaced by a sparse simulated RAM
 * (sectors seeded with `S <addr>` + 512 bytes; unseeded sectors read as zero
 * and a write to one aborts), `T <ms>` moves the helper's clock forward, and
 * `D <ms>` makes the next simulated SCSI read take that long (a stall).
 * With NCMB_SG_TRACE=1 in the environment every write is logged to stderr as
 * "WRITE <addr>". host/tests/test_transport_helper.py tests the parser and
 * the guard on that build; no iPod is touched.
 */
#ifndef __APPLE__
#define _POSIX_C_SOURCE 200809L   /* clock_gettime on Linux (CI test build) */
#endif
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <ctype.h>
#include <time.h>

#define SECTOR 512u
#define PAGES 8u
#define RAM_LO 0x08000000u
#define RAM_HI 0x0C000000u        /* 64 MiB SDRAM */
#define NCMB_MAGIC 0x424D434Eu    /* NCP_DEV_MAGIC, bytes "NCMB" */
#define NCMB_VERSION 1u           /* NCP_PROTO_VERSION */
#define LIVE_US 200000u           /* NCP_WRITE_LIVE_MS */

static unsigned char *buf;        /* one sector: the SCSI data buffer */
static uint64_t clock_offset_us;  /* test build only moves this */

static uint64_t now_us(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000u + (uint64_t)ts.tv_nsec / 1000u + clock_offset_us;
}

#ifndef NCMB_SG_TEST
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/scsi/SCSITaskLib.h>

static SCSITaskDeviceInterface **dev;
static SCSITaskInterface **task;
static IOCFPlugInInterface **plug;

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
        fprintf(stderr, "ncmb_sg: expected one iPod nub, found %d\n", n);
        return -1;
    }
    SInt32 score;
    IOReturn kr = IOCreatePlugInInterfaceForService(svc, kIOSCSITaskDeviceUserClientTypeID,
                                                    kIOCFPlugInInterfaceID, &plug, &score);
    IOObjectRelease(svc);
    if (kr || !plug) { fprintf(stderr, "ncmb_sg: plug-in 0x%08x\n", kr); return -1; }
    HRESULT hr = (*plug)->QueryInterface(plug, CFUUIDGetUUIDBytes(kIOSCSITaskDeviceInterfaceID),
                                         (LPVOID *)&dev);
    if (hr || !dev) { fprintf(stderr, "ncmb_sg: QueryInterface\n"); return -1; }
    kr = (*dev)->ObtainExclusiveAccess(dev);
    if (kr) { fprintf(stderr, "ncmb_sg: ObtainExclusiveAccess 0x%08x (volume mounted?)\n", kr); return -1; }
    task = (*dev)->CreateSCSITask(dev);
    if (!task) { fprintf(stderr, "ncmb_sg: CreateSCSITask\n"); return -1; }
    return 0;
}

/* sub = 1 write, 2 read; one sector through buf. Returns 0 on success. */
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
        fprintf(stderr, "ncmb_sg: sub=%u addr=%08x kr=0x%08x status=0x%02x realized=%llu\n",
                sub, addr, kr, status, realized);
        return -1;
    }
    return 0;
}

static int backend_init(const char *dev_arg) { return open_ipod(dev_arg); }

static void backend_close(void)
{
    (*task)->Release(task);
    (*dev)->ReleaseExclusiveAccess(dev);
    (*dev)->Release(dev);
    IODestroyPlugInInterface(plug);
}

#else  /* NCMB_SG_TEST: sparse simulated RAM, no IOKit */

#define SIM_SECTORS 512
static struct { uint32_t addr; unsigned char data[SECTOR]; } sim[SIM_SECTORS];
static int sim_n;
static int trace_writes;
static uint64_t stall_us;          /* `D`: the next read takes this long */

static int sim_find(uint32_t addr)
{
    for (int i = 0; i < sim_n; i++)
        if (sim[i].addr == addr) return i;
    return -1;
}

static int c698(unsigned char sub, uint32_t addr, int write)
{
    int i = sim_find(addr);
    if (!write && stall_us) { clock_offset_us += stall_us; stall_us = 0; }
    if (write) {
        if (trace_writes) { fprintf(stderr, "WRITE %08x\n", addr); fflush(stderr); }
        if (sub != 1 || i < 0) abort();          /* a stray write: fail loudly */
        memcpy(sim[i].data, buf, SECTOR);
    } else if (i >= 0) {
        memcpy(buf, sim[i].data, SECTOR);
    } else {
        memset(buf, 0, SECTOR);
    }
    return 0;
}

static int sim_seed(uint32_t addr, const unsigned char *data)
{
    int i = sim_find(addr);
    if (i < 0) {
        if (sim_n == SIM_SECTORS) return -1;
        i = sim_n++;
        sim[i].addr = addr;
    }
    memcpy(sim[i].data, data, SECTOR);
    return 0;
}

static int backend_init(const char *dev_arg)
{
    (void)dev_arg;
    const char *t = getenv("NCMB_SG_TRACE");
    trace_writes = t && strcmp(t, "1") == 0;
    return 0;
}

static void backend_close(void) {}
#endif

/* ---- the mailbox guard -------------------------------------------------- */

static struct {
    int bound, latched;
    const char *latch_why;
    uint32_t page0, nonce;
    int have_last, have_change;
    uint32_t last_hb;
    uint64_t last_issue, change_t;
} mb;

static uint32_t le32(const unsigned char *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static uint32_t le16(const unsigned char *p) { return (uint32_t)p[0] | (uint32_t)p[1] << 8; }

/* Check a page 0 image just read (in buf), issued at `issue` and completed
 * at `done`, and feed the heartbeat to the liveness rule. Returns NULL if
 * the session is intact, else the refusal kind, and latches. */
static const char *observe_page0(uint64_t issue, uint64_t done)
{
    const char *why = NULL;
    if (le32(buf) != NCMB_MAGIC) why = "magic";
    else if (le16(buf + 4) != NCMB_VERSION || le16(buf + 6) != PAGES) why = "version";
    else if (le32(buf + 8) != mb.nonce) why = "nonce";
    if (why) { mb.latched = 1; mb.latch_why = why; return why; }
    uint32_t hb = le32(buf + 12);
    if (mb.have_last && hb != mb.last_hb && done - mb.last_issue <= LIVE_US) {
        mb.change_t = mb.last_issue;            /* conservative: the earlier issue */
        mb.have_change = 1;
    }
    mb.last_hb = hb; mb.last_issue = issue; mb.have_last = 1;
    return NULL;
}

static int live(uint64_t now)
{
    return mb.have_change && now - mb.change_t <= LIVE_US;
}

/* ---- command parsing (as nclink_sg) ------------------------------------- */

static int read_exact(void *p, size_t n)
{
    return fread(p, 1, n, stdin) == n ? 0 : -1;
}

static int aligned_ram(uint32_t a, uint32_t span)
{
    return (a & (SECTOR - 1u)) == 0 && a >= RAM_LO && a <= RAM_HI - span;
}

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

static void reply(const char *s) { fputs(s, stdout); fflush(stdout); }

int main(int argc, char **argv)
{
    if (argc != 2) { fprintf(stderr, "usage: ncmb_sg auto|/dev/diskN\n"); return 1; }
    buf = malloc(SECTOR);
    if (!buf || backend_init(argv[1])) return 2;
    reply("READY\n");

    char line[256];
    unsigned char payload[SECTOR];
    int rc = 0;
    while (fgets(line, sizeof line, stdin)) {
        uint32_t a = 0, b = 0;
        size_t len = strlen(line);
        if (len == 0 || line[len - 1] != '\n') { rc = bad_line("incomplete command line"); break; }
        if (line[0] == 'Q' && parse(line, 0, 0, 0) == 0) break;
        if (line[0] == 'R') {
            if (parse(line, 1, &a, 0)) { rc = bad_line("malformed read"); break; }
            if (!aligned_ram(a, SECTOR)) { reply("ERR range\n"); continue; }
            uint64_t issue = now_us();
            if (c698(2, a, 0)) { reply("ERR scsi; exiting\n"); rc = 4; break; }
            if (mb.bound && !mb.latched && a == mb.page0) observe_page0(issue, now_us());
            reply("OK\n");
            fwrite(buf, 1, SECTOR, stdout); fflush(stdout);
        } else if (line[0] == 'M') {
            if (parse(line, 2, &a, &b)) { rc = bad_line("malformed bind"); break; }
            memset(&mb, 0, sizeof mb);              /* unbound until accepted */
            if (!aligned_ram(a, PAGES * SECTOR)) { reply("REFUSED address\n"); continue; }
            if (!b) { reply("REFUSED nonce\n"); continue; }
            mb.bound = 1; mb.page0 = a; mb.nonce = b;
            reply("OK\n");
        } else if (line[0] == 'W') {
            /* Its 512 data bytes follow; never parse them as commands. */
            if (parse(line, 1, &a, 0)) { rc = bad_line("malformed write"); break; }
            if (read_exact(payload, SECTOR)) { rc = 3; break; }
            if (!mb.bound) { reply("REFUSED unbound\n"); continue; }
            if (a < 1 || a >= PAGES) { reply("REFUSED page\n"); continue; }
            if (mb.latched) { printf("REFUSED latched %s\n", mb.latch_why); fflush(stdout); continue; }
            uint64_t issue = now_us();
            if (c698(2, mb.page0, 0)) { reply("ERR scsi; exiting\n"); rc = 4; break; }
            const char *why = observe_page0(issue, now_us());
            if (why) { printf("REFUSED %s %08x %08x\n", why, le32(buf), le32(buf + 8)); fflush(stdout); continue; }
            memcpy(buf, payload, SECTOR);
            /* Re-check against the clock immediately before issuing the write. */
            if (!live(now_us())) { reply("REFUSED stale heartbeat\n"); continue; }
            if (c698(1, mb.page0 + a * SECTOR, 1)) { reply("ERR scsi; exiting\n"); rc = 4; break; }
            reply("OK\n");
#ifdef NCMB_SG_TEST
        } else if (line[0] == 'S') {
            if (parse(line, 1, &a, 0) || read_exact(payload, SECTOR) ||
                (a & (SECTOR - 1u)) || sim_seed(a, payload)) {
                rc = bad_line("malformed seed"); break;
            }
            reply("OK\n");
        } else if (line[0] == 'T') {
            if (parse(line, 1, &a, 0)) { rc = bad_line("malformed time"); break; }
            clock_offset_us += (uint64_t)a * 1000u;
            reply("OK\n");
        } else if (line[0] == 'D') {
            if (parse(line, 1, &a, 0)) { rc = bad_line("malformed stall"); break; }
            stall_us = (uint64_t)a * 1000u;
            reply("OK\n");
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
