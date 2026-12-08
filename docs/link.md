# USB RAM link: measurements (P1-02, #2)

8 Dec 2026 · measured on the real iPod nano 7G, cabled to the host Mac (macOS 14.4, Darwin 23.4.0)

## Summary

- The link is fast. One 512-byte read takes about 0.2 ms and one guarded write about 0.75 ms when the host keeps one SCSI session open. Reads sustain 2.5 MB/s and guarded writes 0.8 MB/s.
- **RAM writes work while the iPod is ejected but cabled**, which is the state the touchscreen UI runs in. All 200 counters written into page 1 came back through page 0, each with a matching checksum of the whole page.
- The bottleneck is the device side, not USB. The echo round trip (host write until the app's acknowledgement is read back) is 15 ms median, about 1.8 of the app's frames at the measured 119 frame callbacks a second. Why it takes almost two frames instead of one is not explained yet (see [Echo latency](#echo-latency-unexplained)).
- `./start install nclink --launch` started the app with no tap, every time it was tried (3 of 3).
- **Safety incident in run 1.** The first app version's exit path cleared one word of OS heap that had already been freed (inferred, see [App exit](#app-exit-and-the-free-hazard)). So the criterion "nothing outside the allocated block is written" was **not met during run 1**. The host never wrote outside the block; the stray write was device code. The device stayed responsive, and the app was changed so that path no longer exists.
- Entering USB Connected mode closes the app. The resident fires the exit handler twice, and that frees the app's `HB_APP_AUX_BLOCK` **before** `prepare_unload` runs. **The mailbox must not live in the aux block.** See [App exit](#app-exit-and-the-free-hazard).
- Recommended for the daemon: poll page 0 every 20 ms while a reply streams and every 250 ms when idle. Find the mailbox through the trace ring once, then cache it. Allow writes only while the heartbeat moves.

## Setup

| Item | Value |
| --- | --- |
| Device | iPod nano 7G, firmware 1.1.2 with the NanoApps resident. Boot report `RTP2` is present. Resident version `0x6b17a233`, runtime ABI 2, the `DISK` and `LIVE` flags are set, and the trace ring is at `0x0983d350`. |
| Device side | `apps/nclink`, an LVGL Home Screen app (250 KB image). It holds one two-page, 512-byte-aligned block. Page 0 is device-owned: magic `NCLK`, nonce, version, heartbeat, echo counter, page 1 checksum, heap figures. Page 1 is host-owned: a counter in word 0, then payload. The app publishes the block with `hb_trace_log("NCLK", page0, nonce)`. |
| Host side | `tools/nclink_bench.py` drives `tools/macos/nclink_sg` (source `tools/macos/nclink_sg.c`, built into `build/`), a persistent helper derived from `tools/macos/ipod_sg_raw.c`. The helper opens the iPod's SCSI user client once and serves reads and guarded writes over a pipe. |
| Write guard, bench | Before every write `Mailbox` re-reads page 0. It refuses unless magic, nonce and version match and a heartbeat change has been observed within the last 200 ms (1 s in run 1). It refuses until it has seen the heartbeat move at least once. After a mismatch it stays refused. It also requires the block to be the newest `NCLK` publication in the trace ring with no later `NCLKFREE`. `tools/test_nclink_bench.py` proves each refusal with a fake transport. |
| Write guard, helper | Enforced by the helper itself, whatever its caller sends: the target is page 0 + 512 with page 0 aligned inside SDRAM, the nonce is non-zero, and a read of page 0 made immediately before the write shows the hard-coded magic `NCLK` and version 2 and the caller's nonce. The helper does not check the heartbeat or the trace ring; only the bench does. A malformed write command ends the helper. There is no execute command. |
| Lock | Every device command ran under `tools/devlock.py`, which holds an `fcntl.flock` on `/tmp/nanoapps-device.lock`. |
| Code versions | The runs used the first versions of `devlock.py` and the helper. Review round 1 then tightened them: the lock now lives as long as the child, and the helper enforces magic and version itself. The ring-address bound in `apps/nclink` was also widened. These changes were tested on the host only; re-running on the device is left to QA. |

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

### Echo latency (unexplained)

Measured: echo median 15.0 ms, p95 17.5 ms, minimum 1.1 ms. The heartbeat advances about 119 times a second, which is one frame callback every 8.4 ms. If the app saw a write on its next callback, the echo would fall between 0 and 8.4 ms plus about 1 ms of host reads, with a median near 5 ms. The measured distribution is instead tight around 15 ms, with rare fast cases. **This is not explained.** Candidate causes, none of them tested:

- The callback may run in bursts (two calls back to back about every 16.7 ms, at 60 Hz). That would give the same heartbeat rate but sample page 1 only 60 times a second. Even so, it predicts a median near 9 ms, not 15.
- **A stale device data cache.** The host write lands in DRAM through the USB path, while the app reads page 1 through the CPU's data cache. If the line stays cached until it is evicted, the app sees the new value late. The checksums matched every time, which shows the app read complete pages; it does not rule out a delay.
- The device firmware may apply the SCSI write some time after it completes on the host.

For P1-07: log `hb_time_uptime_us()` at each callback and at each detected change. Rerun once with a cache invalidate of page 1 (by address range) before the app reads it. If the median falls to about 5 ms, the cache is the cause, and the mailbox must invalidate host-owned pages before reading them (and clean device-owned pages after writing them).

## Sustained rate (ejected but cabled, app open, 60 s each)

| Direction | Run 1 | Run 2 |
| --- | --- | --- |
| Device to host: back-to-back page 0 reads | 296,828 reads, **2,532,926 B/s** | 296,108 reads, **2,526,784 B/s** |
| Host to device: back-to-back guarded page 1 writes, each with its check reads | 96,624 writes, **824,517 B/s** of payload | 94,646 writes, **807,646 B/s** |
| Final echo after the write run | matched (counter and checksum) | matched |
| UI frame loop during the runs | heartbeat steady at about 119/s, longest gap between frames 36 ms | about 119/s, longest gap 31 ms |

The write rate counts payload only. Each write also costs two 512-byte guard reads. The UI kept its frame rate while the link ran flat out, so a polling daemon will not slow the app down.

In practice the host-to-device rate the app can absorb is bounded by the device side, not by USB. One page per frame callback is about 119 × 508 B ≈ 60 KB/s, or about half that if the 15 ms echo is the real cadence, which is far above any text stream. In run 1 the device saw page 1 change during its checksum pass twice in 7,026 echoes (`torn` = 2, 0 in run 2). A 512-byte host write is not atomic as seen by device code, so the mailbox needs a seqlock (below).

## Writes while ejected

**They work.** Evidence:

- Run 1 and run 2 each wrote 200 counters into page 1 while the iPod was ejected and showing the app. Each counter came back through page 0 (`echo_counter`), read through the same ejected-state read command (`c6 98 02`) that `peek_ejected` uses. The checksum the app computed over all 128 words of page 1 matched what the host wrote, 200 of 200.
- The sustained runs then wrote about 96,000 more pages each. The final counter and checksum matched, and the app logged 7,026 and 6,964 distinct echoes.

What it took: `ipod_sg_raw` refuses writes when it selects the device with `auto` (an ejected iPod has no BSD disk to select by), so `nclink_sg` was written. It applies the same one-iPod rule. It writes only to the sector after a page 0 that currently carries the NCLink magic, version and nonce, and it enforces that itself (see Setup). This widens upstream's read-only `auto` policy on the user's own iPod, so the human should be told. No firmware change was needed. The device accepts `c6 98 01` in the ejected state just as it does in Connected mode.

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

**Incident, run 1.** In run 1 the mailbox was the app's `HB_APP_AUX_BLOCK`. By the time Connected mode was reached, the block had been freed and reused by the OS: page 0 held foreign pointers. After eject, the app's `prepare_unload` cleared "its" magic in memory it no longer owned. That conclusion is inferred from the trace order together with those memory contents; the free itself is not logged. The resident source agrees: the second `XEXIT` frees the pending aux block, and `prepare_unload` runs only at the next launch or Home refresh.

That was a one-word stray write into the OS heap by device code. **The acceptance criterion "nothing outside the allocated block is written" was not met during run 1.** No host write landed outside the block: the last host write was at 18:45, before the remount, and the host guard refused every write afterwards. The device stayed responsive: Home refresh completed (`APPCAT`), two later installs and launches worked, and no reboot was needed.

What changed: from run 2 on, the app never frees its block, so neither its own clear nor a late host write can land in foreign memory. The resident behaviour behind this (a double `XEXIT` freeing the aux block early) affects any app that uses `HB_APP_AUX_BLOCK`, and deserves its own issue.

Fix, verified in run 2 and in a relaunch:

- The app allocates the block itself and **never frees it**. It is not registered as the aux block. Run 2 read the block after exit and eject: magic 0, nonce, version and counters intact, so it had not been freed or reused.
- On the next launch the app finds its previous block through its own `NCLK` trace entry and **reuses it** with a new nonce (`NCLKREUS 0x0a5cb400`, then `NCLK 0x0a5cb400 0x67b41602`). The entry survives only while it is among the last 256 in the ring, and each Home refresh logs about 100. So in normal use (open another app, come back) the entry is gone, and **each such launch leaks one 1.5 KB block** until reboot. The leak grows with the number of launches; it is not bounded per boot.
- The heartbeat stops at the first `XEXIT`, long before any cleanup runs. That is why the host must check liveness, and not only magic and nonce. In run 2 the magic was still `NCLK` in Connected mode, and only the stopped heartbeat refused the write.

## Recommendations for the mailbox (P1-07, P1-04)

1. **Ownership.** Allocate the mailbox with `hb_os_alloc` and keep it for the whole boot. Never use `HB_APP_AUX_BLOCK`. Clear the magic in `prepare_unload`, which is safe because the block stays yours. To reuse the block across launches, do **not** rely on the trace ring (it rolls over within one or two Home refreshes, which leaks a block per launch). Store the block address, its last nonce and a boot identifier in a small file under `/Data/NanoClaude/`. The boot identifier can be the trace ring's boot sequence (ring header word 3), or the boot-report heap figures at `0xa0`. `hb_fs` works in the ejected state the app runs in. On launch, reuse the block only if the boot identifier matches and page 0 still shows that nonce and version; otherwise allocate a new one. That costs one small flash write per launch. A resident-kept slot would be cleaner, but it is a resident change.
2. **Host guard.** Before every write, re-read page 0 and require the magic, the session nonce, the version, and a heartbeat that has moved within 200 ms. The app's frames come every 8 to 9 ms, with 36 ms the longest gap seen. On any refusal, stop writing and rediscover. Do the check and the write back to back in one session.
3. **Torn pages.** Device code can see a host page half-written. Use a seqlock: a sequence number at the start of the host page and a copy at the end. The device accepts the page only when both match, and copies the payload before it acknowledges. The device-to-host direction needs the same rule, because the host can read while the app writes.
4. **Polling interval.** Poll page 0 every **20 ms** while a reply is streaming. That costs about 25 KB/s of reads, 1% of the link. It adds up to 20 ms to the device's own latency of about 15 ms (the measured echo). When idle, poll every **250 ms**. Polling faster than the 15 ms echo buys little.
5. **Discovery.** The trace ring handshake is good enough. One discovery costs about a dozen sector reads (boot report, ring, page 0), a few milliseconds. Weaknesses: the 256-entry ring wraps, and each Home refresh logs about 100 entries (`APPADD` and `PKAPP` for 49 apps). Mitigations: the app re-logs `NCLK` when the ring has advanced 192 entries since its last log (implemented in `apps/nclink`); the daemon discovers once and caches the address; it rediscovers only when the guard refuses. No better published slot exists without changing the resident. The boot report is resident-owned and `hb_shared` is not reachable from the host. A resident field for "current app mailbox" would be cleaner, but it is a resident change and out of scope here.
6. **Transport.** Keep one SCSI session open (as `nclink_sg` does) rather than spawning `ipod_sg_raw` per sector. That is 0.2 ms against 6 ms median, and 0.4 ms against 29 ms p95.

## What was not measured

- **Writes in Connected mode.** The app does not run in Connected mode, so no block was live and owned there. Writing would have meant writing to memory with no owner. Connected-mode reads were measured.
- **A fixed-address `./start run` harness.** It was not used. `./start run` uploads to `0x09280000` with .bss at `0x09200000`, which is live OS heap under the heap-loaded resident, so it would break the no-stray-writes rail (`docs/DECISIONS.md`).
- **The app exiting by a Home Screen swipe or button.** That would need a tap. The tap-free exit, entering Connected mode, was measured. The `XEXIT`, `XEXIT`, refresh, `NCLKFREE` order may differ for a user-initiated exit; the never-free design is safe either way.
- **Linux host numbers.** Only this Mac was measured.

## How to reproduce

```sh
python3 -m unittest tools/test_nclink_bench.py tools/test_devlock.py   # no device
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
