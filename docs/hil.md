# Hardware-in-the-loop jobs (P1-08, #8)

`tools/hil.py` turns every device job into one command that takes the device lock, saves a trace before and after, runs the job, and releases the lock on every exit path. This page says how to run a job, what order of device states each job follows and why, how failures are handled, and what is known about launching and closing an app with no tap.

## Quick start

```sh
python3 -m unittest tools/test_hil.py                       # no device
python3 tools/hil.py status                                  # lock, app state, halt flag; no device
python3 tools/hil.py exchange --selftest --blog 8-hil-selftest
python3 tools/hil.py exchange --prompt "Say hello in five words." --backend mock --blog 9-mock
```

`--blog SLUG` saves everything into a new folder `blog-media/device/<UTC timestamp>-SLUG/` beside the main checkout and adds one line per file to `blog-media/INDEX.md`. Use `--out DIR` instead for any other folder. Either way the folder must be new or empty; `hil.py` never overwrites or deletes a file. stdout carries only the JSON summary; the output of every step goes to stderr and to a file in the folder.

Do not wrap `hil.py` in `tools/devlock.py`: `hil.py` takes the same lock itself and would wait forever on its own wrapper.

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
| `status` | Prints the lock holder, the app state and the halt flag. Touches no device. | |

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

- When it launches an app it writes "app open" to a state file next to the lock (`/tmp/nanoapps-device.lock.hil-state`); `close`, `--close-app` and a reboot clear it. An unreadable state file counts as "app open".
- While that is set, every trace is read through the ejected-state read path: `hil.py _ring`, which reads the boot report and the ring with `tools/macos/nclink_sg` (`R` commands only, the read path `tools/nclink_bench.py` uses) under the job's lock. `./start trace` is never run then.
- While that is set, any `./start` command that loads media is refused, and `pull`, `install` and `exchange` refuse to start unless `--close-app` is given, which closes the app with `./start remount` first.
- `inject` and `screenshot` refuse to start unless the state file says an app is open.

The state file only knows about launches made by `hil.py`. An app launched by hand, or by a bare `./start install --launch`, is invisible to it; close such an app with `hil.py close` before running other jobs.

### `exchange --selftest`

| Step | Command | iPod state after the step |
| --- | --- | --- |
| 0 | Take the lock. `./start build claude` with `NC_SELFTEST=1 NC_TRANSPORT=echo`. Refuse unless `apps/claude/build/claude.hbapp` contains `Self-test`. | Connected, mounted (unchanged) |
| 1 | Before-trace: `./start trace 256` → `trace-before.txt` | Connected |
| 2 | `./start install claude --launch` (same variables) → `install.txt`; on an I/O error, `./start fsck` and one retry. Check the image did not change. Record "app open". | Ejected, Home Screen refreshing |
| 3 | Poll the ring every 2 s through the ejected read until a `LAUNCH` newer than the before-trace appears (limit 60 s) → `ring-after-launch.txt` | Ejected, app open |
| 4 | Poll the ring (ejected read, every 2 s, up to `--selftest-wait`, 45 s) until the app logs a new `NCSHOT`: it injects its own prompt about 2 s after launch, echoes the reply and calls `hb_screenshot_take()`, then logs `NCSHOT 1` (`NCSHOT 0` if the capture failed, which fails the job) | Ejected, app open |
| 5 | Wait `--settle` (5 s) so the capture is on disk before the volume is taken away | Ejected, app open |
| 6 | Ejected ring read → `ring-after-exchange.txt` | Ejected, app open |
| 7 | `./start remount` → `remount.txt`. Record "app closed". | Connected, mounted; app closed (unloaded at the next eject) |
| 8 | `./start pull media --out DIR/media` → `pull.txt` | Connected |
| 9 | After-trace: `./start trace 256` → `trace-after.txt` (should show `XEXIT` twice; the app's own teardown entry `NCEXIT` is not there yet, see below) | Connected (volume unmounted by the read) |
| 10 | Release the lock; write `summary.json`; print it | |

### `exchange --prompt TEXT --backend B`

`hil.py` always passes both build options for `apps/claude` explicitly, because the Makefile's default transport changes when #7 lands (echo today, USB after #7). The daemon variant is the same as above, except step 0 builds with `NC_SELFTEST=0 NC_TRANSPORT=usb` and refuses an image that contains `Self-test`, and step 4 runs the daemon (`--inject TEXT --screenshot --exit-after-end`) in the ejected state, with its JSON-lines transcript in `daemon.log`; any `NCSHOT` the app logs is recorded in the summary (`ncshot_in_ring`). The USB transport (#7) and the daemon (#4) must have merged for this variant to build and run.

### On failure

If a step fails after the app was opened, cleanup runs `./start remount` (closing the app the only tap-free way), then `./start pull media` (skipped after Ctrl-C), then the after-trace, then releases the lock. Without an open app, cleanup is only the after-trace. Signals that arrive during cleanup are ignored; every cleanup step has a timeout.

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

These follow the handoff (Verification, failure handling).

- **Hang.** Any failed or timed-out device step is followed by a probe: a read of the boot report through the ejected path, then through `./start peek` if no app is open. If the iPod answers, the job fails normally (exit 1). If it does not, that is a hang: `hil.py` runs `./start reboot` once, probes again, saves the after-trace if the iPod now answers, and stops with exit 3 and a message saying what happened. If the iPod still does not answer, it writes `/tmp/nanoapps-device.lock.hil-halt` and refuses every later device job (exit 4) until a human has checked the iPod and removed that file. The issue gets `needs-human`; all device work stops.
- **Install I/O error.** If `./start install` fails with an I/O error (`Input/output error`, `Read-only file system`, errno 5 or 30), `hil.py` runs `./start fsck` and retries the install once. Other install failures do not run `fsck`.
- **Stuck UI after an app exits.** Not seen with the tap-free exit (below). If it happens, the after-trace of that job is the evidence; add the tap to the next batched ask.

Exit status: 0 ok, 1 job failed, 2 refused argument or state, 3 hang, 4 device work halted, 75 lock not obtained, 128 + N on signal N.

## Safety rails

- `hil.py` can only run the `./start` subcommands `build`, `install`, `trace`, `remount`, `eject`, `pull`, `reboot`, `fsck` and `peek`. It never runs `./start firmware`, and it refuses any app or path argument that names or resolves under `firmware/` (a symlinked app directory included).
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
5. On a failure, does the probe's ejected read work while the iPod is in Connected mode, or does it fall back to `./start peek` every time? (It only runs after a failure.)

## Device check (issue #8)

Run by the device runner, from a checkout that contains this PR and `apps/claude` (PR #15):

```sh
python3 -m unittest tools/test_hil.py tools/test_devlock.py tools/test_nclink_bench.py tools/test_nclink_sg.py
python3 tools/hil.py status
python3 tools/hil.py exchange --selftest --blog 8-hil-selftest
```

Expect exit 0 after about two minutes, a Finder window from the pull, and a summary with `"ok": true`, `screenshot` under `.../media/screenshots/`, both traces, `launch.autolaunch_before_launch` true, `launch.tap_before_launch` false, `ncshot.ok` true, `ncshot_in_ring` `[1]` and `xexit_after_close` 2. Any older screenshots of the owner's still on the iPod come back in `media/` too. Attach the summary, the screenshot and both traces to the PR. Once #4 and #7 have merged, also run `python3 tools/hil.py exchange --prompt "Say hello in five words." --backend mock --blog 8-hil-mock`.
