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
- 2026-12-08: LVGL surface apps get no quit callback (`sdk/hb_heap.h`); the only exit hook is `hb_shared->prepare_unload`. The resident calls it before it launches the next app (`hb_app_launch`), and on Home return only if `hb_refresh_apps` passes its early-return guards (`s_refreshing`, `s_apps_loaded`, `/iPod_Control` readable via `hb_fs`, which fails in Connected mode; `silver_resident.c:1351-1352`). Otherwise `shutdown()` is deferred to the next launch, so after the app exits its transport (and a #7 USB mailbox) can stay live; the host must not rely on `shutdown()` having run and must keep checking magic and nonce, e.g. against a heartbeat that stops when the app stops framing (#6).

## Decisions

- 2026-12-08: The fork gets its own PR workflow (`nanoclaude-ci.yml`). Both jobs in `release.yml` are gated to `github.repository == 'nfzerox/NanoApps'`, so the fork never builds or publishes firmware images in CI.
- 2026-12-08: Each issue carries one primary `lane:*` label. Where the handoff lists two lanes, the first is the label and device work is flagged with `needs-device` at the acceptance step.
- 2026-12-08: The daemon reaches Claude through the Claude Code login on this machine (no `ANTHROPIC_API_KEY` is set in the host environment). The API-key backend stays available as an alternative.
- 2026-12-08: The protocol adds one frame beyond the handoff's table: a host-to-device debug frame that makes the app call `hb_screenshot_take()`, so T3 evidence needs no touch input.
- 2026-12-08: Until P1-08 lands the full tooling, the device lock is `tools/devlock.py` (an `fcntl.flock` wrapper on `/tmp/nanoapps-device.lock`), introduced by P1-02.
- 2026-12-08: Tests use stdlib `unittest` and `make`; no new Python dependencies for the host daemon beyond an optional `anthropic` import in the API-key backend.
- 2026-12-08: `./start build` runs its dependency installer whenever `cargo` is missing from PATH, even for apps that need no Rust. `nanoclaude-ci.yml` installs no Rust and relies on the `cargo` preinstalled on GitHub's `ubuntu-24.04` image; on a host without `cargo`, `./start build` tries to install Rust and still builds the app if that fails (#1).
- 2026-12-08: `apps/claude` shows the transcript in one label, with user turns marked by a `> ` prefix rather than colour: LVGL label recolour treats every `#` in the text as markup (the T9 keyboard types `#`), and one label per message would break the 60-widget budget (#6).
- 2026-12-08: `apps/claude/transport.h` keeps the issue #6 structs unchanged and adds only `NC_POLL_PERIOD_MS` (40 ms), `NC_END_OK` (0) and the `nc_transport_echo` declaration. After `cancel()` the UI ends the reply itself and ignores later deltas, so a transport need not call `on_end` for a cancelled reply (#6).
- 2026-12-08: `apps/claude` build options are make variables: `NC_TRANSPORT=<name>` links `transport_<name>.c` (default `echo`) and `NC_SELFTEST=1` compiles the echo self-test; both pass through `./start build`/`install` from the environment, and a stamp file forces a rebuild when they change (#6).
- 2026-12-08: In `apps/claude` the composer sits in the T9 suggestion-strip band whenever `hb_t9` hides the strip (abc and 123 modes), which gives the transcript 184 px instead of 152 px; it moves above the strip in Pred mode (#6).
