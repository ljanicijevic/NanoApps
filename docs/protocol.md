# NanoClaude protocol, version 1

This document is the contract between the iPod app (`apps/claude`) and the host daemon (`host/nanoclaude`). Both sides implement it through one C library, `lib/ncproto` (`ncproto.h`, `ncproto.c`); the daemon loads the same code through `host/nanoclaude/ncproto.py`. Where this document and the code disagree, the code is wrong, except for the constants table at the end, which `make -C lib/ncproto test` checks against `ncproto.h` on every build.

The key words MUST, MUST NOT, SHOULD and MAY are used in their RFC 2119 sense.

## 1. Conventions

- All multi-byte integers are unsigned and little-endian. Offsets are in bytes.
- "Device" is the app on the iPod. "Host" is the daemon on the computer.
- A "sector" is 512 bytes. The USB link reads and writes device RAM only in whole, 512-byte-aligned sectors, one sector per SCSI command (`c6 98 02` reads, `c6 98 01` writes; see `tools/macos_transport.py`).
- `u8`, `u16`, `u32` are 1-, 2- and 4-byte unsigned integers.
- CRC-32 is the IEEE 802.3 polynomial in reflected form (`0xEDB88320`), initial value `0xFFFFFFFF`, final XOR `0xFFFFFFFF`: the same function as zlib's `crc32` (`ncp_crc32(0, "123456789", 9) == 0xCBF43926`).
- All payloads are text: strict UTF-8 (no overlong forms, no surrogates, nothing above U+10FFFF) and no NUL byte.

## 2. The mailbox

The mailbox is one block of `NCP_MAILBOX_SIZE` = 4096 bytes (8 sectors) in the OS heap.

- The app allocates at least 4096 + 511 bytes with `hb_os_alloc` and places the mailbox at the first 512-byte-aligned address inside the block, so every page is exactly one sector.
- The block MUST come from the app's own `hb_os_alloc` call. It MUST NOT be the app's `HB_APP_AUX_BLOCK` and MUST NOT live in the app's arena or `.bss`. When the app exits, the resident runs the surface teardown twice: the first call stops the frame callback and moves the aux block to "pending free", and the second call frees it. The app's `prepare_unload` runs only later, at the next launch or Home refresh (`system/silver_resident/silver_resident.c`, `hb_surface_teardown`, `hb_app_launch`, `hb_refresh_apps`; measured in `docs/link.md`). A mailbox in the aux block is therefore freed, and can be reused by the OS, while its magic and nonce still read as valid.
- The app MUST NOT free the mailbox block while the iPod stays booted. A host write that passed its guard just before the app exited then still lands in memory the app owns (section 9.2).
- **Reuse on relaunch.** The app MAY reuse its block on a later launch, re-initialised with `ncp_dev_init` and a new nonce, but only when it has proof that the block was allocated **in the current boot**. The only acceptable proof is a record made in the current boot: the app's own `NCMB` entry in the current trace ring (as `apps/nclink` does), or a slot kept by the resident for this purpose. Nothing read from memory or flash proves it on its own. The trace ring's boot sequence restarts at 1 whenever no earlier ring survives (`sdk/hb_trace.c`, `hb_trace_find_previous`; the resident's entry code attaches with that value + 1). The boot-report heap figures repeat from boot to boot. DRAM keeps its contents across a panic reboot. So a stored address plus nonce plus "boot identifier", or a magic and nonce found at an address, can all match on a later boot while that memory belongs to the OS. Without proof the app allocates a new block and accepts the leak of the old one (one block per launch, until reboot). How the app finds its current-boot record is the device transport's concern (P1-07).
- The mailbox exists only while the app runs, which is only while the iPod is ejected (cabled or not). Entering USB Connected mode exits the app: the frame loop stops at once (`docs/link.md`), and the host's write guard (section 9.2) then refuses every write.
- Page 0 is **device-owned**: only the device writes it. Pages 1 to 7 are the **host area**: only the host writes them. The device never stores to pages 1 to 7 and the host never writes sector 0. This matters because host writes are whole sectors: a host write to page 0 would overwrite device state with a stale copy.
- The app publishes the mailbox with `hb_trace_log("NCMB", address, nonce)`. The daemon finds that entry in the trace ring (as `./start trace` does), reads page 0 at `address` and calls `ncp_mailbox_check(page0, nonce)`. P1-02 may replace the trace-ring handshake with a better slot; nothing below depends on how the address is found.

### 2.1 Layout

| Offset | Size | Page | Owner | Content |
| --- | --- | --- | --- | --- |
| 0 (`0x000`) | 64 | 0 | device | Device header (section 3) |
| 64 (`0x040`) | 448 | 0 | device | D2H ring: device-to-host frames |
| 512 (`0x200`) | 3520 | 1 to 7 | host | H2D ring: host-to-device frames |
| 4032 (`0xFC0`) | 64 | 7 | host | Host header (section 3) |

The host header sits at the very end of the mailbox, so that in a host write cycle the header sector (page 7) is naturally the last sector written. Nothing assumes in which order a reader's copy of a page takes its bytes: correctness rests on the checksums and the sequence rule of section 8 alone.

## 3. Side headers

Both headers are 64 bytes and use the same field layout. "This side" is the side that owns the header.

| Offset | Size | Field | Device header (page 0) | Host header (end of page 7) |
| --- | --- | --- | --- | --- |
| 0 | u32 | magic | `0x424D434E` (bytes `NCMB`) | `0x5348434E` (bytes `NCHS`) |
| 4 | u16 | version | `NCP_PROTO_VERSION` = 1 | 1 |
| 6 | u16 | pages | 8 | 8 |
| 8 | u32 | nonce | Session nonce, non-zero, chosen by the device | Copy of the device nonce this host is attached to |
| 12 | u32 | heartbeat | Incremented on every device commit | Incremented on every host commit |
| 16 | u32 | head | D2H producer offset | H2D producer offset |
| 20 | u32 | tail | H2D consumer offset | D2H consumer offset |
| 24 | u32 | epoch | Host epoch the device has adopted (0 before any host) | Host epoch, non-zero, chosen by the host at attach |
| 28 | 32 bytes | reserved | zero | zero |
| 60 | u32 | crc | CRC-32 of bytes 0 to 59 | CRC-32 of bytes 0 to 59 |

A reader validates a peer header in this order:

1. **magic**. A wrong magic means "no live session here" (not yet published, or torn down). It is never treated as a torn read, because the magic does not change while a session is live. Result: `NCP_E_MAGIC` (host) or detached (device).
2. **crc**. A mismatch means the read caught the header mid-update. Result: `NCP_E_TORN`; the reader keeps its previous view and retries on its next poll.
3. **version** and **pages** must equal 1 and 8 (`NCP_E_VERSION`).
4. **nonce** must match (`NCP_E_NONCE` on the host, detached on the device).
5. **head** and **tail** must be inside their rings, and may only move forward: a peer head never moves back towards our tail, and a peer tail never moves past our head (`NCP_E_CORRUPT`). On the device, the host header's **epoch** must also be non-zero: a host header that passes every other check but carries epoch 0 makes `ncp_dev_poll` return `NCP_E_CORRUPT` (`ncp_host_attach` never writes epoch 0).
6. **heartbeat**, for a header of the session the reader already holds (same nonce and epoch), must not be behind the last one it accepted: the owner increments it on every commit, so a checksummed header with an older heartbeat is an older copy of the header, a stale read. The reader keeps its previous view: `NCP_E_TORN` (on the device, `NCP_E_DETACHED` while it is not attached). Without this rule an old tail nearly a full lap behind could pass step 5 as forward movement, and the writer would then overwrite frames the reader has not consumed yet.

## 4. Rings

Each direction has one single-producer, single-consumer byte ring.

| Ring | Offset | Size | Producer (owns head) | Consumer (owns tail) |
| --- | --- | --- | --- | --- |
| D2H | 64 | 448 | device, `head` in device header | host, `tail` in host header |
| H2D | 512 | 3520 | host, `head` in host header | device, `tail` in device header |

- `head` and `tail` are byte offsets in `[0, size)`. `head` is where the next frame byte will be written; `tail` is the first byte not yet consumed.
- used = `head - tail` if `head >= tail`, else `size - tail + head`. free = `size - 1 - used`. One byte always stays free, so `head == tail` means empty and never full.
- Frames are stored back to back with no padding and may wrap: a frame that reaches the end of the ring continues at offset 0 of the same ring. This applies to the frame header as well as the payload.
- Each index lives in its owner's page. The producer is the only writer of ring bytes and of `head`; the consumer is the only writer of `tail`. The producer reads the consumer's `tail` from the peer header to compute free space, and never writes bytes between `tail` and `head`.
- A full ring holds at most 447 bytes (D2H) or 3519 bytes (H2D) of frames. One maximum-size frame (276 bytes) always fits in an empty ring.

## 5. Frames

### 5.1 Frame header

Every frame is a 20-byte header followed by `len` payload bytes.

| Offset | Size | Field | Meaning |
| --- | --- | --- | --- |
| 0 | u8 | type | Frame type (section 6) |
| 1 | u8 | flags | `NCP_F_MORE` = `0x01`, `NCP_F_REPLY` = `0x02`; every other bit MUST be 0 |
| 2 | u16 | len | Payload length, 0 to `NCP_MAX_PAYLOAD` = 256 |
| 4 | u32 | seq | Sequence number (section 10) |
| 8 | u32 | ref | What this frame refers to: an exchange id, a token, or 0 (section 6) |
| 12 | u32 | arg | Type-specific argument: status, error code, capabilities (section 6) |
| 16 | u32 | crc | CRC-32 of the 8 session bytes `le32(nonce) le32(epoch)`, then header bytes 0 to 15, then the payload |

The 8 session bytes are not transmitted. They bind each frame to one session: the device nonce and the host epoch the two sides share (section 9). A frame left in a ring by an earlier session, or by an earlier app instance, fails the checksum under the current session. `ncp_frame_seed(nonce, epoch)` is the CRC-32 of those 8 bytes; it is the seed `ncp_frame_encode` and `ncp_frame_decode` continue from (seed 0 encodes an unbound frame, for tests only).

`NCP_FRAME_MAX` = 276 bytes is the largest frame. A sender MUST NOT send a payload longer than 256 bytes (`ncp_send` and `ncp_frame_encode` return `NCP_E_TOO_BIG` and write nothing). A zero-length payload is valid for every type.

### 5.2 Flags

- `NCP_F_MORE` (`0x01`) is allowed on `PROMPT` and `DEBUG_INJECT` only. It means the text continues in the next frame of the same type and `ref`. The receiver concatenates payloads up to and including the first frame without `NCP_F_MORE`.
- `NCP_F_REPLY` (`0x02`) is allowed on `PING` and `DEBUG_SCREENSHOT` only. It marks the answer to a request with the same `ref`.

### 5.3 Splitting text

Each payload MUST be valid UTF-8 on its own, so text is split on code-point boundaries. `ncp_utf8_cut(s, len, 256)` returns the longest prefix that fits (`chunk_utf8()` in the Python binding). The receiver can display each payload as it arrives.

## 6. Frame types

| Code | Type | Direction | ref | arg | flags | payload |
| --- | --- | --- | --- | --- | --- | --- |
| `0x01` | `HELLO` | both | 0 | `version << 16` OR capabilities | none | Software name, for example `nanoclaude-app/0.1` |
| `0x02` | `PROMPT` | device to host | exchange id | 0 | `MORE` | The user's text (one fragment) |
| `0x03` | `TEXT_DELTA` | host to device | exchange id | 0 | none | A chunk of the reply |
| `0x04` | `END` | host to device | exchange id | `NCP_END_*` status | none | Empty |
| `0x05` | `ERROR` | both | see 9.4 | `NCP_ERR_*` code | none | Human-readable reason |
| `0x06` | `CANCEL` | device to host | exchange id | 0 | none | Empty |
| `0x07` | `PING` | both | token | 0 | `REPLY` on the answer | Empty, or echoed |
| `0x08` | `DEBUG_INJECT` | host to device | 0 | `NCP_INJECT_SEND` bit | `MORE` | Text to type into the composer |
| `0x09` | `DEBUG_SCREENSHOT` | host to device (request), device to host (`REPLY`) | token | request: 0; reply: 0 or `NCP_ERR_*` | `REPLY` on the answer | Request: empty; reply: capture path or empty |

`DEBUG_SCREENSHOT` is the one frame added beyond the handoff's table (recorded in `docs/DECISIONS.md`). It lets tests capture the screen with `hb_screenshot_take()` without touch input.

The library enforces the direction column: `ncp_send` refuses a type the sender's role may not send (`NCP_E_DIR`), and `ncp_recv` consumes and rejects one that arrives from the wrong side. Unknown types and flags are rejected (`NCP_E_TYPE`, `NCP_E_FLAGS`), as are invalid UTF-8 payloads (`NCP_E_UTF8`).

## 7. Write ordering

Each side writes its payload first and its counter last. Concretely:

- **Device.** `ncp_send` writes the frame bytes into the D2H ring. `ncp_commit` then rewrites the 64-byte device header with the new `head`, `tail`, `epoch`, the incremented `heartbeat` and the checksum. The two happen in program order on the device CPU, but nothing here relies on another observer seeing them in that order (section 8).
- **Device cache maintenance.** If the device's data cache is write-back for the mailbox region (the USB path reads RAM without seeing dirty cache lines, and writes RAM without updating the cache), the device transport MUST clean (write back) the cache lines of page 0 after every `ncp_commit`, so the ring bytes and the header reach RAM, and MUST invalidate the cache lines of pages 1 to 7 before every `ncp_dev_poll`, so the device reads what the host wrote. Pages are 512-byte aligned, so no cache line is shared between page 0 and pages 1 to 7, and invalidating pages 1 to 7 never discards a device store. Whether the cache is write-back for this memory is for P1-07 to establish on the device (the unexplained 15 ms echo in `docs/link.md`, "Echo latency", points that way, and that section describes the test); if it is write-through or uncached, nothing is needed. Leaving it out does not deliver anything wrong, because every check of section 8 still applies, but it shows from outside as a livelock: without the clean, the host keeps reading old device bytes, so it sees frames as torn until the lines are evicted, often long enough for `NCP_E_CORRUPT`, and it may see the heartbeat frozen and refuse to write while the app is running; without the invalidate, the device keeps reading an old host header and old ring bytes, so it does not adopt a new epoch (the host stays in `NCP_E_PENDING` until `NCP_ATTACH_TIMEOUT_MS`) or sees host frames as torn until `NCP_E_CORRUPT`. Either way sessions keep ending in `NCP_E_CORRUPT` (or the host keeps timing out in `NCP_E_PENDING`), followed by a re-attach or re-init and the same again, while no frame is ever delivered mixed or out of order.
- **Host.** `ncp_send` writes frame bytes into the host's image of the H2D ring and `ncp_commit` rewrites the host header in the image. The host then writes the changed ring sectors first, in ascending order, and the header sector (page 7) last, one sector per SCSI write, each after its own guard read (section 9.2). `HostWriter.flush()` in the Python binding does exactly this. Page 7 also holds mailbox bytes 3584 to 4031 (H2D ring offsets 3072 to 3519); they go out with the header in that last write, which is safe because the frame checksum covers them.
- **Init.** `ncp_dev_init` clears the magic, zeroes the rest of page 0, writes the header without the magic, and writes the magic last.
- **Teardown.** `ncp_dev_teardown` clears the magic first, then zeroes the rest of page 0, but only if page 0 still carries this session's nonce (section 9.1).

## 8. Torn reads

The reader of a page MUST assume that any read may mix bytes from before and after a concurrent write, at any granularity. The rule that follows: **a reader acts on the old state or on the new state, never on a mix.**

1. The reader takes a copy of the peer header and validates it (section 3). If the checksum fails, it keeps its previous view of the peer (`NCP_E_TORN`) and tries again on its next poll.
2. The reader only reads frames between its own `tail` and the peer's validated `head`. Each frame is copied out of the ring and checked before anything in it is used. The frame is **not consumed**, and `ncp_recv` returns `NCP_E_TORN`, if any of these holds:
   - its header claims more bytes than the published `head` covers, or a payload over 256 bytes;
   - its checksum fails under the current session's seed (section 5.1). This catches bytes still being written, and a frame left at that position by an earlier session (an earlier host epoch or app instance);
   - its sequence number is not exactly the one expected next (section 10). This catches a valid frame of the current session left at that position by the previous lap of the ring: a new header read together with old ring bytes, for example through a stale cache line.

   The next poll reads the same position again.
3. A position that still fails after `NCP_TORN_RETRIES` = 32 further polls is not a torn read: `ncp_recv` returns `NCP_E_CORRUPT` and the session is broken (section 9.3). The device MUST call `ncp_dev_poll` at most once per UI frame and at most once every 8 ms (section 9.1, step 3; the measured frame rate is about 119 a second), so on the device 32 polls take at least 256 ms. Nothing paces the host's polls, and a host read takes about 0.2 ms, so 32 host polls alone could take less than the 15 to 23 ms device-side delay `docs/link.md` measured. The host therefore MUST also require that the position has been failing for at least `NCP_TORN_MIN_MS` = 500 ms, timed from the first poll at which it failed, before it treats it as corrupt; until both bounds are reached it treats `NCP_E_CORRUPT` from `ncp_recv` as `NCP_E_TORN`. The library has no clock, so this is the caller's rule; the Python binding's `Session.recv()` applies it, so a daemon may poll as fast as it likes. Both the device's 256 ms and the host's 500 ms are well beyond the 23 ms worst echo.

The same holds for side headers: a checksummed header that is an older copy of the one already accepted is recognised by its heartbeat and ignored (section 3, step 6).

The test suite checks this rule with every prefix/suffix split and thousands of random byte mixes of a page before and after a write, with mixes of whole host sectors, and with the two cases where the old bytes form a valid frame: a frame of the previous lap and a frame of the previous host epoch at the new frame's position, in both rings, using frame sizes that divide the ring (28 bytes for D2H, 22 for H2D) so the positions line up.

## 9. Session lifecycle

### 9.1 Device

1. Obtain the block (section 2: a new `hb_os_alloc` block, or this boot's own block from an earlier launch), then `ncp_dev_init(&s, mb, nonce, caps)`. The nonce MUST be non-zero and SHOULD be random (for example a timer value mixed with the address). A new nonce MUST be used every time the mailbox is initialised.
2. Publish `NCMB` (address, nonce) in the trace ring.
3. On **every UI frame**, and at least every `NCP_DEV_COMMIT_MS` = 50 ms, but at most once per UI frame and at most once every 8 ms (the torn-frame budget of section 8 counts these polls): `ncp_dev_poll`, then `ncp_recv` until it returns something other than `NCP_OK`, then `ncp_send` queued frames, then `ncp_commit`. Each commit moves the heartbeat, and the host writes only while it sees the heartbeat move (section 9.2).
4. `ncp_dev_poll` returns `NCP_NEW_PEER` when a valid host header carries an epoch the device has not adopted. The device then adopts that host's view of both rings: it rebases its H2D `tail` on the host's `head` and its D2H `head` on the host's `tail`, so anything it had queued for an earlier host is dropped. Sequence numbers restart at 1 in both directions and the frame seed changes to the new epoch. The device sends `HELLO` and treats any exchange in progress as ended. The epoch it leaves is retired: the device remembers the last `NCP_RETIRED_EPOCHS` = 4 and never adopts them again. A host header carrying a retired epoch (an old daemon writing once more) makes `ncp_dev_poll` return `NCP_E_DETACHED` and changes nothing.

   `NCP_NEW_PEER` is only for an epoch other than the one the device holds. When the header of the epoch it already holds comes back after a spell of `NCP_E_DETACHED` (the host header read with magic 0, for another nonce, or otherwise not as this session), the device resumes that session unchanged: `ncp_dev_poll` returns `NCP_OK` (or `NCP_E_CORRUPT` if the returning indices are impossible), nothing is rebased, sequence numbers continue and the epoch is not retired. Re-adopting it instead would retire the device's own live epoch and restart the sequence numbers under the same seed, which is the one way a stale frame of this session could pass the exact-sequence rule (section 8). The device never puts the epoch it is adopting into its retired list.

   For the user interface: `NCP_E_DETACHED` from `ncp_dev_poll` means "daemon offline", and a later `NCP_OK` or `NCP_NEW_PEER` means it is back. After a resume no `HELLO` follows (both `HELLO`s were exchanged at the start of the session and still stand), so the device transport MUST NOT wait for a `HELLO` to show the daemon as connected again: the first `NCP_OK` after `NCP_E_DETACHED` is the signal. An exchange in progress continues after a resume; only `NCP_NEW_PEER` ends it.
5. On exit the frame loop stops (section 2), so nothing time-based can run. The app calls `ncp_dev_teardown` from its `prepare_unload` hook, which may run long after exit, even after a later instance of the app has re-initialised the same block. Teardown is therefore instance-scoped and idempotent: it clears the magic and zeroes page 0 only if page 0 still carries this session's nonce, and otherwise touches nothing. The block is not freed (section 2).

### 9.2 Host

1. **Attach.** Read page 0 and call `ncp_host_attach(&s, image, nonce, epoch, caps)` with a fresh epoch. The host MUST pick each epoch, including the epoch of every attach retry, uniformly at random from a cryptographically secure source (the operating system's, such as `os.urandom`; `new_epoch()` in the binding, which `Session.host()` uses unless given an epoch), non-zero and different from the epoch in the device header, and MUST NOT reuse an epoch with the same nonce. A counter, a timestamp or a retried epoch does not qualify. The reason: the stale-frame defence of section 8 assumes that a (nonce, epoch) pair, and so a frame seed, never comes back while frames sealed under its first use can still sit in either ring. For one nonce, different epochs always give different seeds (the seed is an invertible function of the epoch), so only a repeated epoch can make such a frame valid again, and nothing else catches it: the device refuses only its last `NCP_RETIRED_EPOCHS` abandoned epochs, and `ncp_host_attach` only the device's current one. With 32 random bits a repeat is negligible. The library zeroes the host area of the image, sets the H2D `head` to the device's current H2D `tail` and its own D2H `tail` to the device's current D2H `head`, and writes the host header. The host then writes all seven host sectors, page 7 last.
2. **Poll.** Read page 0 into the image and call `ncp_host_poll`.
   - `NCP_E_PENDING`: the device has not adopted the epoch yet. The host keeps committing and writing its header sector, but no frames can be sent or received. A device that is polling adopts within a frame or two; if it has not acknowledged within `NCP_ATTACH_TIMEOUT_MS` = 2000 ms, the host stops writing, goes back to discovery, and retries attach no more than once per `NCP_ATTACH_TIMEOUT_MS`.
   - `NCP_NEW_PEER`: first acknowledgement. Sequence numbers start at 1; send `HELLO`.
   - `NCP_OK`: normal cycle: `ncp_recv` until it stops returning `NCP_OK`, `ncp_send`, `ncp_commit`, then `HostWriter.flush()`. `NCP_E_CORRUPT` from `ncp_recv` (section 8, after both bounds) is fatal like the codes below.
   - `NCP_E_TORN`: write nothing this cycle.
   - `NCP_E_MAGIC`, `NCP_E_NONCE`, `NCP_E_VERSION`, `NCP_E_DETACHED`, `NCP_E_CORRUPT`: the session is over. The host MUST NOT write any further sector for it, including the rest of a flush in progress. What it does next depends on the code:
     - `NCP_E_DETACHED`, whether from `ncp_host_poll`, `ncp_recv` or the write guard's epoch check (step 3), means **another host owns this mailbox**: the device adopted another host's epoch. The host MUST NOT attach to the same address and nonce again. It waits for a new publication (a new nonce, after the app restarts) or for the operator. Re-attaching would take the device back from the host that replaced it and end the exchange open on the iPod, and two daemons that both did so would take the device from each other for ever. The binding names this case: `REPLACED` = {`E_DETACHED`}, `Session.replaced` and `WriteRefused.replaced`.
     - `NCP_E_MAGIC`, `NCP_E_NONCE`, `NCP_E_VERSION`, `NCP_E_CORRUPT`: the host goes back to discovery (section 9.3); a new attach, with a new epoch, is the way to write again.

     The library makes `NCP_E_DETACHED` final: later `ncp_host_poll` calls on that session never return `NCP_OK`, `NCP_NEW_PEER` or `NCP_E_PENDING` again (they return `NCP_E_DETACHED`, or a fatal code checked earlier such as `NCP_E_MAGIC`), and `ncp_recv` and `ncp_send` return `NCP_E_DETACHED`. The binding's `Session` latches every one of these codes, and `NCP_E_CORRUPT` from `recv()` (`FATAL_RECV`), in `Session.fatal`: from then on `host_poll()` and `recv()` return it and `HostWriter.flush()` raises a permanent `WriteRefused` before reading or writing anything.
3. **Write guard.** Every sector write MUST be immediately preceded by its own page 0 read, and that read MUST pass all three checks:
   - `ncp_host_write_ok(page0, nonce, &heartbeat)` returns `NCP_OK`: device magic present, version 1, 8 pages, and this session's nonce. These fields never change while a session is live, so a torn read of the rest of the header does not block a write. Any other result means the session is gone: stop writing for good and go back to discovery.
   - **Liveness.** The host notes the time just before it issues each page 0 read and just after the read completes, on a clock that keeps counting while the computer sleeps. When two consecutive reads show different heartbeats, the change counts only if the later read completed at most `NCP_WRITE_LIVE_MS` = 200 ms after the earlier read was issued, and it is dated at the earlier read's **issue** time: that is the earliest moment the device can be shown to have been running. The host may write a sector only while the last counted change is at most 200 ms old, checked against the clock immediately before that sector write. A stalled read (a SCSI command can take up to its 5 s timeout), a pause of the process or a system sleep therefore can only make the host refuse, never stretch the window. When the last change is older (for example after an idle period), the host reads page 0 again, every few milliseconds, until it sees a change; it gives up after 400 ms and writes nothing.
   - **Epoch.** A guard read whose device header validates (`ncp_mailbox_check` returns `NCP_OK`) but shows an epoch that is not this host's means another host has replaced this one: stop writing for good, as for `NCP_E_DETACHED`. Once the device has acknowledged this host, any other epoch counts; before that (`NCP_E_PENDING`), any epoch other than the one the device held when this host attached. This stops a replaced host that has not polled since, and a host that lost a simultaneous attach. `ncp_host_poll` applies the same rule.

   Magic and nonce alone are not enough: when the app exits, its frame loop stops at once, while its magic and nonce stay valid for an unbounded time (`docs/link.md`). The heartbeat is the only sign that the app is still running. The device commits on every frame, about every 8.4 ms, with a longest gap of 36 ms measured under full link load (`docs/link.md`), and the rule above requires at least every 50 ms. So 200 ms is at least 4 commit intervals: a live app essentially never fails the check, and a write can land at most about 200 ms after the app's last frame, into the block the app still owns (section 2).

   `HostWriter.flush()` in the Python binding does all of this for every sector and raises `WriteRefused` otherwise: `permanent` (with `code` set) when the session is over, so the host rediscovers; transient (`code` None) when only the heartbeat has not been seen moving, so the host keeps polling and a later `flush()` sends what is still pending. The daemon MUST write host sectors only through it.
4. **Hung or gone device.** A heartbeat that does not move stops all writes through step 3. Writes resume by themselves when the heartbeat moves again with the same magic and nonce.
5. **Detach.** A host that shuts down cleanly MAY write one last header with magic 0; the device then reports detached.

### 9.3 Ending and recovering a session

| Event | Seen by | What happens |
| --- | --- | --- |
| App exits | host: frozen heartbeat at once; `NCP_E_MAGIC` only when `prepare_unload` runs, possibly much later | The write guard refuses as soon as the heartbeat stops (section 9.2). The host goes back to discovery (trace ring) when the magic or nonce changes, and shows the device as gone after `NCP_PEER_TIMEOUT_MS`. |
| App relaunched, same block | host: `NCP_E_NONCE` (or `NCP_E_MAGIC` while the app initialises) | The host goes back to discovery and attaches to the new nonce. A late teardown of the old instance does not disturb the new session (section 9.1). |
| Daemon restarts | device: `NCP_NEW_PEER` | The new host attaches with a new epoch; the device rebases, restarts sequence numbers, switches the frame seed and sends `HELLO`. The old host, if still running, gets `NCP_E_DETACHED` from its next poll, or a permanent refusal from its next guard read (epoch check, section 9.2), and MUST NOT write again. A write it makes anyway is **not** harmless: the device ignores its header (retired epoch), but its data sectors land in the H2D ring that now belongs to the new host, whose `HostWriter` does not rewrite sectors it believes unchanged. The new session then sees those ring positions as torn and recovers only through `NCP_E_CORRUPT` and a re-attach, losing the exchange in progress. The binding latches the first refusal (`Session.replaced`, `WriteRefused.replaced`), so an old host stops for good, and it MUST NOT re-attach to the same address and nonce (section 9.2, step 2). What can still land is only what it writes between the new host's attach and the device's adoption (about one UI frame), a race the protocol cannot close. |
| Two hosts attach at about the same time | host: `NCP_E_DETACHED` on the one that lost | Both write a header into page 7; the device adopts whichever it reads. A host that has not been acknowledged yet and sees the device adopt an epoch that is neither its own nor the one the device held at its attach stops as replaced (section 9.2, step 3). The loser's writes from before it noticed can still land for about one host poll interval, with the effect described in the row above. If the device adopts one host and the other's header then lands, the device switches to the second and the first sees `NCP_E_DETACHED`; it is even possible that both hosts stop, leaving the device offline until the operator restarts one daemon. Running two daemons is an operator error; this rule makes them stop instead of fighting. |
| Host header missing or for another nonce | device: `NCP_E_DETACHED` | The device keeps its page valid and keeps committing; the UI shows the daemon as offline. If the header of the epoch it holds comes back, the device resumes that session unchanged and the UI shows the daemon as connected again on that `NCP_OK` (section 9.1). |
| `NCP_E_CORRUPT` on the host | host | Re-attach with a new epoch. |
| `NCP_E_CORRUPT` on the device | device | `ncp_dev_teardown`, then `ncp_dev_init` on the same block with a new nonce and republish `NCMB`. |
| Host stuck in `NCP_E_PENDING` | host | After `NCP_ATTACH_TIMEOUT_MS`, stop writing and rediscover (section 9.2). |

## 10. Sequence numbers

- Each direction has its own counter. Within a session (one adopted host epoch), the first frame each side sends has `seq` 1 and every later frame increments it by 1. The counter wraps modulo 2^32: after `0xFFFFFFFF` comes 0, and 0 is a valid sequence number after a wrap.
- `ncp_send` assigns `seq`; a send that fails (`NCP_E_FULL` or any error) does not use up a number.
- The receiver keeps `expected`, the next sequence number it wants, and classifies the frame at its read position with `ncp_seq_check`, using `d = (seq - expected) mod 2^32`:
  - `d == 0`: in order. Deliver it and set `expected = seq + 1`.
  - `1 <= d < 2^31`: a **gap** (`d` frames would be missing).
  - `d >= 2^31`: a **duplicate** or an older frame.
- The rings deliver every frame exactly once and in order, so within a session the frame at the read position always carries exactly `expected`. A gap or a duplicate there can only be a stale read (a valid frame of the previous lap under a new header) or a writer that is broken. Neither is delivered and neither is consumed: `ncp_recv` treats both as a torn read (section 8), returns `NCP_E_TORN`, counts it in `rx_torn`, and after `NCP_TORN_RETRIES` polls returns `NCP_E_CORRUPT`. Skipping or delivering such a frame would lose the real frame or replay an old one, so the receiver never does.

## 11. HELLO: version and capabilities

- After a session starts (`NCP_NEW_PEER`), each side's first frame MUST be `HELLO`. `ncp_send` refuses any other type before it (`NCP_E_PROTO`), and `ncp_recv` rejects any non-`HELLO` frame that arrives before the peer's `HELLO` (`NCP_E_PROTO`).
- `arg` carries the protocol version in bits 16 to 31 and the sender's capabilities in bits 0 to 15. `ncp_send` fills `arg` for `HELLO` from the session, so the caller cannot get it wrong.
- **Version.** Version 1 is the only version. The mailbox headers carry the same number, so a mismatch normally stops attachment already. A `HELLO` with another version makes `ncp_recv` return `NCP_E_VERSION`; the receiver sends `ERROR` with `NCP_ERR_VERSION` and sends nothing else until a new session.
- **Capabilities** say which optional frames the sender accepts. Version 1 defines two, both advertised by the device:
  - `NCP_CAP_DEBUG_INJECT` = `0x0001`: the device accepts `DEBUG_INJECT`.
  - `NCP_CAP_DEBUG_SCREENSHOT` = `0x0002`: the device accepts `DEBUG_SCREENSHOT` requests.
- A side MUST NOT send a frame whose capability the peer did not advertise. On the host, `ncp_send` returns `NCP_E_UNSUPPORTED` for a debug frame before a `HELLO` that advertised it. A device that receives a debug frame it did not advertise gets `NCP_E_UNSUPPORTED` from `ncp_recv` and answers `ERROR` with `NCP_ERR_UNSUPPORTED`. Unknown capability bits are ignored. The host advertises 0 in version 1.
- A release build of the app MAY advertise no debug capabilities.

## 12. Exchanges

An exchange is one prompt and its reply. The device numbers exchanges with a non-zero **exchange id** (xid): 1 for the first prompt after each `NCP_NEW_PEER`, then incremented by 1. `PROMPT`, `TEXT_DELTA`, `END`, `CANCEL` and exchange-related `ERROR` frames carry the xid in `ref`.

### 12.1 Normal flow

1. The device sends the prompt as one or more `PROMPT` frames with `ref = xid`, every fragment but the last with `NCP_F_MORE`. The whole prompt MUST NOT exceed `NCP_PROMPT_MAX` = 4096 bytes.
2. The host sends zero or more `TEXT_DELTA` frames with `ref = xid`, in order. The device appends each payload to the transcript.
3. The host sends exactly one `END` with `ref = xid` and a status in `arg`. After `END` the host sends no more frames with that xid.

### 12.2 END status

| Value | Name | Meaning |
| --- | --- | --- |
| 0 | `NCP_END_OK` | Reply complete. |
| 1 | `NCP_END_CANCELLED` | The host stopped the reply because of `CANCEL`. Text already sent stands. |
| 2 | `NCP_END_ERROR` | The backend failed. An `ERROR` frame with the reason precedes the `END`. |
| 3 | `NCP_END_TRUNCATED` | The host cut the reply at its length limit. Text already sent stands. |
| 4 | `NCP_END_REJECTED` | The prompt was not processed (busy, too long, empty). An `ERROR` frame with the reason precedes the `END`. |

### 12.3 One exchange at a time, and CANCEL

- The device MUST NOT start a new xid while the previous one is open, that is, before it has received `END` for it or sent `CANCEL` for it.
- `CANCEL` with `ref = xid` asks the host to stop. The host stops the backend and sends `END` with `NCP_END_CANCELLED` for that xid. If it already sent `END` for that xid, or never saw it, it ignores the `CANCEL`.
- After sending `CANCEL` the device MAY start the next prompt at once. Because the host reads the D2H ring in order, it sees the `CANCEL` before the new `PROMPT`. The device drops every `TEXT_DELTA` and `END` whose `ref` is not the current xid.
- If a `CANCEL` is waiting in the device's send queue behind unsent `PROMPT` fragments of the same xid, the device drops those fragments and sends `CANCEL` alone.
- A `PROMPT` for a new xid while another exchange is open (protocol violation) gets `ERROR` with `NCP_ERR_BUSY` and `END` with `NCP_END_REJECTED`, both with the new xid.

### 12.4 ERROR

`ERROR` carries a code in `arg` and a reason of at most 256 bytes in the payload. It never ends an exchange by itself; `END` does.

| Value | Name | Sent when | `ref` |
| --- | --- | --- | --- |
| 1 | `NCP_ERR_PROTOCOL` | A frame was rejected (`NCP_E_TYPE`, `NCP_E_DIR`, `NCP_E_FLAGS`, `NCP_E_UTF8`, `NCP_E_PROTO`) | `seq` of the offending frame |
| 2 | `NCP_ERR_VERSION` | `HELLO` with another version | `seq` of the `HELLO` |
| 3 | `NCP_ERR_UNSUPPORTED` | A frame needing a capability that was not advertised | `seq` of the frame |
| 4 | `NCP_ERR_BACKEND` | Claude or the backend failed | xid |
| 5 | `NCP_ERR_BUSY` | `PROMPT` while another exchange is open | xid of the rejected prompt |
| 6 | `NCP_ERR_TOO_LONG` | Prompt longer than `NCP_PROMPT_MAX` | xid |
| 7 | `NCP_ERR_INTERNAL` | Anything else, including a failed screenshot | xid, token or 0 |

## 13. Debug frames

- **`DEBUG_INJECT`** (needs `NCP_CAP_DEBUG_INJECT`). `ref` is 0. The payload is text for the composer. The first fragment replaces the composer's content; fragments with `NCP_F_MORE` are followed by more text. On the last fragment, if `arg` has `NCP_INJECT_SEND` (`0x0001`), the device sends the composer's content exactly as if the user had tapped send, which starts a normal exchange with a new xid. Without the bit, the text is only typed.
- **`DEBUG_SCREENSHOT`** (needs `NCP_CAP_DEBUG_SCREENSHOT`). The host sends a request with a token in `ref` and an empty payload. The device finishes rendering pending UI changes, calls `hb_screenshot_take()`, and answers with `DEBUG_SCREENSHOT` + `NCP_F_REPLY`, the same `ref`, `arg` 0 on success or `NCP_ERR_INTERNAL` on failure, and the capture's path as payload if it knows it. The host fetches captures later with `./start pull media --out DIR`.

## 14. Backpressure

- `ncp_send` writes a frame only if the whole frame fits in the ring's free space. Otherwise it returns `NCP_E_FULL` and changes nothing: no ring bytes, no head, no sequence number. The caller keeps the frame and retries after the next poll, when the consumer may have published a new `tail`.
- Space frees up only when the consumer commits its `tail` and the producer sees it in a validated header, so throughput is about one ring's worth per round trip: up to 3519 bytes per host cycle towards the iPod (more than Claude produces), and up to 447 bytes per host cycle towards the host (a 4096-byte prompt takes about 10 cycles).
- The host buffers backend output in its own memory while the H2D ring is full and coalesces queued text into `TEXT_DELTA` frames of up to 256 bytes. The backend is never blocked by the link.
- The device keeps its own send queue small (one prompt, plus `CANCEL`, `PING`, `ERROR` and `HELLO`); queued frames go out in order.

## 15. Liveness

- **Heartbeats.** Each commit increments the committing side's `heartbeat`. The device commits on every UI frame and at least every `NCP_DEV_COMMIT_MS` = 50 ms; the host commits and writes its header sector at least every `NCP_HOST_COMMIT_MS` = 1000 ms, even when idle. `ncp_session_info` reports the last validated `peer_heartbeat`, and `ncp_host_write_ok` returns the device heartbeat it read; the caller times them, since the library has no clock.
- **Write window.** The host writes only while it has seen the device heartbeat move within `NCP_WRITE_LIVE_MS` = 200 ms (section 9.2, step 3). This is a safety rule, not a user-interface one.
- **Peer timeout (user interface only).** A heartbeat that has not changed for `NCP_PEER_TIMEOUT_MS` = 5000 ms means the peer is gone or hung, and the UI says so: the daemon reports the iPod as disconnected, and the app shows the daemon as offline. The app keeps any open exchange open; when the host returns with a new epoch, the app ends it locally (section 9.1, step 4). `NCP_PEER_TIMEOUT_MS` is never a write window.
- **PING.** Either side MAY send `PING` with any token in `ref`. The receiver answers promptly with `PING` + `NCP_F_REPLY`, the same `ref`, and the same payload. The host SHOULD send a `PING` every `NCP_PING_INTERVAL_MS` = 10000 ms when idle, and uses the reply to measure the full frame round trip, which heartbeats alone do not prove.
- **Slow links.** Nothing in the protocol depends on the round-trip time except throughput and the write window. `docs/link.md` measured 0.2 ms per sector read and 0.75 ms per guarded write, so the guard read before each write costs little. If a slower link is ever used, the time from a guard read to the end of its write must stay well below `NCP_WRITE_LIVE_MS`; raise that constant only together with a matching argument in section 9.2.

## 16. Library API

`ncproto.h` is pure C99 with no I/O, no allocation and no globals, using only `<stdint.h>`, `<stddef.h>`, `<stdbool.h>` and `<string.h>`. The caller provides the mailbox memory and the `ncp_session`. The device build compiles with the flags from `sdk/hb_app.mk` and needs only `memcpy`, `memset` and `memcmp` (`make -C lib/ncproto device-check`).

| Function | Role | Purpose |
| --- | --- | --- |
| `ncp_dev_init` | device | Initialise and publish page 0 |
| `ncp_dev_poll` | device | Validate the host header; adopt a new epoch |
| `ncp_dev_teardown` | device | Clear the magic, then zero page 0 |
| `ncp_host_attach` | host | Validate page 0 and write a fresh host area for a new epoch |
| `ncp_host_poll` | host | Validate a fresh page 0 read |
| `ncp_host_write_ok` | host | Write guard part 1: magic, version and nonce on a fresh page 0 read; returns the heartbeat read |
| `ncp_mailbox_check` | host | Full validation of a page 0 read (discovery) |
| `ncp_send` | both | Queue a frame in the outbound ring |
| `ncp_recv` | both | Take the next valid frame from the inbound ring |
| `ncp_commit` | both | Publish the own header |
| `ncp_session_info` | both | Read counters and state (`ncp_info`) |
| `ncp_frame_seed`, `ncp_frame_encode`, `ncp_frame_decode`, `ncp_frame_check_dir` | any | Session seed, frame codec and direction rules |
| `ncp_seq_check`, `ncp_ring_used`, `ncp_ring_free` | any | Sequence and ring arithmetic |
| `ncp_crc32`, `ncp_utf8_valid`, `ncp_utf8_cut` | any | Checksums and text |
| `ncp_session_size`, `ncp_info_size`, `ncp_frame_size` | any | Struct sizes for bindings |

Device-role calls write only page 0; host-role calls write only pages 1 to 7 of the image. The unit tests check both properties on every call.

The Python binding (`host/nanoclaude/ncproto.py`) wraps these as `Session.device()`, `Session.host()`, `dev_poll()`, `host_poll()`, `teardown()`, `send()`, `recv()`, `recv_all()`, `commit()`, `info()`, `seed`, plus `encode()`, `decode()`, `frame_seed()`, `crc32()`, `utf8_valid()`, `utf8_cut()`, `chunk_utf8()`, `seq_check()`, `check_dir()`, `mailbox_check()`, `write_ok()`, `require_write_ok()` and `new_epoch()` (section 9.2, step 1), with the result sets `FATAL_HOST_POLL`, `FATAL_RECV` and `REJECTED`. It adds what the library cannot hold because it has no clock: the torn-frame time budget in `Session.recv()` (section 8), the latched `Session.fatal` (section 9.2, step 2), `LivenessGuard` (section 9.2, step 3) and `HostWriter`, whose `flush()` is the one call the daemon uses to write host sectors and raises `WriteRefused` (`permanent` or transient).

## 17. Worked example

The app starts with nonce `0x12345678` and both debug capabilities. Its device header after `ncp_dev_init` (64 bytes, offsets 0 to 63):

<!-- ncp-example-header: nonce=0x12345678 caps=0x3 -->
```text
4e 43 4d 42 01 00 08 00 78 56 34 12 00 00 00 00
00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00
00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00
00 00 00 00 00 00 00 00 00 00 00 00 8c e1 84 bd
```

Magic `NCMB`, version 1, 8 pages, nonce `0x12345678`, heartbeat 0, both rings empty, no epoch adopted, checksum `0xBD84E18C`.

1. **Discovery and attach.** The daemon finds `NCMB 0x... 0x12345678` in the trace ring, reads page 0 and gets `NCP_OK` from `ncp_mailbox_check`. It picks epoch `0x5EED0001`, calls `ncp_host_attach` (H2D head 0, D2H tail 0, heartbeat 1), and writes pages 1 to 7, page 7 last, each after a page 0 read that passes the write guard (the heartbeat moves with every app frame).
2. **Adoption.** On its next frame the app's `ncp_dev_poll` returns `NCP_NEW_PEER`. From here on both sides seal frames with the seed `ncp_frame_seed(0x12345678, 0x5EED0001)` = `0x00E69EAF`, the CRC-32 of the bytes `78 56 34 12 01 00 ed 5e`. The app sends its `HELLO` (seq 1, version 1, capabilities 3, payload `ipod`) and commits: the device header now has head 24, epoch `0x5EED0001`.

   <!-- ncp-example: nonce=0x12345678 epoch=0x5EED0001 type=0x01 flags=0x00 seq=1 ref=0 arg=0x00010003 payload="ipod" -->
   ```text
   01 00 04 00 01 00 00 00 00 00 00 00 03 00 01 00 74 37 a4 67 69 70 6f 64
   ```

3. **Host HELLO.** The daemon's `ncp_host_poll` returns `NCP_NEW_PEER`; `ncp_recv` delivers the device `HELLO` (capabilities 3, so debug frames are allowed). The daemon sends its own `HELLO` (seq 1, capabilities 0, payload `nanoclaude`), commits (D2H tail 24, H2D head 30), and writes page 1 then page 7.

   <!-- ncp-example: nonce=0x12345678 epoch=0x5EED0001 type=0x01 flags=0x00 seq=1 ref=0 arg=0x00010000 payload="nanoclaude" -->
   ```text
   01 00 0a 00 01 00 00 00 00 00 00 00 00 00 01 00 1e 6d 31 0b 6e 61 6e 6f 63 6c 61 75 64 65
   ```

4. **Prompt.** The user types `Hi` and taps send. The app sends `PROMPT` with seq 2 and xid 1 at D2H offset 24, and commits (head 46).

   <!-- ncp-example: nonce=0x12345678 epoch=0x5EED0001 type=0x02 flags=0x00 seq=2 ref=1 arg=0 payload="Hi" -->
   ```text
   02 00 02 00 02 00 00 00 01 00 00 00 00 00 00 00 82 6b 8b 38 48 69
   ```

5. **Reply.** The daemon receives the prompt, passes it to the backend and streams the answer back: a `TEXT_DELTA` (seq 2, xid 1) at H2D offset 30, then `END` (seq 3, xid 1, status `NCP_END_OK`). It commits (D2H tail 46, H2D head 76) and writes page 1, then page 7.

   <!-- ncp-example: nonce=0x12345678 epoch=0x5EED0001 type=0x03 flags=0x00 seq=2 ref=1 arg=0 payload="Hello!" -->
   ```text
   03 00 06 00 02 00 00 00 01 00 00 00 00 00 00 00 22 03 e7 d0 48 65 6c 6c 6f 21
   ```

   <!-- ncp-example: nonce=0x12345678 epoch=0x5EED0001 type=0x04 flags=0x00 seq=3 ref=1 arg=0 payload="" -->
   ```text
   04 00 00 00 03 00 00 00 01 00 00 00 00 00 00 00 f3 78 6c 56
   ```

6. **Display.** The app's next `ncp_dev_poll` sees H2D head 76; `ncp_recv` returns the `TEXT_DELTA` (shown at once) and the `END` (exchange closed). Its next commit publishes H2D tail 76, which frees that ring space for the host.

If the daemon is killed after step 4 and restarted, it attaches with a new epoch; the app's poll returns `NCP_NEW_PEER`, the open exchange is ended locally, the seed changes, and both sides start again at `HELLO` with seq 1. Frames of the old epoch still in the rings no longer pass the checksum.

`host/tests/test_ncproto_binding.py` re-encodes every frame in this section and compares it with the bytes shown, and replays the whole exchange through the library.

## 18. Constants

Every numeric constant in `ncproto.h`. `lib/ncproto/tests/check_doc.py` (run by `make -C lib/ncproto test`) fails if this table and the header differ in any name or value.

| Name | Value | Meaning |
| --- | --- | --- |
| `NCP_PROTO_VERSION` | 1 | Protocol and layout version |
| `NCP_PAGE_SIZE` | 512 | Page and sector size |
| `NCP_MAILBOX_PAGES` | 8 | Pages in the mailbox |
| `NCP_MAILBOX_SIZE` | 4096 | Mailbox size |
| `NCP_MAILBOX_ALIGN` | 512 | Required alignment of the mailbox |
| `NCP_DEV_MAGIC` | 0x424D434E | Device header magic, bytes `NCMB` |
| `NCP_HOST_MAGIC` | 0x5348434E | Host header magic, bytes `NCHS` |
| `NCP_DEV_AREA_OFF` | 0 | Device area (page 0) offset |
| `NCP_DEV_AREA_SIZE` | 512 | Device area size |
| `NCP_HOST_AREA_OFF` | 512 | Host area (pages 1 to 7) offset |
| `NCP_HOST_AREA_SIZE` | 3584 | Host area size |
| `NCP_HDR_SIZE` | 64 | Size of either side header |
| `NCP_DEV_HDR_OFF` | 0 | Device header offset |
| `NCP_D2H_RING_OFF` | 64 | D2H ring offset |
| `NCP_D2H_RING_SIZE` | 448 | D2H ring size |
| `NCP_H2D_RING_OFF` | 512 | H2D ring offset |
| `NCP_H2D_RING_SIZE` | 3520 | H2D ring size |
| `NCP_HOST_HDR_OFF` | 4032 | Host header offset |
| `NCP_HDR_MAGIC` | 0 | Header field: magic (u32) |
| `NCP_HDR_VERSION` | 4 | Header field: version (u16) |
| `NCP_HDR_PAGES` | 6 | Header field: pages (u16) |
| `NCP_HDR_NONCE` | 8 | Header field: nonce (u32) |
| `NCP_HDR_HEARTBEAT` | 12 | Header field: heartbeat (u32) |
| `NCP_HDR_HEAD` | 16 | Header field: producer offset (u32) |
| `NCP_HDR_TAIL` | 20 | Header field: consumer offset (u32) |
| `NCP_HDR_EPOCH` | 24 | Header field: epoch (u32) |
| `NCP_HDR_RESERVED` | 28 | Header field: 32 reserved bytes |
| `NCP_HDR_CRC` | 60 | Header field: CRC-32 of bytes 0 to 59 (u32) |
| `NCP_FRAME_HDR_SIZE` | 20 | Frame header size |
| `NCP_FRAME_TYPE` | 0 | Frame field: type (u8) |
| `NCP_FRAME_FLAGS` | 1 | Frame field: flags (u8) |
| `NCP_FRAME_LEN` | 2 | Frame field: payload length (u16) |
| `NCP_FRAME_SEQ` | 4 | Frame field: sequence number (u32) |
| `NCP_FRAME_REF` | 8 | Frame field: ref (u32) |
| `NCP_FRAME_ARG` | 12 | Frame field: arg (u32) |
| `NCP_FRAME_CRC` | 16 | Frame field: CRC-32 (u32) |
| `NCP_MAX_PAYLOAD` | 256 | Maximum payload bytes per frame |
| `NCP_FRAME_MAX` | 276 | Maximum frame size |
| `NCP_T_HELLO` | 0x01 | Frame type |
| `NCP_T_PROMPT` | 0x02 | Frame type |
| `NCP_T_TEXT_DELTA` | 0x03 | Frame type |
| `NCP_T_END` | 0x04 | Frame type |
| `NCP_T_ERROR` | 0x05 | Frame type |
| `NCP_T_CANCEL` | 0x06 | Frame type |
| `NCP_T_PING` | 0x07 | Frame type |
| `NCP_T_DEBUG_INJECT` | 0x08 | Frame type |
| `NCP_T_DEBUG_SCREENSHOT` | 0x09 | Frame type |
| `NCP_F_MORE` | 0x01 | Flag: text continues in the next frame |
| `NCP_F_REPLY` | 0x02 | Flag: answer to a request |
| `NCP_CAP_DEBUG_INJECT` | 0x0001 | Capability |
| `NCP_CAP_DEBUG_SCREENSHOT` | 0x0002 | Capability |
| `NCP_INJECT_SEND` | 0x0001 | `DEBUG_INJECT` arg bit: send after typing |
| `NCP_END_OK` | 0 | END status |
| `NCP_END_CANCELLED` | 1 | END status |
| `NCP_END_ERROR` | 2 | END status |
| `NCP_END_TRUNCATED` | 3 | END status |
| `NCP_END_REJECTED` | 4 | END status |
| `NCP_ERR_PROTOCOL` | 1 | ERROR code |
| `NCP_ERR_VERSION` | 2 | ERROR code |
| `NCP_ERR_UNSUPPORTED` | 3 | ERROR code |
| `NCP_ERR_BACKEND` | 4 | ERROR code |
| `NCP_ERR_BUSY` | 5 | ERROR code |
| `NCP_ERR_TOO_LONG` | 6 | ERROR code |
| `NCP_ERR_INTERNAL` | 7 | ERROR code |
| `NCP_ROLE_DEVICE` | 1 | Session role |
| `NCP_ROLE_HOST` | 2 | Session role |
| `NCP_SEQ_OK` | 0 | `ncp_seq_check`: in order |
| `NCP_SEQ_DUP` | 1 | `ncp_seq_check`: duplicate or older |
| `NCP_SEQ_GAP` | 2 | `ncp_seq_check`: frames missing |
| `NCP_DEV_COMMIT_MS` | 50 | Longest interval between device commits (the device commits every UI frame) |
| `NCP_WRITE_LIVE_MS` | 200 | Host writes only if it saw the device heartbeat move this recently |
| `NCP_HOST_COMMIT_MS` | 1000 | Longest interval between host commits |
| `NCP_ATTACH_TIMEOUT_MS` | 2000 | Host gives up on an unacknowledged epoch |
| `NCP_PEER_TIMEOUT_MS` | 5000 | Heartbeat silence shown as "peer gone" in the UI; never a write window |
| `NCP_PING_INTERVAL_MS` | 10000 | Idle `PING` interval (host) |
| `NCP_TORN_RETRIES` | 32 | Polls a frame position may stay invalid before `NCP_E_CORRUPT` |
| `NCP_TORN_MIN_MS` | 500 | Host only: time a frame position must also stay invalid before `NCP_E_CORRUPT` counts |
| `NCP_RETIRED_EPOCHS` | 4 | Abandoned host epochs the device refuses to re-adopt |
| `NCP_PROMPT_MAX` | 4096 | Maximum prompt bytes |
| `NCP_OK` | 0 | Return code: success |
| `NCP_NEW_PEER` | 1 | Return code: a new session started (send `HELLO`) |
| `NCP_E_ARG` | -1 | Return code: bad argument or call order |
| `NCP_E_MAGIC` | -2 | Return code: device magic missing or cleared |
| `NCP_E_VERSION` | -3 | Return code: version or page count mismatch |
| `NCP_E_NONCE` | -4 | Return code: nonce mismatch |
| `NCP_E_TORN` | -5 | Return code: checksum, session or sequence mismatch; retry next poll |
| `NCP_E_FULL` | -6 | Return code: ring full, nothing written |
| `NCP_E_EMPTY` | -7 | Return code: no frame waiting |
| `NCP_E_TOO_BIG` | -8 | Return code: payload over 256 bytes |
| `NCP_E_TYPE` | -9 | Return code: unknown frame type |
| `NCP_E_FLAGS` | -10 | Return code: flag not allowed for the type |
| `NCP_E_UTF8` | -11 | Return code: payload is not valid UTF-8 |
| `NCP_E_CORRUPT` | -12 | Return code: impossible state, session broken |
| `NCP_E_DETACHED` | -13 | Return code: no valid peer for this session |
| `NCP_E_PENDING` | -14 | Return code: host epoch not acknowledged yet |
| `NCP_E_DIR` | -15 | Return code: frame type not allowed in this direction |
| `NCP_E_UNSUPPORTED` | -16 | Return code: capability not advertised |
| `NCP_E_PROTO` | -17 | Return code: frame before `HELLO` |
