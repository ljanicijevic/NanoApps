# NanoClaude: Claude harness on iPod nano 7G (Claude Code handoff)

8 Dec 2026 · Luka Janicijevic

## Mission

Build a chat app for the iPod nano 7G that talks to Claude through a companion process, in two phases. The working name is NanoClaude, and the code lives in a fork of [nfzerox/NanoApps](https://github.com/nfzerox/NanoApps) (MIT).

- **Phase 1, USB tether.** The iPod stays cabled to a computer. An on-device app (`apps/claude`) handles typing and display. A host daemon (`host/nanoclaude`) relays prompts to Claude and streams replies back.
- **Phase 2, Bluetooth.** The same app and protocol run over a Bluetooth link with the cable unplugged. Phase 2 opens with research spikes and a go/no-go gate, because the SDK has no Bluetooth support today.

This document is the brief for an orchestrating Claude Code session. Save it in the fork as `HANDOFF-nanoclaude.md`. A second handoff, NanoLLM, builds on Phase 1.

| Milestone | Done when |
| --- | --- |
| Phase 1 | A prompt typed on the iPod gets a streamed Claude reply on screen. Twenty consecutive exchanges finish without a device hang. The app exits cleanly to the Home Screen. Host tests and the hardware smoke test pass. One command starts the daemon. |
| Phase 2 gate | `docs/bluetooth/DECISION.md` picks one route, or records no-go, with measurements from the real device. |
| Phase 2 | The Phase 1 acceptance run passes with the iPod on battery and no cable. |

## Ground truth

Everything below was read from NanoApps at commit `40e92c8` (6 Dec 2026). Nothing was run on a device, so re-verify each address and flag against the current tree before relying on it.

| Topic | Fact | Where to look |
| --- | --- | --- |
| Target | iPod nano 7G on stock firmware 1.1.2 (39A10023), 2012 and 2015 revisions. SDK addresses are hard-coded to that firmware. | `start`, `sdk/hb_fpu.c`, `firmware/` |
| Hardware | Samsung S5L8740, 64 MiB RAM, 16 GB flash, Bluetooth 4.0 ([Apple Wiki](https://theapplewiki.com/wiki/List_of_iPod_nanos)). Screen is 240 x 432. | `sdk/hb_sdk.h` |
| Build | `./start build APP` compiles with no device attached. CI builds on ubuntu-24.04. | `start`, `.github/workflows/release.yml` |
| App model | A relocatable `.hbapp` plus `Info.plist`, launched by tapping its Home Screen icon. Surfaces: LVGL v9, raw framebuffer, OpenGL ES 1.1. | `README.md`, `sdk/hb_app.mk` |
| App size | An executable image past roughly 0.5 MB can hang or reboot the device at launch. LVGL apps have a budget of 150 to 200 widgets. | `README.md` |
| Host link | Custom SCSI commands over USB: `c6 98 01` writes RAM, `02` reads RAM, `03` executes. Blocks are 512 bytes and sector-aligned. | `start`, `tools/macos_transport.py` |
| Link while the UI is live | Reads work with the iPod ejected but still cabled (`peek_ejected`). That is the state in which the touchscreen UI runs. | `tools/macos_transport.py` |
| Discovery precedent | The resident publishes a boot report at `0x086c9b84`. Offset `0x150` holds the trace ring pointer. | `cmd_trace` in `start`, `system/silver_resident/silver_resident.c` |
| Trace ring | `hb_trace_log(tag, v1, v2)` on the device, `./start trace` on the host. | `sdk/hb_sdk.h` |
| Text input | `hb_t9` is an LVGL T9 keyboard with predictive, multi-tap and number modes. Notes pairs it with an LVGL textarea. `hb_kb` is a QWERTY grid for raw surfaces. | `sdk/hb_t9.c`, `sdk/hb_kb.c`, `apps/notes/notes.c` |
| Filesystem | `hb_fs_*` works only outside Connected mode. | `sdk/hb_sdk.h` |
| Screenshots | `hb_screenshot_take()` from code. `./start pull media` copies captures to the host. | `sdk/hb_sdk.h`, `README.md` |
| Heap | `hb_os_alloc`, `hb_os_free`, `hb_os_heap_largest`. | `sdk/hb_heap.h` |
| Lifecycle | The resident emits `BEFORE_APP_LAUNCH` and `HOME_RETURN` events to an extension observer. | `sdk/hb_ext_lifecycle.h` |
| Audio | `hb_audio` plays WAV sound effects. The SDK has no capture API, although the stock firmware records from a headset mic. | `sdk/hb_audio.c` |
| Bluetooth | No Bluetooth API in the SDK. The chip is a BCM2078. Upstream notes that the OS stack owns the HCI transport and that injecting commands can stall its queue. | `ports/radioplus/platform/model_device.c` |

Open questions for the first spike to measure:

- Round-trip latency of one read and one write on this host OS.
- Whether RAM writes work in the ejected state, as reads do.
- Free heap with the app open.
- Whether a surface app can be launched without a physical tap.

## Human pre-flight

A human does these once. After that the agent runs unattended, apart from physical taps on the iPod.

- [ ] Put an iPod nano 7G on firmware 1.1.2, install NanoApps with `./start`, and confirm a stock app launches. The agent never flashes firmware.
- [ ] Record the hardware revision (2012 or 2015) in `docs/DEVICE.md`.
- [ ] Fork nfzerox/NanoApps, clone it on the host, and check that `gh auth status` passes.
- [ ] Run Claude Code on the machine the iPod is cabled to (macOS or Linux). On Linux, allow passwordless sudo for `sg_raw`, `sg_start`, `mount` and `umount` only.
- [ ] Set the permission allowlist: `git`, `gh`, `make`, `python`, and `./start` with `build`, `install`, `run`, `new`, `package`, `trace`, `peek`, `pull`, `eject`, `remount`, `reboot`, `deps`. Deny `./start firmware` and any write under `firmware/`.
- [ ] Choose how the daemon reaches Claude: the Claude Code login on this machine, or an `ANTHROPIC_API_KEY` in the host environment.
- [ ] Make the three core skills available to the session: `implement-issue`, `review-pr`, `qa-pr`.
- [ ] Leave the iPod cabled and charged. Expect batched requests for taps: launching the app, and one tap after an app exits.
- [ ] For Phase 2 only: confirm the host has a Bluetooth adapter. An ESP32 board is optional.

## Operating model

One orchestrator session owns the plan and the GitHub board, and it never writes feature code itself. GitHub Issues are the only coordination channel between agents.

| Role | Does | Runs as |
| --- | --- | --- |
| Orchestrator | Creates labels, milestones and issues from this document. Dispatches work, merges green PRs, keeps the Status issue current. | The main session |
| Implementer | Takes one issue to one PR on branch `issue-<n>-<slug>`. | A subagent in its own git worktree, using `implement-issue` |
| Reviewer | Judges the code and runs the tests. | A fresh-context subagent, using `review-pr` |
| QA | Runs the software against each acceptance criterion and posts a traceability matrix. | A fresh-context subagent, using `qa-pr` |
| Device runner | Performs every action that touches the iPod. | One subagent at a time, holding the device lock |

### Issue contract

Every issue is self-contained: an implementer starting cold needs only the issue and the repo. Each body has these parts.

- **Goal** in one sentence.
- **Context**: file paths and the section of this document that applies.
- **Acceptance criteria** as a checklist of observable behaviours.
- **Test plan**: the commands that prove each criterion.
- **Lane**: host, app, tooling, research or device.
- **Blocked by**: issue numbers.

### Labels as the state machine

State moves `ready`, `in-progress`, `needs-review`, `needs-qa`, `done`. Side states are `blocked`, `needs-device` and `needs-human`. Each issue also carries one `lane:*` and one `phase:*` label. If the three skills already define label names, theirs win; map these onto them.

### Parallelism

- Dispatch every `ready` issue whose blockers are closed, up to four implementers at once.
- Land the protocol spec before fanning out, so both sides code to `docs/protocol.md`.
- Lanes touch disjoint paths. Two issues that edit the same files run one after the other.
- The iPod is a single shared resource. Device work queues under `needs-device` and takes an exclusive lock on `/tmp/nanoapps-device.lock`. Never run two `./start` device commands at once.

### Autonomy rules

- **Decide and record.** When something is ambiguous, take the most reasonable reading, add a one-line entry to `docs/DECISIONS.md`, and continue.
- **Merge on green.** A PR merges when CI, review and QA all pass. No human approval is needed in the app, host and tooling lanes.
- **Retry budget.** After three failed review or QA rounds on one PR, label it `needs-human` and move on.
- **Escalate rarely.** Escalation is reserved for: anything involving firmware or flashing, a device that stays unresponsive after one reboot, any spend beyond Claude usage, the Phase 2 decision gate, and the retry budget.
- **Escalate well.** Add `needs-human` and one comment with the question, the options, the recommended option, and what continues meanwhile. Keep every unblocked lane moving.
- **Batch physical asks.** Collect taps and cable changes into one request.
- **Report in one place.** A pinned Status issue lists what is done, in flight and blocked, and the next human ask.

## Architecture

The iPod runs a thin app, and the host holds the conversation and talks to Claude. The link between them is swappable, which is what lets Phase 2 replace USB with Bluetooth.

```text
iPod nano 7G: apps/claude        Link (swappable)            Host: host/nanoclaude
+----------------------+   +------------------------+   +------------------------+
| Device transport     |<->| Phase 1: USB           |<->| Host transport         |
| mailbox in app heap  |   | SCSI read/write of RAM |   | polls, writes mailbox  |
+----------------------+   +------------------------+   +------------------------+
| Protocol core        |   | Phase 2: Bluetooth     |   | Protocol core          |
| frames, sequence nos |   | route picked at gate   |   | same C library         |
+----------------------+   +------------------------+   +------------------------+
| Chat UI (LVGL)       |                                | Claude backend         |
| T9 composer,         |                                | streams, keeps history |
| transcript           |                                +-----------+------------+
+----------------------+                                            |
                                                         prompt out, tokens back
                                                                    |
                                                                 Claude
```

A prompt travels from the chat UI through the protocol core and the link to the daemon. The reply streams back the same way.

### Components

| Component | Path | Responsibility |
| --- | --- | --- |
| App | `apps/claude/` | LVGL surface with a transcript view, a T9 composer and a status line. It holds no conversation history. |
| Protocol core | `lib/ncproto/` | Framing, ring buffers and sequence logic in pure C99 with no I/O. One source builds for the device and the host. |
| Device transport | `apps/claude/transport_usb.c` | Owns the mailbox. Phase 2 adds a second implementation of the same interface. |
| Host daemon | `host/nanoclaude/` | Python. Finds the iPod, polls the mailbox, frames messages and calls the backend. Reuses the transport code in `start` and `tools/macos_transport.py`. |
| Claude backend | `host/nanoclaude/backends/` | Pluggable. The default drives Claude Code in headless mode with streaming output, using the machine's login. An API-key backend and a mock are alternatives. |
| Fake device | `host/nanoclaude/fakedev.py` | File-backed memory that implements read and write, for tests. |

### Mailbox over USB

The app shares one block of its heap with the host, and each side writes only its own pages.

1. On launch the app allocates a block with `hb_os_alloc` and aligns the mailbox to 512 bytes inside it.
2. Page 0 is device-owned: magic, version, session nonce, heartbeat counter and the device-to-host ring.
3. Pages 1 onward are host-owned: the host header and the host-to-device ring.
4. The app publishes the address with `hb_trace_log("NCMB", address, nonce)`. The daemon finds it through the trace ring, as `./start trace` does, then confirms magic and nonce with a read.
5. Each side writes its payload first and its sequence counter last.
6. Before every write, the daemon re-reads page 0 and checks magic and nonce. On a mismatch it stops writing.
7. On exit the app clears the magic before it frees the block.

Page ownership matters because host writes are whole 512-byte sectors. P1-02 may replace the trace-ring handshake if it finds a better published slot.

### Frames

Each frame carries a type, a sequence number, a length and a UTF-8 payload.

| Frame | Direction | Purpose |
| --- | --- | --- |
| `HELLO` | both | Protocol version and capabilities |
| `PROMPT` | device to host | The user's text |
| `TEXT_DELTA` | host to device | A chunk of the reply |
| `END` | host to device | Reply complete, with a status |
| `ERROR` | both | A human-readable reason |
| `CANCEL` | device to host | Stop the current reply |
| `PING` | both | Liveness |
| `DEBUG_INJECT` | host to device | Types and sends a prompt, so tests need no touch input |

### Rendering

- The daemon's system prompt asks Claude for short plain-text replies that suit a 240 x 432 screen.
- The daemon strips markdown and maps characters outside the app's font to ASCII.
- The transcript is a bounded text buffer shown in a few labels, not one widget per message.

## Phase 1: USB tether

Phase 1 is eleven issues in three waves. Five need no device at all, and the rest queue for it only at their acceptance step.

| ID | Slice | Lane | Blocked by | Accept when |
| --- | --- | --- | --- | --- |
| P1-01 | Repo bootstrap: labels, milestones, issue template, `docs/DECISIONS.md`, Status issue | tooling | none | `./start build` and CI are green on the fork |
| P1-02 | Link spike: a harness that echoes a counter through RAM reads and writes | research, device | P1-01 | `docs/link.md` reports latency, sustained rate, and whether writes work while ejected |
| P1-03 | Protocol spec and `lib/ncproto`: framing, rings, sequence logic in pure C99 | host | P1-01 | Host unit tests pass, and the library also compiles with the device flags |
| P1-04 | Daemon skeleton and fake device: transport interface, polling loop, file-backed fake memory | host | P1-03 | Daemon tests pass against the fake device |
| P1-05 | Claude backend: streaming, conversation history, text sanitiser, mock backend for tests | host | P1-03 | A scripted conversation streams through the mock, and one live call succeeds |
| P1-06 | App shell: scaffold with `./start new claude --from notes`, transcript view, T9 composer, status line, echo transport | app | P1-01 | The app builds under 400 KB and echoes typed text on the device |
| P1-07 | Device USB transport: mailbox allocation, publication, heartbeat, teardown | app | P1-03, P1-06 | The app compiles with `ncproto` and passes the host-side ring tests |
| P1-08 | Hardware-in-the-loop tooling: device lock, `tools/hil.py` for install, inject, screenshot, pull and trace; study tap-free launch | tooling, device | P1-02 | One command runs a scripted exchange and returns a screenshot and a trace |
| P1-09 | Integration: device with daemon and mock backend, then with Claude | device | P1-04, P1-05, P1-07, P1-08 | An injected prompt shows a streamed reply in the screenshot |
| P1-10 | Robustness: cable pull, app exit mid-stream, daemon restart, long replies | device | P1-09 | The 20-exchange soak passes, and each fault recovers without a reboot |
| P1-11 | Packaging and docs: `./start package claude`, one-command daemon start, README section | tooling | P1-09 | A fresh clone reaches a working chat by following the README |

Waves:

1. P1-01 alone.
2. P1-02, P1-03 and P1-06 in parallel.
3. P1-04, P1-05, P1-07 and P1-08 in parallel as their blockers close.
4. P1-09, then P1-10 and P1-11 in parallel.

If P1-02 finds the link slower than one round trip per 100 ms, keep going and record the figure. The protocol tolerates a slow link; only streaming smoothness changes.

### Stretch: voice input

Push-to-talk is a stretch goal that follows Phase 1: the iPod records, and the host transcribes. The hardware supports recording, because the stock Voice Memos feature takes audio from a headset mic on the 3.5 mm jack ([Softpedia](https://news.softpedia.com/news/iPod-nano-7G-How-to-Use-Voice-Memos-298796.shtml)). The SDK has no capture API, so the work is reverse engineering. On-device speech recognition stays out of scope.

| ID | Slice | Lane | Blocked by | Accept when |
| --- | --- | --- | --- | --- |
| V-01 | Recording study: where Voice Memos saves files and in what format, whether an app can read them with `hb_fs`, and a static search for the OS recorder routines | research, device | Phase 1 done | `docs/voice.md` states the file path, the format and the recommended route |
| V-02 | Route A, read the file: the app detects a new recording and sends it to the host | app | V-01 | A memo recorded in the stock app arrives intact on the host |
| V-03 | Route B, call the recorder: start and stop capture inside the app with a hold-to-talk button | app, device | V-01 | Hold, speak and release yields an audio buffer without leaving the app |
| V-04 | Audio transfer: `AUDIO_DATA` and `AUDIO_END` frames, device to host, with a size cap | host, app | V-01 | A 10-second clip transfers with a matching checksum |
| V-05 | Host transcription: a pluggable speech-to-text backend, with the transcript shown on the iPod before it is sent as a `PROMPT` | host | V-04 | A spoken prompt gets a Claude reply end to end |

- Try route A first. Start route B only if V-01 identifies the recorder routines with confidence, and apply the Phase 2 reverse-engineering rules to it.
- These issues open when Phase 1 closes. They run alongside the Phase 2 spikes and do not block them.
- Human ask: a wired headset with an inline mic for the 3.5 mm jack. The Lightning EarPods mic is untested.

## Phase 2: Bluetooth

Bluetooth is a reverse-engineering problem with no SDK support, so Phase 2 opens with parallel spikes and a decision gate. It may end in a documented no-go.

What is known:

- The stock firmware pairs with Bluetooth audio devices, so a full host stack is present in the OS image.
- NanoApps already patches that stack once. `system/silver_resident/bluetooth_fix.c` rewrites a timestamp routine at `0x082b2bd6`, which shows the code is locatable and patchable.
- Reverse-engineering helpers exist in `ports/radioplus/re/` and `tools/analyze_nano7_firmware.py`.
- Upstream warns against sending HCI commands beneath the running stack. HCI is flow-controlled, and a foreign command can stall the OS command queue.

### Candidate routes

| Route | Idea | Evidence it could work | Main risk |
| --- | --- | --- | --- |
| B1 | Call the OS stack's own objects to open a data channel (L2CAP, RFCOMM or GATT) to a peer | Upstream located the tuner object's vtable the same way | Large effort. A slot whose meaning is guessed wrong can crash the device. |
| B2 | Use raw HCI beneath the stack, for example LE advertising and scanning as a datagram link | HCI framing is documented in `ports/radioplus/core/fmcmd.h` | The upstream warning. Viable only if the OS stack can be quiesced first. |
| B3 | Stay inside stock profiles: iPod to host as audio tones over A2DP, host to iPod as AVRCP commands read through `hb_media_state` | `hb_audio` and `hb_media` exist | Very low bit rate. Whether sound effects route to Bluetooth is unverified. |

The peer is the host's Bluetooth adapter first. An ESP32 that relays to the daemon over Wi-Fi is an optional later step.

### Decision gate

Go when one route shows all four on the real device. Otherwise record no-go, and Phase 2 closes with the write-up as its deliverable.

- 1 KB transferred each way with an integrity check.
- At least 50 bytes per second sustained toward the iPod.
- Thirty minutes without stalling Bluetooth audio or the UI.
- Recovery after the app exits and relaunches.

### Slices

| ID | Slice | Lane | Blocked by |
| --- | --- | --- | --- |
| P2-01 | Map the Bluetooth stack by static analysis only; write `docs/bluetooth/MAP.md` | research | Phase 1 done |
| P2-02 | Route B1 spike | research, device | P2-01 |
| P2-03 | Route B3 spike | research, device | Phase 1 done |
| P2-04 | Route B2 desk study, with no device injection | research | P2-01 |
| P2-05 | `docs/bluetooth/DECISION.md`, labelled `needs-human` | research | P2-02, P2-03, P2-04 |
| P2-06 | Device Bluetooth transport behind the Phase 1 transport interface | app | P2-05 |
| P2-07 | Host peer using the platform Bluetooth API | host | P2-05 |
| P2-08 | Untethered acceptance run and battery-life measurement | device | P2-06, P2-07 |
| P2-09 | Optional ESP32 bridge | host | P2-08 |

### Rules for reverse engineering

- Analysis is read-only by default.
- Any patch to OS code follows the `bluetooth_fix.c` pattern: verify the original bytes, write with interrupts off, invalidate the cache, and make it idempotent.
- Record every address in `MAP.md` with the evidence for its meaning.
- Do not commit firmware binaries or disassembly listings. Record addresses and behaviour only.

## Verification

Every PR carries evidence from the highest tier it can reach. Device tiers queue behind the device lock.

| Tier | What runs | Device | Evidence on the PR |
| --- | --- | --- | --- |
| T0 Build | `./start build claude` and CI | no | CI link and the printed image size |
| T1 Host | `ncproto` unit tests; daemon tests against the fake device and mock backend | no | Test output |
| T2 Harness | A `./start run` harness that exercises the mailbox with no UI and no tap | yes | Trace output |
| T3 End to end | Install, launch, inject a prompt, `hb_screenshot_take()`, `./start pull media` | yes | Screenshot, trace, daemon log |
| T4 Soak | Twenty scripted exchanges plus the fault cases | yes | Summary table |

The QA agent cannot see the screen, so the pulled screenshot is the proof. QA reads the PNG and checks it against the transcript the daemon logged.

Device job procedure:

1. Take the lock.
2. Save `./start trace` before the run.
3. Run the job.
4. Save `./start trace` after the run and attach both.
5. Release the lock, even on failure.

Failure handling:

- **Hang.** Run `./start reboot` once. If the device is still unresponsive, label `needs-human` and stop all device work.
- **Install I/O errors.** Run `./start fsck`, then retry once.
- **Stuck UI after an app exits.** A tap may be needed before the OS recovers. Add it to the next batched ask.

The `DEBUG_INJECT` frame exists so that T3 and T4 need no typing. Tap-free launch is a P1-08 research item; until it lands, launching the app is the one physical step per test session.

## Safety rails

These are hard limits, and no issue or PR may relax them.

- **No firmware work.** Never run `./start firmware` and never modify `firmware/`. Flashing is human-only.
- **No stray RAM writes.** The host writes only to a host-owned mailbox page, and only after re-reading the device header and matching its magic and nonce. A write to a stale address corrupts the OS heap.
- **No OS patches in Phase 1.** Phase 2 patches follow the reverse-engineering rules and need a recorded decision.
- **No HCI injection on the device** without the Phase 2 decision recording why it is safe.
- **Clean disconnects.** Always `./start eject` before a cable change. Run `./start fsck` only after install I/O errors.
- **User data stays untouched.** App data lives under `/Data/NanoClaude`. Never delete or rewrite media on the iPod.
- **No secrets** in the repo, issues, logs or on the iPod. API keys stay in the host environment.
- **Fork only.** PRs target the fork. Opening a PR against nfzerox/NanoApps is a human decision.
- **Size budget.** Keep the app image under 400 KB and check the size the build prints.
- **Git hygiene.** Never force-push `main` and never bypass CI.

## Kickoff prompt

Paste this into a Claude Code session opened at the root of the fork, on the machine the iPod is cabled to.

```text
You are the orchestrator for NanoClaude. Read HANDOFF-nanoclaude.md in full before acting.

1. Verify the Ground truth section against the current tree. Record any drift in docs/DECISIONS.md.
2. Check the Human pre-flight list. Put anything missing in one needs-human issue, then carry on with work that does not depend on it.
3. Create the labels, the milestones (Phase 1, Phase 2 gate, Phase 2), the pinned Status issue, and every Phase 1 issue. Each issue must satisfy the issue contract.
4. Dispatch every unblocked issue to an implementer subagent in its own git worktree, in parallel, using the implement-issue skill. Send each PR to a fresh-context reviewer (review-pr) and then a fresh-context QA agent (qa-pr). Merge on green.
5. Route every action that touches the iPod through one device runner holding the device lock.
6. Follow the autonomy rules. Do not stop to ask questions. Decide, record, continue. Escalate only for the listed cases, and keep unblocked lanes moving while you wait.
7. Never break a safety rail.

Keep going until the Phase 1 milestone is closed or every open issue is needs-human. Then create the voice input stretch issues and the Phase 2 spike issues, and run the spikes to the decision gate. Stop at the gate and summarise the options in the Status issue.
```

For the daemon's Claude backend, the implementer should confirm the current headless and streaming options with `claude --help` instead of assuming flag names.
