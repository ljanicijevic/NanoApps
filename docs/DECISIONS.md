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

## Decisions

- 2026-12-08: The fork gets its own PR workflow (`nanoclaude-ci.yml`). Both jobs in `release.yml` are gated to `github.repository == 'nfzerox/NanoApps'`, so the fork never builds or publishes firmware images in CI.
- 2026-12-08: Each issue carries one primary `lane:*` label. Where the handoff lists two lanes, the first is the label and device work is flagged with `needs-device` at the acceptance step.
- 2026-12-08: The daemon reaches Claude through the Claude Code login on this machine (no `ANTHROPIC_API_KEY` is set in the host environment). The API-key backend stays available as an alternative.
- 2026-12-08: The protocol adds one frame beyond the handoff's table: a host-to-device debug frame that makes the app call `hb_screenshot_take()`, so T3 evidence needs no touch input.
- 2026-12-08: Until P1-08 lands the full tooling, the device lock is `tools/devlock.py` (an `fcntl.flock` wrapper on `/tmp/nanoapps-device.lock`), introduced by P1-02.
- 2026-12-08: Tests use stdlib `unittest` and `make`; no new Python dependencies for the host daemon beyond an optional `anthropic` import in the API-key backend.
- 2026-12-08: `./start build` runs its dependency installer whenever `cargo` is missing from PATH, even for apps that need no Rust. `nanoclaude-ci.yml` installs no Rust and relies on the `cargo` preinstalled on GitHub's `ubuntu-24.04` image; on a host without `cargo`, `./start build` tries to install Rust and still builds the app if that fails (#1).
- 2026-12-08: The screenshot debug frame is `DEBUG_SCREENSHOT` = `0x09`: a host-to-device request plus a device-to-host reply (`NCP_F_REPLY`, same `ref`) so a test knows when the capture is done; it needs capability `NCP_CAP_DEBUG_SCREENSHOT` from the device's `HELLO` (#3).
- 2026-12-08: Mailbox is 4096 bytes: page 0 = 64-byte device header + 448-byte D2H ring; pages 1–7 = 3520-byte H2D ring + 64-byte host header at the very end, so the header sector is the last one a host write cycle sends. Max payload is 256 bytes; longer prompts use the `NCP_F_MORE` continuation flag (#3).
- 2026-12-08: Torn reads are caught with CRC-32 on both side headers and on every frame, not by relying on copy order; a wrong magic is checked before the CRC and always means "no session", never "torn" (#3).
- 2026-12-08: "Re-read page 0 before every write" is applied per 512-byte sector write, via `ncp_host_write_ok` (magic + nonce only, both constant per session). The host also stops writing while the device heartbeat is frozen for 5 s, and the app keeps the block 1 s after teardown before freeing it (#3).
- 2026-12-08: The protocol adds a host epoch (in the host header, acknowledged in the device header) so a restarted daemon re-attaches cleanly: the device rebases both rings and sequence numbers restart at 1 (#3).
- 2026-12-08: `make -C lib/ncproto test` also builds the shared library and runs `device-check` when `arm-none-eabi-gcc` is on PATH, so CI covers both with no workflow change; the Python tests run `make shared` themselves unless `NCPROTO_LIB` is set (#3).
- 2026-12-09: Replaces the 2026-12-08 write-guard entry (#3): the mailbox comes from `hb_os_alloc`, is never the aux block and is never freed while the iPod stays booted (no 1 s grace period, `NCP_TEARDOWN_GRACE_MS` removed). The host writes a sector only after a fresh page 0 read with magic, version and nonce intact **and** a device heartbeat seen moving within `NCP_WRITE_LIVE_MS` = 200 ms; the device commits every UI frame, at least every 50 ms. 5000 ms is now only the UI's "peer offline" timeout (#3, review of PR #16, measurements in `docs/link.md`).
- 2026-12-09: Frame CRCs are seeded with the session (`le32(nonce) le32(epoch)`), and a valid frame whose sequence number is not exactly the expected one is treated as torn (not consumed, `NCP_E_CORRUPT` after 32 polls) instead of being skipped or delivered as a gap. This closes stale-lap and old-epoch replays under a torn read (#3).
- 2026-12-09: The device refuses to re-adopt its last 4 abandoned host epochs, teardown clears page 0 only while it still carries the caller's nonce, and a host stuck in `NCP_E_PENDING` gives up after 2000 ms (#3).
- 2026-12-09: A relaunched app may reuse its old mailbox block only when a record made in the current boot proves it (its own `NCMB` entry in the current trace ring, or a resident-kept slot). Boot sequence numbers, heap figures, or a magic and nonce found in memory do not count: the trace-ring sequence restarts at 1 when no old ring survives, and DRAM survives a panic reboot. Without proof the app allocates a new block and leaks the old one (#3, from review of PR #17).
