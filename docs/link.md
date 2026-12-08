# USB RAM link: measurements (P1-02, #2)

8 Dec 2026 · measured on the real iPod nano 7G, cabled to the host Mac (macOS 14.4, Darwin 23.4.0)

## Summary

- The link is fast. One 512-byte read takes about 0.2 ms and one guarded write about 0.75 ms when the host keeps one SCSI session open. Reads sustain 2.5 MB/s and guarded writes 0.8 MB/s.
- **RAM writes work while the iPod is ejected but cabled**, which is the state the touchscreen UI runs in. All 200 counters written into page 1 came back through page 0, each with a matching checksum of the whole page.
- The bottleneck is the device frame loop, not USB. The app sees a host write on its next frame. Echo round trip is 15 ms median, and the frame callback runs about 119 times a second.
- `./start install nclink --launch` started the app with no tap, every time it was tried (3 of 3).
- Entering USB Connected mode closes the app. The resident fires the exit handler twice, and that frees the app's `HB_APP_AUX_BLOCK` **before** `prepare_unload` runs. **The mailbox must not live in the aux block.** See [App exit](#app-exit-and-the-free-hazard).
- Recommended for the daemon: poll page 0 every 20 ms while a reply streams and every 250 ms when idle. Find the mailbox through the trace ring once, then cache it. Allow writes only while the heartbeat moves.

## Setup

| Item | Value |
| --- | --- |
| Device | iPod nano 7G, firmware 1.1.2 with the NanoApps resident. Boot report `RTP2` is present. Resident version `0x6b17a233`, runtime ABI 2, the `DISK` and `LIVE` flags are set, and the trace ring is at `0x0983d350`. |
| Device side | `apps/nclink`, an LVGL Home Screen app (250 KB image). It holds one two-page, 512-byte-aligned block. Page 0 is device-owned: magic `NCLK`, nonce, version, heartbeat, echo counter, page 1 checksum, heap figures. Page 1 is host-owned: a counter in word 0, then payload. The app publishes the block with `hb_trace_log("NCLK", page0, nonce)`. |
| Host side | `tools/nclink_bench.py` drives `harnesses/nclink/nclink_sg`, a persistent helper derived from `tools/macos/ipod_sg_raw.c`. The helper opens the iPod's SCSI user client once and serves reads and guarded writes over a pipe. |
| Write guard | Before every write the bench re-reads page 0. It refuses unless magic, nonce and version match and the heartbeat has moved within the last 200 ms (1 s in the first run). After one refusal the bench stays refused. The helper repeats the magic and nonce check right before the SCSI write, and it can write only to page 0 + 512. `tools/test_nclink_bench.py` proves the refusals with a fake transport. |
| Lock | Every device command ran under `tools/devlock.py`, which holds an `fcntl.flock` on `/tmp/nanoapps-device.lock`. |

"Round trip" below is wall time measured on the host, from sending the command to having the result in Python. "SCSI only" is the time the helper measured around `ExecuteTaskSync`.

## Latency (ejected but cabled, app open)

From `run`, n = 200 each, 18:42 (block `0x0a5d2600`). The second run (18:48, block `0x0a5cb400`, 200 ms heartbeat rule) is in brackets.

| Operation | Median | p95 | Max |
| --- | --- | --- | --- |
| Read one sector, round trip | 0.244 ms (0.219) | 0.419 ms (0.448) | 0.616 ms (1.778) |
| Read, SCSI only | 0.224 ms (0.191) | 0.379 ms (0.405) | 0.600 ms (0.767) |
| Guarded write, round trip (page 0 check read + helper's guard read + write) | 0.759 ms (0.753) | 1.228 ms (1.727) | 2.418 ms (2.572) |
| Write one sector, SCSI only | 0.211 ms (0.210) | 0.290 ms (0.332) | 0.997 ms (1.619) |
| Echo: write the counter, then poll until page 0 shows it with a matching checksum | 15.0 ms (15.2) | 17.5 ms (17.6) | 22.9 ms (21.9) |
| For comparison: one read through the existing one-process-per-read path (`ipod_sg_raw … auto`, as `peek_ejected` does), n = 50 | 5.8 ms (6.6) | 29.3 ms (26.8) | 47.9 ms (57.4) |

Echo succeeded 200 of 200 times in both runs, with 0 checksum mismatches.

The existing tools spawn a process per sector, and in Connected mode `MacDevice.scsi` also runs `diskutil unmountDisk` before every command. The daemon should hold one session open, as `nclink_sg` does. That is a 25x difference at the median.

## Sustained rate (ejected but cabled, app open, 60 s each)

| Direction | Run 1 | Run 2 |
| --- | --- | --- |
| Device to host: back-to-back page 0 reads | 296,828 reads, **2,532,926 B/s** | 296,108 reads, **2,526,784 B/s** |
| Host to device: back-to-back guarded page 1 writes, each with its check reads | 96,624 writes, **824,517 B/s** of payload | 94,646 writes, **807,646 B/s** |
| Final echo after the write run | matched (counter and checksum) | matched |
| UI frame loop during the runs | heartbeat steady at about 119/s, longest gap between frames 36 ms | about 119/s, longest gap 31 ms |

The write rate counts payload only. Each write also costs two 512-byte guard reads. The UI kept its frame rate while the link ran flat out, so a polling daemon will not slow the app down.

In practice the host-to-device rate the app can absorb is bounded by its frame loop, not by USB. One page per frame is about 119 × 508 B ≈ 60 KB/s, which is far above any text stream. In run 1 the device saw page 1 change during its checksum pass twice in 7,026 echoes (`torn` = 2, 0 in run 2). A 512-byte host write is not atomic as seen by device code, so the mailbox needs a seqlock (below).

## Writes while ejected

**They work.** Evidence:

- Run 1 and run 2 each wrote 200 counters into page 1 while the iPod was ejected and showing the app. Each counter came back through page 0 (`echo_counter`), read through the same ejected-state read command (`c6 98 02`) that `peek_ejected` uses. The checksum the app computed over all 128 words of page 1 matched what the host wrote, 200 of 200.
- The sustained runs then wrote about 96,000 more pages each. The final counter and checksum matched, and the app logged 7,026 and 6,964 distinct echoes.

What it took: `ipod_sg_raw` refuses writes when it selects the device with `auto` (an ejected iPod has no BSD disk to select by), so `nclink_sg` was written. It applies the same one-iPod rule and adds the page 0 guard. No firmware change was needed. The device accepts `c6 98 01` in the ejected state just as it does in Connected mode.

## Connected mode

- Loading media (`./start remount`, `./start trace` or any Connected-mode command) takes the iPod off the app's screen. The trace shows `XEXIT` twice, and the heartbeat stops.
- Reads still work in Connected mode: 0.206 ms median, 0.306 ms p95, 0.489 ms max (n = 200; run 2: 0.186 / 0.360 / 2.031 ms).
- No writes were made in Connected mode, because no device code owned a live block. The guard refused, as designed: "magic 0x00000000" in run 1, where the block had already been freed and reused, and "heartbeat stuck" in run 2.
- So Connected mode is not a state the chat app can run in. The mailbox is for the ejected state only.

## Free heap with an LVGL app open

Values read by the app itself (`hb_os_heap_largest`, `hb_os_heap_free`) and published in page 0 every 250 ms:

| When | Largest block | Total free |
| --- | --- | --- |
| App entry, before its own allocation (`NCLKUP` trace) | 2,097,152 B | 5,795,944 B (run 1), 5,791,876 B (run 2) |
| App open, LVGL screen up, mailbox allocated | **2,097,152 B** | **5,150,596 B** (run 1), 5,146,080 B (run 2) |

The largest block read exactly 2 MiB in every sample. It also reads 2 MiB in the resident's own launch log, while the boot report records 8 MiB at boot. Inference, not checked: the OS keeps a 2 MiB contiguous region, or the query saturates there. Either way, 2 MiB is the practical ceiling for a single allocation in the chat app.

## Launch without a tap

`./start install nclink --launch` writes `/Apps/.autolaunch` (`hb.nclink`) and ejects. After the Home Screen's USB-return refresh, the resident logged `AUTOLN` and `LAUNCH` and the app started. Its heartbeat was running about 10 s after the install returned. This worked 3 of 3 times. The resident deletes `.autolaunch` before launching, so it is one-shot, and none is left on the device. **No physical tap was needed for anything in this issue.**

## App exit and the free hazard

The app was closed by putting the iPod into Connected mode. That is the only tap-free exit: the SDK has no "go Home" call. The sequence from the trace was the same every time:

```text
XEXIT  (exit-begin: hb_surface_teardown; frame callback stops; aux block moved to "pending free")
XEXIT  (a second exit-begin: teardown drains "pending free", so the aux block is freed now)
...    Connected mode; after eject, Home's refresh:
NCLKFREE (prepare_unload runs here, after the free)
UNLOAD   (app arena unloaded)
APPCAT   (catalog refreshed, Home Screen)
```

In run 1 the mailbox was the app's `HB_APP_AUX_BLOCK`. By the time Connected mode was reached, the block had been freed and reused by the OS: page 0 held foreign pointers. The app's `prepare_unload` then cleared "its" magic in memory it no longer owned. Reading the trace order together with those memory contents (an inference; the free itself is not logged), that was a one-word stray write by device code, the exact hazard the safety rails warn about. No host write happened after the app closed: the last host write was at 18:45, before the remount, and the guard refused afterwards.

Fix, verified in run 2 and in a relaunch:

- The app allocates the block itself and **never frees it**. It is not registered as the aux block. Run 2 read the block after exit and eject: magic 0, nonce, version and counters intact, so it had not been freed or reused.
- On the next launch the app finds its previous block through its own `NCLK` trace entry and **reuses it** with a new nonce (`NCLKREUS 0x0a5cb400`, then `NCLK 0x0a5cb400 0x67b41602`). If the ring has rolled over it allocates again, so at most 1.5 KB leaks per launch, and only until reboot.
- The heartbeat stops at the first `XEXIT`, long before any cleanup runs. That is why the host must check liveness, and not only magic and nonce. In run 2 the magic was still `NCLK` in Connected mode, and only the stopped heartbeat refused the write.

## Recommendations for the mailbox (P1-07, P1-04)

1. **Ownership.** Allocate the mailbox with `hb_os_alloc` and keep it for the whole boot. Never use `HB_APP_AUX_BLOCK`. Reuse it across launches, found by your own trace entry and validated by nonce and version. Clear the magic in `prepare_unload`, which is safe because the block stays yours.
2. **Host guard.** Before every write, re-read page 0 and require the magic, the session nonce, the version, and a heartbeat that has moved within 200 ms. The app's frames come every 8 to 9 ms, with 36 ms the longest gap seen. On any refusal, stop writing and rediscover. Do the check and the write back to back in one session.
3. **Torn pages.** Device code can see a host page half-written. Use a seqlock: a sequence number at the start of the host page and a copy at the end. The device accepts the page only when both match, and copies the payload before it acknowledges. The device-to-host direction needs the same rule, because the host can read while the app writes.
4. **Polling interval.** Poll page 0 every **20 ms** while a reply is streaming. That costs about 25 KB/s of reads, 1% of the link, and adds at most one frame of latency. When idle, poll every **250 ms**. Faster polling buys nothing, because the device only acts once per frame (about 8.4 ms) and an echo takes 15 ms.
5. **Discovery.** The trace ring handshake is good enough. One discovery costs about a dozen sector reads (boot report, ring, page 0), a few milliseconds. Weaknesses: the 256-entry ring wraps, and each Home refresh logs about 100 entries (`APPADD` and `PKAPP` for 49 apps). Mitigations: the app re-logs `NCLK` when the ring has advanced 192 entries since its last log (implemented in `apps/nclink`); the daemon discovers once and caches the address; it rediscovers only when the guard refuses. No better published slot exists without changing the resident. The boot report is resident-owned and `hb_shared` is not reachable from the host. A resident field for "current app mailbox" would be cleaner, but it is a resident change and out of scope here.
6. **Transport.** Keep one SCSI session open (as `nclink_sg` does) rather than spawning `ipod_sg_raw` per sector. That is 0.2 ms against 6 ms median, and 0.4 ms against 29 ms p95.

## What was not measured

- **Writes in Connected mode.** The app does not run in Connected mode, so no block was live and owned there. Writing would have meant writing to memory with no owner. Connected-mode reads were measured.
- **A fixed-address `./start run` harness.** It was not used. `./start run` uploads to `0x09280000` with .bss at `0x09200000`, which is live OS heap under the heap-loaded resident, so it would break the no-stray-writes rail (`docs/DECISIONS.md`).
- **The app exiting by a Home Screen swipe or button.** That would need a tap. The tap-free exit, entering Connected mode, was measured. The `XEXIT`, `XEXIT`, refresh, `NCLKFREE` order may differ for a user-initiated exit; the never-free design is safe either way.
- **Linux host numbers.** Only this Mac was measured.

## How to reproduce

```sh
python3 -m unittest tools/test_nclink_bench.py                      # guard tests, no device
./start build nclink
python3 tools/devlock.py -- ./start trace 256 > trace-before.txt
python3 tools/devlock.py -- ./start install nclink --launch < /dev/null
python3 tools/devlock.py --timeout 400 -- python3 tools/nclink_bench.py --state ejected --n 200 --seconds 60 --out run.json run
python3 tools/devlock.py -- ./start remount
python3 tools/devlock.py -- python3 tools/nclink_bench.py --state connected --n 200 probe
python3 tools/devlock.py -- ./start eject
python3 tools/devlock.py -- ./start trace 256 > trace-after.txt
```

On a host without Rust, `./start install` cannot build `silverutil`. See `docs/DECISIONS.md` for how this run supplied the screen DB.
