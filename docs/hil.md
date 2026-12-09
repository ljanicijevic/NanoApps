# Hardware-in-the-loop jobs (P1-08, #8)

`tools/hil.py` turns every device job into one command that takes the device lock, saves a trace before and after, runs the job, and releases the lock on every exit path. This page says how to run a job, what order of device states each job follows and why, how failures are handled, and what is known about launching and closing an app with no tap.

## Quick start

```sh
python3 -m unittest tools/test_hil.py                       # no device
python3 tools/hil.py status                                  # lock, app state, halt flag; no device
python3 tools/hil.py exchange --selftest --blog 8-hil-selftest
python3 tools/hil.py exchange --prompt "Say hello in five words." --backend mock --blog 9-mock
```

`--blog SLUG` saves everything into a new folder `blog-media/device/<UTC timestamp>-SLUG/` beside the main checkout (with `-2`, `-3`, ... appended if two jobs pick the same name in the same second) and adds one line per file to `blog-media/INDEX.md`. Use `--out DIR` instead for any other folder; it must be new, or exist and be empty. The folder is claimed atomically before the lock is taken (created with `mkdir`, then `commands.log` created with `O_EXCL`), so a second job given the same folder is refused at once (exit 2), and it is checked again after the lock is acquired. `hil.py` never overwrites or deletes a file. stdout carries only the JSON summary; the output of every step goes to stderr and to a file in the folder.

Do not wrap `hil.py` in `tools/devlock.py`: `hil.py` takes the same lock itself and would wait forever on its own wrapper. It detects this (a descriptor it inherited is open on the lock file) and refuses with exit 2.

Before anything touches the device, every job builds (or checks) the ejected-path reader `tools/macos/nclink_sg`; a failure there is a tool error (exit 5) with nothing launched. Jobs that build (`install`, `exchange`) also run the read-only `./start deps --check` and a check that `python3` has `pyelftools` and `Pillow`, and refuse (exit 5) if anything is missing, because `./start build` and `./start install` install missing dependencies with Homebrew or pip, unasked, when there is no terminal. `tools/macos/ipod_sg_raw` alone is not counted as missing: `./start` builds it with `xcrun` on first use and installs nothing.

## Subcommands

| Command | What it does | Options |
| --- | --- | --- |
| `exchange` | Builds and installs `apps/claude` with `--launch`, waits for the launch, runs one exchange, closes the app, pulls media, and prints a JSON summary with the screenshot, both traces and the daemon log. | `--prompt TEXT` and `--backend mock\|claude\|api` (default `mock`) and `--timeout S` (daemon, default 120), or `--selftest` (echo self-test build, no daemon) with `--selftest-wait S` (longest wait for the app's `NCSHOT`, default 45). `--settle S` (default 5), `--close-app`. |
| `install APP` | `./start build APP`, then `./start install APP`. | `--launch`, `--selftest` and `--transport echo\|usb` (claude only), `--close-app`. |
| `inject TEXT` | Runs the daemon with `--inject TEXT --exit-after-end` against the open app. | `--backend` (default `mock`), `--timeout`, `--screenshot`. |
| `screenshot` | One short exchange, then the screenshot frame (the daemon contract sends that frame only after `END`). The capture stays on the iPod until `pull`. | `--prompt` (default "Screenshot check."), `--backend` (default `mock`), `--timeout`. |
| `pull` | `./start pull media --out DIR/media`. | `--close-app`. |
| `trace` | Saves the trace ring once: `./start trace N` when no app is open, the ejected-state read when one is. | `--n N` (default 256). |
| `close` | Closes the open app with `./start remount`. | |
| `status` | Prints the lock holder, the app state, the halt flag and the reboot marker. Touches no device. | |

Every device subcommand also takes `--out DIR` or `--blog SLUG` (one is required), `--ref TEXT` (the Issue/PR column of `INDEX.md`; derived from the slug by default), and `--lock-wait S`.

The daemon is started exactly as issue #8's contract says, with the repo's `host/` on `PYTHONPATH`:

```text
python3 -m nanoclaude run --backend B [--inject TEXT] [--screenshot] --exit-after-end --timeout S --log DIR/daemon.log
```

`hil.py` defaults to `--backend mock` so that no job calls Claude unless asked to.

## Device states, and the ordering rule

Facts from `docs/link.md` (measured on the device in #2) that decide the order:

- The iPod rests in Connected mode (mass storage, volume mounted). The app cannot run there.
- `./start install APP --launch` ejects the iPod; the resident then launches the app with no tap, about 10 s after the install returns.
- The daemon talks to the app in the ejected state.
- Anything that loads the iPod's media puts it into Connected mode, and that closes the app (the exit handler fires twice; the app is unloaded at the next eject). On macOS that includes `./start trace` and `./start peek` (both read through Connected mode), `pull`, `install`, `fsck`, `eject` and `remount`.
- `./start remount` is the only tap-free exit found. It also mounts the volume, so `pull` can run.

So the rule is: **while an app is open, nothing may put the iPod into Connected mode except the deliberate close.** `hil.py` enforces it:

- Before it starts `./start install --launch` it writes "app open" (marked `pending`) to a state file next to the lock (`/tmp/nanoapps-device.lock.hil-state`); see "The launch window" below. `close`, `--close-app` and a successful reboot clear it. An unreadable or unparseable state file, or one with more than one link or another owner, counts as "app open".
- While that is set, every trace is read through the ejected-state read path: `hil.py _ring`, which reads the boot report and the ring with `tools/macos/nclink_sg` (`R` commands only, the read path `tools/nclink_bench.py` uses) under the job's lock. `./start trace` is never run then.
- While that is set, any `./start` command that loads media is refused, and `pull`, `install` and `exchange` refuse to start unless `--close-app` is given, which closes the app with `./start remount` first.
- `inject` and `screenshot` refuse to start unless the state file says an app is open.

The state file only knows about launches made by `hil.py`. An app launched by hand, or by a bare `./start install --launch`, is invisible to it; close such an app with `hil.py close` before running other jobs.

### `exchange --selftest`

| Step | Command | iPod state after the step |
| --- | --- | --- |
| 0 | Take the lock. `./start build claude` with `NC_SELFTEST=1 NC_TRANSPORT=echo`. Refuse unless `apps/claude/build/claude.hbapp` contains `Self-test`. | Connected, mounted (unchanged) |
| 1 | Before-trace: `./start trace 256` → `trace-before.txt` | Connected |
| 2 | Record "app open (pending)". `./start install claude --launch` (same variables) → `install.txt`; on an I/O error, `./start fsck` and one retry. Record "app open". Check the image did not change. | Ejected, Home Screen refreshing |
| 3 | Poll the ring every 2 s through the ejected read until a `LAUNCH` newer than the before-trace appears (limit 60 s) → `ring-after-launch.txt` | Ejected, app open |
| 4 | Poll the ring (ejected read, every 2 s, up to `--selftest-wait`, 45 s) until the app logs a new `NCSHOT`: it injects its own prompt about 2 s after launch, echoes the reply and calls `hb_screenshot_take()`, then logs `NCSHOT 1` (`NCSHOT 0` if the capture failed, which fails the job) | Ejected, app open |
| 5 | Wait `--settle` (5 s) so the capture is on disk before the volume is taken away | Ejected, app open |
| 6 | Ejected ring read → `ring-after-exchange.txt` | Ejected, app open |
| 7 | `./start remount` → `remount.txt`. Record "app closed". | Connected, mounted; app closed (unloaded at the next eject) |
| 8 | `./start pull media --out DIR/media` → `pull.txt` | Connected |
| 9 | After-trace: `./start trace 256` → `trace-after.txt` (should show `XEXIT` twice; the app's own teardown entry `NCEXIT` is not there yet, see below). If `./start trace` refuses the ring's address (it rejects a ring at or above `0x0A000000`), the ring is read through `hil.py _ring` instead and the summary says so (`trace_after_via`). | Connected (volume unmounted by the read) |
| 10 | `./start remount`, so the job ends as device jobs expect to find the iPod (summary `end_state`) | Connected, mounted |
| 11 | Write `summary.json` and the `INDEX.md` lines, print the summary, release the lock | |

### `exchange --prompt TEXT --backend B`

`hil.py` always passes both build options for `apps/claude` explicitly, because the Makefile's default transport changes when #7 lands (echo today, USB after #7). The daemon variant is the same as above, except step 0 builds with `NC_SELFTEST=0 NC_TRANSPORT=usb` and refuses an image that contains `Self-test`, and step 4 runs the daemon (`--inject TEXT --screenshot --exit-after-end`) in the ejected state, with its JSON-lines transcript in `daemon.log`; any `NCSHOT` the app logs is recorded in the summary (`ncshot_in_ring`). The USB transport (#7) and the daemon (#4) must have merged for this variant to build and run.

### The launch window

`./start install APP --launch` writes `/Apps/.autolaunch`, prints `Auto-launch armed`, then ejects; the app starts about 10 s later. So that a running app is never left with no record, `hil.py` writes "app open (pending)" before the install starts and runs that install as a step allowed while the record is set. Every way out of that window:

| How the window ends | Record afterwards | What else happens |
| --- | --- | --- |
| Install succeeds | open | `install --launch`: the job ends here with the app open. `exchange`: carries on. |
| Install fails, and no attempt printed `Auto-launch armed` | closed ("install failed before arming the launch") | nothing was armed, so nothing to close |
| Install fails after `Auto-launch armed` (for example the eject failed) | open, then closed | cleanup closes the app with `./start remount` |
| Install times out, or a signal (Ctrl-C, SIGTERM, SIGHUP) stops it | open, then closed | the step is stopped; cleanup closes the app with `./start remount` |
| `hil.py` is SIGKILLed during the install | open (pending) | the install child keeps the lock and may finish the launch; the next job sees "app open" and refuses Connected-mode work until `hil.py close` or `--close-app` |
| The image changed during the install, or `LAUNCH` never appears | open, then closed | cleanup closes the app with `./start remount` |
| A cleanup `./start remount` fails | stays open | the next job refuses Connected-mode work |

### On failure

| Subcommand | Cleanup when the job fails |
| --- | --- |
| `exchange` | If this job recorded the app open: `./start remount`, then `./start pull media` (skipped after a signal). Then the after-trace and the end-state remount. |
| `install --launch` | If this job recorded the app open: `./start remount`. Then the after-trace and the end-state remount. On success the app is left open and recorded open. |
| `install`, `pull`, `close`, `trace` | The after-trace (none for `trace`) and the end-state remount. |
| `inject`, `screenshot` | The after-trace through the ejected read; the app stays open, since these jobs did not open it. |

Signals that arrive during cleanup are ignored; every cleanup step has a timeout. After a hang or an inconclusive probe (below) no cleanup step runs except, when the iPod answers again after a reboot, the after-trace.

## Output folder

| File | Contents |
| --- | --- |
| `summary.json` | What stdout printed: `ok`, `exit`, `error`, `screenshot` (newest PNG), `screenshots`, `trace_before`, `trace_after` and how each was read, `daemon_log`, `launch` (`seen_after_s`, `autolaunch_before_launch`, `tap_before_launch`), `ncshot` (self-test: `seen_after_s`, `ok`), `ncshot_in_ring`, `xexit_after_close`, `image`, `steps` (each with exit status and seconds), `rebooted`. |
| `commands.log` | Every command with its UTC time, exit status and duration. |
| `trace-before.txt`, `trace-after.txt` | The two traces. |
| `ring-after-launch.txt`, `ring-after-exchange.txt` | Ring reads made while the app was open. |
| `build.txt`, `install.txt`, `daemon.txt`, `remount.txt`, `pull.txt`, ... | The output of each step. |
| `daemon.log` | The daemon's transcript of frames. |
| `media/screenshots/*.png`, `media/originals/*.bmp` | What `./start pull media` brought back. |

`./start pull media` moves every capture off the iPod, including any older screenshots of the owner's at the volume root, so they land in this folder too. The self-test screenshot arrives as `media/originals/screenshotNNNN.bmp` and `media/screenshots/screenshotNNNN.png`. On macOS `pull` also runs `open` on its output folder, which pops a Finder window every time; `./start` has no option to suppress that, so expect it (it is harmless).

## Locking

`hil.py` holds an `fcntl.flock` on `/tmp/nanoapps-device.lock` (`NANOAPPS_DEVICE_LOCK` overrides it) for the whole job, through `tools/devlock.py`'s `acquire`. A second job waits for it (or, with `--lock-wait S`, exits 75 after S seconds). Each step runs in its own process group and inherits the locked descriptor, as under `devlock.py`, so a step that outlives a killed `hil.py` keeps the lock until it exits. On a timeout or a signal the step's group gets SIGTERM, then SIGKILL after 5 s, before anything else runs.

## Failure handling

These follow the handoff (Verification, failure handling). A reboot of a healthy iPod is a real cost to the owner, so `hil.py` separates "a host tool failed" from "the iPod does not answer", and reboots only when two independent read paths agree.

**Tool failures.** The ejected-path reader (`hil.py _ring`) exits 5 when the helper could not be built or did not start (for example `xcrun` failing, or `auto` not finding the iPod). A failed helper pre-build, a missing dependency, or a reader that fails as a tool on every poll of a launch or `NCSHOT` wait, ends the job with exit 5 and no reboot. Single reader failures during a poll (a blip during the Home refresh) are retried until the wait's limit.

**Diagnosis after a failed or timed-out device step:**

| Step | Probe | Result |
| --- | --- | --- |
| 1 | Boot-report read through the ejected path, up to 3 attempts 10 s apart | any attempt answers: the iPod is fine; the job fails with its own error (exit 1) |
| 2 | If an app is (or may be) open: `./start remount` to close it | a failure is recorded; continue |
| 3 | `./start peek 0x86c9b84 0x40` (independent of the helper), up to 3 attempts 10 s apart | any attempt shows the boot report: the iPod is fine; exit 1, no reboot |
| 4a | Steps 1 and 3 both failed, and step 1's failures were real reads that got no answer | **hang**: the reboot procedure below |
| 4b | Step 3 failed, but every step 1 attempt was a tool failure | **inconclusive** (exit 6): not rebooted; the halt file is written so a human looks |

**Reboot procedure (one reboot per human check).** If `/tmp/nanoapps-device.lock.hil-rebooted` exists, a reboot has already happened since a human last checked: `hil.py` does not reboot again, writes the halt file and exits 3. Otherwise it writes that marker first, runs `./start reboot` once, records the app closed only if the reboot returned 0 (otherwise the state is "unknown", which counts as open), probes again (steps 1 and 3), saves the after-trace if the iPod answers, and stops with exit 3. If the iPod still does not answer it writes the halt file. Later jobs may still run while the marker exists; they just cannot reboot.

**Halt.** While `/tmp/nanoapps-device.lock.hil-halt` exists every device job refuses (exit 4), including a job that was already waiting for the lock when the file appeared (it is checked again after the lock is acquired). The issue gets `needs-human`; all device work stops. A human clears both files (the halt file and the reboot marker) after checking the iPod.
- **Install I/O error.** If `./start install` fails with an I/O error (`Input/output error`, `Read-only file system`, errno 5 or 30), `hil.py` runs `./start fsck` and retries the install once. Other install failures do not run `fsck`.
- **Stuck UI after an app exits.** Not seen with the tap-free exit (below). If it happens, the after-trace of that job is the evidence; add the tap to the next batched ask.

Exit status: 0 ok, 1 job failed, 2 refused (argument, state, folder, or running under `devlock.py`), 3 hang, 4 device work halted, 5 tool failure, 6 inconclusive probe (no reboot), 75 lock not obtained, 128 + N on signal N (also while waiting for the lock).

## Safety rails

- `hil.py` can only run the `./start` subcommands `build`, `deps` (only as `deps --check`), `install`, `trace`, `remount`, `eject`, `pull`, `reboot`, `fsck` and `peek`. It never runs `./start firmware`, and it refuses any app or path argument that names or resolves under `firmware/` (a symlinked app directory included).
- `pull` always passes `--out` into the job folder; an `--out` under `~/Desktop` is refused.
- It writes no RAM. The ejected-path reader issues reads only; writes are the daemon's, behind its own guard.
- Before installing a self-test build it checks that the packed image really is one, and the reverse for a normal build, so a stale image cannot be installed by mistake.

## Tap-free launch study

**Status: written from device runs made before `hil.py` existed, not from a run of `hil.py`:** the measurements in `docs/link.md` (#2: three launches of `apps/nclink` in the spike and two in its QA) and the QA of PR #15 (three launches of `apps/claude`, evidence in `blog-media/device/20261208T232848Z-pr15-app-shell-qa/`), all on the real iPod on 8 Dec 2026. The device check of this issue, run later by the device runner, adds evidence; the open questions below say what to look for.

**Does `./start install APP --launch` start the app with no tap?** Yes, 8 of 8 (5 of `apps/nclink` in #2, 3 of `apps/claude` in PR #15's QA). `install` writes `/Apps/.autolaunch` with the app's bundle id and ejects. After the Home Screen's USB-return refresh the resident logs `AUTOLN` then `LAUNCH`, with no `HBTAP` before them, and the app's heartbeat was running about 10 s after the install returned. In PR #15's QA the self-test had logged `NCWIDGET` and `NCSHOT 1` and its screenshot was on the volume when `./start remount` ran 48 s after the install returned. The resident deletes `.autolaunch` before launching, so it is one-shot. `hil.py` records `autolaunch_before_launch` and `tap_before_launch` from the ring for every launch.

**What happens after the app exits?** The only tap-free exit is entering Connected mode (`./start remount`, or any command that loads media). The trace shows `XEXIT` twice; the frame callback stops at the first. The app stays loaded but stopped until the next eject, when Home's refresh logs the app's own unload work (`NCEXIT` for `apps/claude`, `NCLKFREE` for `apps/nclink`), `UNLOAD` and `APPCAT`. So an after-trace taken right after `./start remount` shows `XEXIT` twice but not yet `NCEXIT`; that appears in the next job's traces, after its install ejects. In #2 and in PR #15's QA the iPod then reached the Home Screen with no tap (PR #15 run 3: `./start eject` after the remount, then `NCEXIT`, `UNLOAD`, `APPCAT`) and accepted further installs and launches. An exit by a Home Screen swipe or button was not measured, because it needs a tap.

**Which steps in a test session still need a physical tap?** None of the steps `hil.py` runs: launch is `--launch`, input is `DEBUG_INJECT` or the self-test, the screenshot is the debug frame or the self-test's `hb_screenshot_take()`, and exit is `./start remount`. Known cases that may still need a tap: recovering a UI that is stuck after a crash (not seen so far), and anything after a reboot, because `--launch` is armed per install (`hil.py` reinstalls rather than relaunching).

Open questions for the device runner:

1. Does `exchange --selftest` see `LAUNCH` within 60 s, and does `launch.seen_after_s` match the roughly 10 s measured in #2?
2. How long after `LAUNCH` does `NCSHOT 1` appear (`ncshot.seen_after_s`), and is the 5 s settle enough for the BMP to be complete on the volume?
3. Does `trace-after.txt` show `XEXIT` twice (`xexit_after_close` = 2) and no `HBTAP`?
4. Does the next job's before-trace show `NCEXIT`, `UNLOAD` and `APPCAT` from this job's app, with no tap?
5. On a failure, does the probe's ejected read work while the iPod is in Connected mode, or does it report a tool failure and leave the decision to `./start peek` every time? (It only runs after a failure.)
6. Does the trace ring stay below `0x0A000000` after a reboot? If not, `trace_before_via` says `fallback`, and the fallback's ejected read in Connected mode is untested.
7. `./start pull` pops a Finder window; the job ends with the volume mounted (`end_state`).

## Device check (issue #8)

Run by the device runner, from a checkout that contains this PR and `apps/claude` (PR #15):

```sh
python3 -m unittest tools/test_hil.py tools/test_devlock.py tools/test_nclink_bench.py tools/test_nclink_sg.py
PATH="$HOME/.cargo/bin:$PATH" ./start deps --check     # read-only; only tools/macos/ipod_sg_raw may be missing
python3 tools/hil.py status                              # halted and reboot_marker must be false
PATH="$HOME/.cargo/bin:$PATH" python3 tools/hil.py exchange --selftest --blog 8-hil-selftest
```

Run `hil.py` directly, not under `tools/devlock.py`. Have `cargo` on `PATH` (Rust is in `~/.cargo/bin`), or the dependency check refuses.

Expect exit 0 after about two minutes, a Finder window from the pull, and a summary with `"ok": true`, `screenshot` under `.../media/screenshots/`, both traces, `launch.autolaunch_before_launch` true, `launch.tap_before_launch` false, `ncshot.ok` true, `ncshot_in_ring` `[1]`, `xexit_after_close` 2 and `end_state` "Connected mode, volume mounted". Any older screenshots of the owner's still on the iPod come back in `media/` too. Attach the summary, the screenshot and both traces to the PR. Once #4 and #7 have merged, also run `python3 tools/hil.py exchange --prompt "Say hello in five words." --backend mock --blog 8-hil-mock`.
