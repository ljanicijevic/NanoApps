# NanoClaude demo runbook (branch `mvp-demo`)

The exact, ordered commands for the first run on the real iPod and for the
demo. Written before any of this branch had touched hardware: every expected
value below comes from the code on this branch, the fake device, and the
PR #15 QA run on this iPod
(`blog-media/device/20261208T232848Z-pr15-app-shell-qa/`).

## Rules that apply to every step

- **Every device command runs under `tools/devlock.py`**, one at a time.
  The daemon and `tools/ncmb_preflight.py` count as device commands.
- **Never `./start trace` or `./start peek` while the app is open.** On macOS
  they put the iPod into Connected mode, which closes the app. Use
  `tools/ncmb_preflight.py`, which reads through the ejected-state command.
- **Stop the daemon (Ctrl-C, wait for the prompt) before any `./start`
  command.** The daemon holds the device lock and the helper holds exclusive
  SCSI access, so `./start remount` would otherwise wait forever.
- **Never `./start firmware`, never touch `firmware/`.**
- If any step says STOP, stop: do not start the daemon. Collect evidence with
  the close-out steps (A12 to A14) and report.
- `./start pull media` *moves* every capture off the iPod, the owner's own
  screenshots included. They end up in the `--out` folder.

## 0. Preparation (no device)

In a checkout of `mvp-demo`, with the `lvgl` and `tools/dependencies/fontawesome`
symlinks in place (never committed):

```sh
cd <checkout of mvp-demo>
git log --oneline -1                     # note the commit in the run notes
RUN=/Users/luka/nanoclaude/blog-media/device/$(date -u +%Y%m%dT%H%M%SZ)-mvp-demo-first-run
mkdir -p "$RUN"
# A function, not a variable: zsh does not split "$DL" into words.
dl() { python3 tools/devlock.py "$@"; }
# Logs each device command with UTC times and its exit code, as the PR #15 QA did.
run() { echo "$(date -u +%FT%TZ) START $*" >> "$RUN/commands.log"; "$@"; rc=$?;
        echo "$(date -u +%FT%TZ) END   rc=$rc" >> "$RUN/commands.log"; return $rc; }

# Host checks (all must pass; a few minutes).
make -C lib/ncproto clean test
make -C lib/ncproto shared && python3 -m unittest discover -s host/tests -t host
make -C apps/claude/tests test
PYTHONPATH=host python3 -m unittest tools/test_ncmb_preflight.py

# The guarded USB helper. This only compiles build/ncmb_sg (IOKit); it opens nothing.
PYTHONPATH=host python3 -c "from nanoclaude.transport import UsbTransport; UsbTransport.build()"
ls -l build/ncmb_sg

# Keep the Mac awake for the whole session (the helper's clock counts through
# sleep, but nothing should sleep mid-demo). Leave this running in its own tab.
caffeinate -dims
```

## A. First run on hardware

Precondition: the iPod is cabled, mounted at `/Volumes/iPod` (Connected
mode), and no app is open. If it is not mounted: `run dl --timeout 120 -- ./start remount`.

**A1. Trace, mounted, no app open.**
```sh
run dl --timeout 120 -- ./start trace 256 > "$RUN/a01-trace-before.txt"
```
Expect `HBTR idx=... count=...` and the last lines of the previous session.
Note `count`: the app's entries come after it. `./start trace` leaves the iPod
in Connected mode without a mounted volume, so remount before installing:
`run dl --timeout 120 -- ./start remount`.

**A2. Build and check the image.**
```sh
NC_TRANSPORT=usb ./start build claude | tee "$RUN/a02-build.txt"
ls -l apps/claude/build/claude.hbapp            # 239,316 bytes with the wake lock (fee9f03) (budget 400,000)
strings apps/claude/build/claude.hbapp | grep -c 'nanoclaude-app/0.1 usb cache-sync'   # 1
strings apps/claude/build/claude.hbapp | grep -c 'Self-test'                           # 0
shasum -a 256 apps/claude/build/claude.hbapp >> "$RUN/a02-build.txt"
```
STOP if the size is above 400,000 or the strings do not match.

**A3. Install and launch (tap-free).**
```sh
run dl --timeout 400 -- env NC_TRANSPORT=usb ./start install claude --launch > "$RUN/a03-install.txt" 2> "$RUN/a03-install.stderr.txt"
```
Expect `Auto-launch armed (one-shot): hb.claude` and exit 0. The install
ejects; the Home Screen refreshes and launches the app.

**A4. Wait for the launch.** About 10 s after the install returns; allow 20 s. Look at the iPod: the
NanoClaude screen with the status line **"Waiting for host"**. Do not trace.

**A5. Step zero: read-only and refusal checks** (no daemon has run yet).
```sh
run dl --timeout 60 -- python3 tools/ncmb_preflight.py check --out "$RUN/a05-snapshot.json" | tee "$RUN/a05-preflight.txt"
```
It checks, in order (all must print PASS):

| Check | Expect |
| --- | --- |
| helper opens the iPod in the ejected state | `PASS helper opened the iPod (READY)` |
| boot report | `RTP2` at `0x2C` |
| discovery finds the app's mailbox | the `NCMB` address (512-aligned) and nonce |
| `mailbox_check` on page 0 | `OK` (magic `NCMB`, version 1, 8 pages, nonce, CRC) |
| heartbeat moves | every 100 ms delta about 12 (one per UI frame at ~119/s); never 0 |
| read latency | INFO line: median ~0.2 ms, max well below 10 ms (report any read over 10 ms) |
| helper refuses before it has seen the heartbeat move | `refused as stale: ... stale heartbeat` |
| helper refuses a wrong nonce, then stays latched | `nonce 424d434e <nonce>`, then `latched nonce` |
| pages 1-7 and the sectors just before page 0 and after page 7 unchanged | PASS |

If discovery or the heartbeat fails: wait 10 s and run A5 once more (the app
may not have launched yet, and the newest `NCMB` may be an older launch's).
STOP if it fails again, or if any refusal or "unchanged" check fails.

**A6. First exchange: mock backend, prompt injected from the Mac.** This
isolates the link from Claude.
```sh
run dl --timeout 120 -- env PYTHONPATH=host python3 -m nanoclaude run --backend mock \
    --inject "hello" --screenshot --exit-after-end --timeout 60 --log "$RUN/a06-daemon-mock.jsonl" \
    2> "$RUN/a06-daemon-mock.stderr.txt"
echo "exit $?"
```
Expect exit 0 and on stderr: `attached to mailbox 0x........ (nonce ...)`
(same values as A5), `END xid 1 status 0`, `screenshot: taken`. On the iPod:
"Connected", the prompt `hello`, then `Mock reply 1 to: hello`. In the log:

- `{"dir": "rx", "type": "HELLO", ..., "arg": 65539, ..., "text": "nanoclaude-app/0.1 usb cache-sync"}` (0x00010003: version 1, caps inject + screenshot)
- `peer_hello` with `caps 3`; `tx HELLO`; `tx DEBUG_INJECT`; `rx PROMPT ... "text": "hello"`
- `tx TEXT_DELTA` frame(s) then exactly one `tx END` with `"arg": 0` for that `ref`
- `tx DEBUG_SCREENSHOT` then `rx DEBUG_SCREENSHOT` with `"flags": 2`, `"arg": 0`, empty text (about 1 s later)
- no `transport_lost`, `detach`, `device_error`, `backend_hung`; a few `write_waiting`/`write_resumed` pairs are normal

Exit 124 (timeout) or 3 (link lost): STOP. Exit 1: read the log for `ERROR`/`device_error`.

**A7. Compare the neighbouring sectors** (daemon stopped, app still open).
```sh
run dl --timeout 60 -- python3 tools/ncmb_preflight.py compare "$RUN/a05-snapshot.json" | tee "$RUN/a07-compare.txt"
```
Expect both sectors unchanged and `page 7 host header magic 0x5348434e (NCHS ...)`.
The sector after page 7 is live OS heap and changes by itself (21 bytes
changed between two launches on 9 Dec, with no host at all): it is recorded,
not a stop. A change in the sector before page 0 (8 bytes of heap plus the
app's own alignment padding, seen stable) is a STOP.

**A8. Claude, injected.** One short prompt.
```sh
run dl --timeout 180 -- env PYTHONPATH=host python3 -m nanoclaude run --backend claude \
    --inject "In two short sentences, what is an iPod nano?" --exit-after-end --timeout 120 \
    --log "$RUN/a08-daemon-claude.jsonl" 2> "$RUN/a08-daemon-claude.stderr.txt"
echo "exit $?"
```
Expect exit 0, several `tx TEXT_DELTA` frames (a fake-device run gave 25),
one `END` arg 0, and the reply streaming on the iPod in plain ASCII. The
first text comes after about 3 to 5 s (Claude Code start-up).

**A9. Typed on the iPod.** Start the daemon as in the demo (B2), type a short
prompt with the T9 keypad, press Send, watch the reply stream. Try Cancel
once on a longer reply: expect `[cancelled` on the iPod and `END ... "arg": 1`
in the log. Then Ctrl-C the daemon and wait for the shell prompt.

**A10. Compare again.**
```sh
run dl --timeout 60 -- python3 tools/ncmb_preflight.py compare "$RUN/a05-snapshot.json" | tee "$RUN/a10-compare.txt"
```

**A11.** Write `$RUN/NOTES.md`: commit, image sha256, A5's address, nonce,
heartbeat deltas and read latency, each daemon run's exit code, and anything
odd. (A cache-maintenance A/B with `NC_CACHE_SYNC=0` is for #9, not for today.)

**A12. Close the app.**
```sh
run dl --timeout 120 -- ./start remount > "$RUN/a12-remount.txt" 2>&1
```

**A13. Pull the screenshots.**
```sh
run dl --timeout 180 -- ./start pull media --out "$RUN/media" > "$RUN/a13-pull.txt" 2>&1
```

**A14. Trace after.**
```sh
run dl --timeout 120 -- ./start trace 256 > "$RUN/a14-trace-after.txt"
```
Expect, after A1's last entry: `AUTOLN`, `LAUNCH`, `NCWIDGET`, then
`NCMBALOC <raw> 0x000011ff` (4,607), `NCMBCACH 0x00000001 0x00000003`,
`NCMB <addr> <nonce>` with `addr % 512 == 0` and `raw <= addr <= raw + 511`
and the same address and nonce as A5. Then per daemon run `NCMBPEER <epoch> <nonce>`
and `NCMBHELO 0x00010000 <nonce>`, `NCSHOT` for the screenshot, then
`XEXIT` twice (from A12). `NCMBDOWN <addr> <nonce>` and `NCEXIT` appear only
at the next Home refresh (eject or relaunch). There must be **no `NCMBGONE`**
and no `NCMBRST`; a few `NCMBSTAT` lines are information (rx_torn, cache syncs).

## B. The demo

**B1. Before the audience (about 15 minutes ahead).** iPod mounted, no app
open. Run A1 (trace), A3 (install and launch), A4 (wait), A5 (preflight
check; all PASS) with a new `$RUN` folder named `...-mvp-demo-live`. If
the app is already open from a successful rehearsal and nothing has been
unplugged, A5 alone is enough.

**B2. Start the daemon: one command**, in its own terminal tab:
```sh
python3 tools/devlock.py -- env PYTHONPATH=host python3 -m nanoclaude run --backend claude --log "$RUN/demo-daemon.jsonl"
```
Healthy stderr:
```
nanoclaude: backend: nanoclaude.backends 'claude'
nanoclaude: attached to mailbox 0x0a...... (nonce 0x........)
nanoclaude: END xid 1 status 0
nanoclaude: END xid 2 status 0
```
The iPod status line turns "Connected" within a second.

**B3. Watch the log** (second tab, optional):
```sh
tail -f "$RUN/demo-daemon.jsonl" | grep --line-buffered -E '"(type|event)": "(attach|peer_hello|PROMPT|END|end|ERROR|device_error|device_offline|device_online|detach|transport_lost|transport_reopened|backend_hung|write_waiting)"'
```
Healthy: `attach`, `peer_hello` (caps 3), then for each prompt `rx PROMPT`,
`exchange`, `tx END` with `"arg": 0`. Not healthy: `transport_lost`,
`detach`, `device_offline` (app closed or frozen), `backend_hung`,
`device_error`, `END` with arg 2 (error) or 4 (rejected).

**B4. Fallback ladder.** Go down one rung at a time.

1. **Typed prompt on the iPod** (the main path). Type, Send, the reply
   streams. Cancel stops a long reply.
2. **Prompt injected from the Mac, reply streaming on the iPod.** Ctrl-C
   the daemon, then:
   ```sh
   python3 tools/devlock.py -- env PYTHONPATH=host python3 -m nanoclaude run --backend claude \
       --inject "Tell me a one-line joke about tiny screens" --log "$RUN/demo-daemon.jsonl"
   ```
   The prompt appears on the iPod as if typed and is sent; the daemon keeps
   serving typed prompts afterwards. If Claude itself is the problem (login,
   network, slow), use `--backend mock` in the same command: the link and
   streaming are shown with a canned reply.
3. **Echo-mode app** (no host, no USB link). Ctrl-C the daemon, then:
   ```sh
   python3 tools/devlock.py --timeout 120 -- ./start remount
   python3 tools/devlock.py --timeout 400 -- env NC_TRANSPORT=echo ./start install claude --launch
   ```
   The app shows "Echo mode" and streams each typed prompt back in chunks.
   To return to the real build later: remount, then A3 again
   (`NC_TRANSPORT=usb`); the build switches variants by itself.

**B5. Recovery.**
- **The app closed or crashed** (iPod back on the Home Screen): the daemon
  stops writing at once (every write needs a heartbeat seen moving within
  200 ms) and after 5 s logs `device_offline` ("iPod not responding"). Tap
  the NanoClaude icon on the iPod. The daemon re-reads the trace ring every
  second while the device is silent, finds the new `NCMB` and attaches again
  (a new conversation). No daemon restart needed. If the iPod rebooted, the
  USB link drops: the daemon retries the helper up to 8 times (about 45 s)
  and then exits 3. Restart it with B2 once the app is open again.
- **The daemon died or was stopped:** the iPod shows "Host lost" after 5 s
  (soak run, 9 Dec: `NCMBLOST` about 5 s after Ctrl-C). If a reply was
  streaming, it stops mid-sentence and stays open (Cancel still shown); Send
  is refused while "Host lost". Re-run the B2 command: the app re-adopts the
  new host within a second, shows "Connected", and closes the interrupted
  reply with an error note (by the code: "host reconnected"). The iPod
  transcript stays, but **Claude's context starts fresh**: a prompt that
  refers back ("what were you telling me?") gets "I don't have any earlier
  chat". After a restart, ask self-contained prompts. A Ctrl-C ends the daemon
  by SIGTERM (the lock wrapper's way), so its log has no final `exit` line and
  an empty `nanoclaude-cc-*` temporary directory may be left; both harmless.
- **`./start remount` while the daemon runs:** it cannot run. The daemon holds
  the device lock, so `devlock.py` waits (with `--wait 10` it gives up with
  exit 75 after 10 s, "lock is held by another process"). Ctrl-C the daemon
  first, every time. (9 Dec soak: the remount never ran and the reply in
  progress completed normally.)
- **A reply hangs:** press Cancel on the iPod. If the daemon logs
  `backend_hung` (Claude did not stop 10 s after cancel), Ctrl-C and restart it.
- **Nothing works:** Ctrl-C the daemon, then A12 (remount), and fall back to rung 3.

**B6. After the demo, and ejecting safely.**
1. Ctrl-C the daemon and wait for the shell prompt (this releases the helper and the lock).
2. `python3 tools/devlock.py --timeout 120 -- ./start remount` (closes the app, mounts the volume).
3. `python3 tools/devlock.py --timeout 180 -- ./start pull media --out "$RUN/media"` if screenshots are wanted.
4. `python3 tools/devlock.py --timeout 120 -- ./start trace 256 > "$RUN/trace-after.txt"`.
5. To unplug: `python3 tools/devlock.py --timeout 120 -- ./start eject` (back to the Home Screen; the app's mailbox is torn down at that refresh), wait for the Home Screen, then unplug. Never unplug while a `./start` command is running.

Claude Code keeps each device conversation as a session named
`nanoclaude-ipod`. Do not resume one interactively (`claude --resume`):
its text was written on the iPod, and an interactive session has tools.
