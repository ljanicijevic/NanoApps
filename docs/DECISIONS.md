# Decisions log

Every entry is one dated line. "Drift" records where the repo or the setup differs from the handoff's Ground truth (tree at `40e92c8`). "Decisions" records choices made where the handoff or an issue was silent or ambiguous.

How to add an entry: append one line to the right section in the form `- YYYY-MM-DD: <what was found or decided, and why if not obvious>.` Keep it factual and on one line. Do not edit or reorder earlier entries; if a decision is reversed, add a new entry that says so and names the one it replaces. Mention the issue or PR number when there is one.

## Drift

- 2026-12-08: The fork did not exist at kickoff. The orchestrator forked `nfzerox/NanoApps` to `ljanicijevic/NanoApps` (public, default name) and cloned it into `/Users/luka/nanoclaude`.
- 2026-12-08: `ports/radioplus/platform/model_device.c` describes the HCI ownership problem but does not name the chip. `BCM2078` is named in `ports/radioplus/platform/tuner.h` and the `model_*`/`tuner_*` host files.
- 2026-12-08: `./start install APP --launch` exists (one-shot auto-launch after eject, armed through `Apps/.autolaunch`). This bears on the handoff's open question about launching without a tap; P1-02 and P1-08 measure it.
- 2026-12-08: There is `peek_ejected` but no write counterpart for the ejected state. `MacTransport.write` uses the Connected-mode path. P1-02 measures whether writes work while ejected.
- 2026-12-08: `./start pull media` moves captures off the iPod (copies, converts, then clears them) and writes to `~/Desktop/ipod_media_<ts>` unless `--out` is given. Device jobs must always pass `--out`.
- 2026-12-08: `./start` also has `fsck`, `setup`, `wizard` and `bootstrap` subcommands. `fsck` is used by the handoff's failure handling but is missing from the pre-flight allowlist.
- 2026-12-08: On macOS the SCSI transport is `tools/macos/ipod_sg_raw` (IOKit, built on first use); `sg_raw` and sudo are not needed.
- 2026-12-08: `sdk/hb_record.c` is a screen recorder, not audio capture. The "no capture API" statement holds.
- 2026-12-08: Baseline size: `apps/notes` builds to 287,440 bytes, which leaves about 112 KB under the 400 KB budget for an app cloned from it.
- 2026-12-08: `hb_os_alloc` returns blocks above `0x0A000000` (the NCLink block was at `0x0a5d2600`); SDRAM runs to `0x0C000000`, as `sdk/hb_heap.c` says. The `0x0A000000` limit in `sdk/hb_heap.h` is stale (#2).
- 2026-12-08: `./start install` needs `silverutil` (Rust) to build `tools/hb_silverdb.bin`, and this host has no Rust. For #2 the 724-byte screen DB was copied, read-only, from the screen section that all 48 installed apps on the device embed (all identical), and a local uncommitted stub stood in for `silverutil`.
- 2026-12-08: `./start run` uploads a fixed-VA harness to `0x09280000` (.bss at `0x09200000`), which is live OS heap under the heap-loaded resident, so it breaks the no-stray-writes rail. #2 uses a Home Screen app (`apps/nclink`) for both device states and no `./start run` harness.

## Decisions

- 2026-12-08: The fork gets its own PR workflow (`nanoclaude-ci.yml`). Both jobs in `release.yml` are gated to `github.repository == 'nfzerox/NanoApps'`, so the fork never builds or publishes firmware images in CI.
- 2026-12-08: Each issue carries one primary `lane:*` label. Where the handoff lists two lanes, the first is the label and device work is flagged with `needs-device` at the acceptance step.
- 2026-12-08: The daemon reaches Claude through the Claude Code login on this machine (no `ANTHROPIC_API_KEY` is set in the host environment). The API-key backend stays available as an alternative.
- 2026-12-08: The protocol adds one frame beyond the handoff's table: a host-to-device debug frame that makes the app call `hb_screenshot_take()`, so T3 evidence needs no touch input.
- 2026-12-08: Until P1-08 lands the full tooling, the device lock is `tools/devlock.py` (an `fcntl.flock` wrapper on `/tmp/nanoapps-device.lock`), introduced by P1-02.
- 2026-12-08: Tests use stdlib `unittest` and `make`; no new Python dependencies for the host daemon beyond an optional `anthropic` import in the API-key backend.
- 2026-12-08: `./start build` runs its dependency installer whenever `cargo` is missing from PATH, even for apps that need no Rust. `nanoclaude-ci.yml` installs no Rust and relies on the `cargo` preinstalled on GitHub's `ubuntu-24.04` image; on a host without `cargo`, `./start build` tries to install Rust and still builds the app if that fails (#1).
- 2026-12-08: The link bench talks to the iPod through `tools/macos/nclink_sg.c`, a persistent helper derived from `ipod_sg_raw` that keeps one SCSI user client open and can write while ejected (`ipod_sg_raw auto` is read-only). It has no execute command. Its only write command writes page 0 + 512, and only after it re-reads page 0 and finds the hard-coded `NCLK` magic, version 2 and the caller's non-zero nonce. The heartbeat and trace-ring checks are the bench's, not the helper's (#2).
- 2026-12-08: The host write guard checks magic, nonce, version and a moving heartbeat (refuse until a change has been seen, then if it has not changed for 200 ms; frames come every 8 to 9 ms). The heartbeat stops at the first exit-begin, before any cleanup runs (#2).
- 2026-12-08: The mailbox block is allocated by the app, kept for the whole boot and never freed, never `HB_APP_AUX_BLOCK`: entering Connected mode fires the exit handler twice (seen in the device trace), and in the resident source the second one frees the aux block before `prepare_unload` runs. A later launch reuses a block only on proof it was allocated in this boot (its entry in this boot's trace ring, or a future resident slot); otherwise one block leaks per launch. Contents at an address, the ring's boot sequence and the boot-report heap figures are not proof (#2).
- 2026-12-08: Recommended daemon polling: page 0 every 20 ms while a reply streams, every 250 ms when idle; discovery through the trace ring once, cached, redone on a guard refusal (#2, `docs/link.md`).
- 2026-12-08: `tools/devlock.py` passes the locked descriptor to the command (`pass_fds`), so the lock lasts as long as the command even if the wrapper is killed; on SIGTERM, SIGHUP, SIGINT or `--timeout` it stops the command group (SIGTERM, then SIGKILL after `--grace`) before returning (#2, review round 1).
