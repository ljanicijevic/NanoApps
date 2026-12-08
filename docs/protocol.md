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

The mailbox is one block of `NCP_MAILBOX_SIZE` = 4096 bytes (8 sectors) inside the app's heap.

- The app allocates at least 4096 + 511 bytes with `hb_os_alloc` and places the mailbox at the first 512-byte-aligned address inside the block, so every page is exactly one sector.
- Page 0 is **device-owned**: only the device writes it. Pages 1 to 7 are the **host area**: only the host writes them. The device never stores to pages 1 to 7 and the host never writes sector 0. This matters because host writes are whole sectors: a host write to page 0 would overwrite device state with a stale copy.
- The app publishes the mailbox with `hb_trace_log("NCMB", address, nonce)`. The daemon finds that entry in the trace ring (as `./start trace` does), reads page 0 at `address` and calls `ncp_mailbox_check(page0, nonce)`. P1-02 may replace the trace-ring handshake with a better slot; nothing below depends on how the address is found.

### 2.1 Layout

| Offset | Size | Page | Owner | Content |
| --- | --- | --- | --- | --- |
| 0 (`0x000`) | 64 | 0 | device | Device header (section 3) |
| 64 (`0x040`) | 448 | 0 | device | D2H ring: device-to-host frames |
| 512 (`0x200`) | 3520 | 1 to 7 | host | H2D ring: host-to-device frames |
| 4032 (`0xFC0`) | 64 | 7 | host | Host header (section 3) |

The host header sits at the very end of the mailbox, so that in a host write cycle the header sector (page 7) is naturally the last sector written. The device header sits at the very start of page 0, so that a host read, which copies the page from low to high addresses, sees the header before the ring bytes it describes.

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
5. **head** and **tail** must be inside their rings, and may only move forward: a peer head never moves back towards our tail, and a peer tail never moves past our head (`NCP_E_CORRUPT`).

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
| 16 | u32 | crc | CRC-32 of header bytes 0 to 15, continued over the payload |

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

- **Device.** `ncp_send` writes the frame bytes into the D2H ring. `ncp_commit` then rewrites the 64-byte device header with the new `head`, `tail`, `epoch`, the incremented `heartbeat` and the checksum. The two happen in program order on the device CPU. If the USB read path does not see CPU stores directly (for example a DMA read past a write-back cache), the device transport cleans the data cache for page 0 after each commit; P1-07 determines whether that is needed.
- **Host.** `ncp_send` writes frame bytes into the host's image of the H2D ring and `ncp_commit` rewrites the host header in the image. The host then writes the changed ring sectors first, in ascending order, and the header sector (page 7) last, one sector per SCSI write. `host_writes(previous, current)` in the Python binding returns exactly that list. Page 7 also holds ring bytes 3520 to 4031 of the mailbox; they go out with the header in that last write, which is safe because the frame checksum covers them.
- **Init.** `ncp_dev_init` clears the magic, zeroes the rest of page 0, writes the header without the magic, and writes the magic last.
- **Teardown.** `ncp_dev_teardown` clears the magic first, then zeroes the rest of page 0.

## 8. Torn reads

The reader of a page MUST assume that any read may mix bytes from before and after a concurrent write, at any granularity. The rule that follows: **a reader acts on the old state or on the new state, never on a mix.**

1. The reader takes a copy of the peer header and validates it (section 3). If the checksum fails, it keeps its previous view of the peer (`NCP_E_TORN`) and tries again on its next poll.
2. The reader only reads frames between its own `tail` and the peer's validated `head`. Each frame is copied out of the ring and its frame checksum verified before anything in it is used. If the checksum fails, or the header claims more bytes than the published `head` covers, the frame is not consumed and `ncp_recv` returns `NCP_E_TORN`; the next poll reads it again.
3. A frame that still fails after `NCP_TORN_RETRIES` = 3 further polls at the same position cannot be a torn read: `ncp_recv` returns `NCP_E_CORRUPT` and the session is broken (section 9.3).

The test suite checks this rule by building every prefix/suffix split and thousands of random byte mixes of a page before and after a write, and by mixing whole sectors of the host area.

## 9. Session lifecycle

### 9.1 Device

1. Allocate and align the block, then `ncp_dev_init(&s, mb, nonce, caps)`. The nonce MUST be non-zero and SHOULD be random (for example a timer value mixed with the address). A new nonce MUST be used every time the mailbox is initialised.
2. Publish `NCMB` (address, nonce) in the trace ring.
3. Every `NCP_DEV_COMMIT_MS` = 250 ms at most, even when idle: `ncp_dev_poll`, then `ncp_recv` until it returns something other than `NCP_OK` or `NCP_GAP`, then `ncp_send` queued frames, then `ncp_commit`.
4. `ncp_dev_poll` returns `NCP_NEW_PEER` when a valid host header carries an epoch the device has not adopted. The device then adopts that host's view of both rings: it rebases its H2D `tail` on the host's `head` and its D2H `head` on the host's `tail`, so anything it had queued for an earlier host is dropped. Sequence numbers restart at 1 in both directions. The device sends `HELLO` and treats any exchange in progress as ended.
5. On exit: `ncp_dev_teardown`, then keep the block allocated for at least `NCP_TEARDOWN_GRACE_MS` = 1000 ms before `hb_os_free`, so that a host write already checked against the old magic lands in memory that is still the mailbox.

### 9.2 Host

1. **Attach.** Read page 0 and call `ncp_host_attach(&s, image, nonce, epoch, caps)` with a non-zero epoch that differs from the epoch in the device header (a random 32-bit value is fine). The library zeroes the host area of the image, sets the H2D `head` to the device's current H2D `tail` and its own D2H `tail` to the device's current D2H `head`, and writes the host header. The host then writes all seven host sectors, page 7 last.
2. **Poll.** Read page 0 into the image and call `ncp_host_poll`.
   - `NCP_E_PENDING`: the device has not adopted the epoch yet. The host keeps committing and writing its header sector, but no frames can be sent or received.
   - `NCP_NEW_PEER`: first acknowledgement. Sequence numbers start at 1; send `HELLO`.
   - `NCP_OK`: normal cycle: `ncp_recv` until it stops returning `NCP_OK` or `NCP_GAP`, `ncp_send`, `ncp_commit`, write.
   - `NCP_E_TORN`: write nothing this cycle.
   - `NCP_E_MAGIC`, `NCP_E_NONCE`, `NCP_E_VERSION`, `NCP_E_DETACHED`, `NCP_E_CORRUPT`: stop writing to this address (section 9.3).
3. **Write guard.** The host MUST NOT write a sector unless the page 0 read immediately before that write passes `ncp_host_write_ok(page0, nonce)`: device magic present and nonce equal. The read used for `ncp_host_poll` counts for the first sector of a cycle; each further sector needs a fresh read. The guard checks only the magic and the nonce, which never change while a session is live, so a torn read of the rest of the header does not block a write. The time from a guard read to the end of its write MUST stay below `NCP_TEARDOWN_GRACE_MS`.
4. **Hung device.** The host MUST NOT write while the device heartbeat has stayed unchanged for more than `NCP_PEER_TIMEOUT_MS` = 5000 ms. A frozen heartbeat with an intact magic can mean the app died without tearing down, and its block may already be reused. Writing resumes when the heartbeat moves again.
5. **Detach.** A host that shuts down cleanly MAY write one last header with magic 0; the device then reports detached.

### 9.3 Ending and recovering a session

| Event | Seen by | What happens |
| --- | --- | --- |
| App exits | host: `NCP_E_MAGIC` | The host stops writing and goes back to discovery (trace ring). |
| App relaunched, same address | host: `NCP_E_NONCE` (or `NCP_E_MAGIC` while the app initialises) | Same as above; attach to the new nonce. |
| Daemon restarts | device: `NCP_NEW_PEER` | The new host attaches with a new epoch; the device rebases, restarts sequence numbers and sends `HELLO`. The old host, if still running, gets `NCP_E_DETACHED`. |
| Host header missing or for another nonce | device: `NCP_E_DETACHED` | The device keeps its page valid and keeps committing; the UI shows the daemon as offline. |
| `NCP_E_CORRUPT` on the host | host | Re-attach with a new epoch. |
| `NCP_E_CORRUPT` on the device | device | `ncp_dev_teardown`, then `ncp_dev_init` with a new nonce and republish `NCMB`. |

## 10. Sequence numbers

- Each direction has its own counter. Within a session (one adopted host epoch), the first frame each side sends has `seq` 1 and every later frame increments it by 1. The counter wraps modulo 2^32: after `0xFFFFFFFF` comes 0, and 0 is a valid sequence number after a wrap.
- `ncp_send` assigns `seq`; a send that fails (`NCP_E_FULL` or any error) does not use up a number.
- The receiver keeps `expected`, the next sequence number it wants. For each frame it computes `d = (seq - expected) mod 2^32`:
  - `d == 0`: in order. Deliver; `expected = seq + 1`.
  - `1 <= d < 2^31`: **gap**, `d` frames are missing. Deliver the frame and set `expected = seq + 1`. `ncp_recv` returns `NCP_GAP` and records the size in `last_gap`. The receiver SHOULD log it and MAY send `ERROR` with `NCP_ERR_PROTOCOL`. If the gap falls inside a reply, the device marks the reply as incomplete.
  - `d >= 2^31`: **duplicate** or older frame. Drop it without delivering it. `ncp_recv` does this silently and counts it in `rx_dups`.
- The rings deliver every frame exactly once and in order, so gaps and duplicates only appear if a writer misbehaves (for example a host that rewinds after a failed write). The rules exist so that such a fault cannot replay or reorder text.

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
| 1 | `NCP_ERR_PROTOCOL` | A frame was rejected (`NCP_E_TYPE`, `NCP_E_DIR`, `NCP_E_FLAGS`, `NCP_E_UTF8`, `NCP_E_PROTO`), or a sequence gap | `seq` of the offending frame |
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

- **Heartbeats.** Each commit increments the committing side's `heartbeat`. The device commits at least every `NCP_DEV_COMMIT_MS` = 250 ms; the host commits and writes its header sector at least every `NCP_HOST_COMMIT_MS` = 1000 ms, even when idle. `ncp_session_info` reports the last validated `peer_heartbeat`; the caller times it, since the library has no clock.
- **Peer timeout.** A heartbeat that has not changed for `NCP_PEER_TIMEOUT_MS` = 5000 ms means the peer is gone or hung. The host then stops writing (section 9.2, step 4). The device shows the daemon as offline and keeps any open exchange open; when the host returns with a new epoch, the device ends it locally (section 9.1, step 4).
- **PING.** Either side MAY send `PING` with any token in `ref`. The receiver answers promptly with `PING` + `NCP_F_REPLY`, the same `ref`, and the same payload. The host SHOULD send a `PING` every `NCP_PING_INTERVAL_MS` = 10000 ms when idle, and uses the reply to measure the full frame round trip, which heartbeats alone do not prove.
- **Slow links.** Nothing in the protocol depends on the round-trip time except throughput. All timeouts are at least 10 times a 500 ms round trip. If P1-02 measures a slower link, raise the timing constants together; streaming gets choppier, but nothing breaks.

## 16. Library API

`ncproto.h` is pure C99 with no I/O, no allocation and no globals, using only `<stdint.h>`, `<stddef.h>`, `<stdbool.h>` and `<string.h>`. The caller provides the mailbox memory and the `ncp_session`. The device build compiles with the flags from `sdk/hb_app.mk` and needs only `memcpy`, `memset` and `memcmp` (`make -C lib/ncproto device-check`).

| Function | Role | Purpose |
| --- | --- | --- |
| `ncp_dev_init` | device | Initialise and publish page 0 |
| `ncp_dev_poll` | device | Validate the host header; adopt a new epoch |
| `ncp_dev_teardown` | device | Clear the magic, then zero page 0 |
| `ncp_host_attach` | host | Validate page 0 and write a fresh host area for a new epoch |
| `ncp_host_poll` | host | Validate a fresh page 0 read |
| `ncp_host_write_ok` | host | Write guard: magic and nonce on a fresh page 0 read |
| `ncp_mailbox_check` | host | Full validation of a page 0 read (discovery) |
| `ncp_send` | both | Queue a frame in the outbound ring |
| `ncp_recv` | both | Take the next valid frame from the inbound ring |
| `ncp_commit` | both | Publish the own header |
| `ncp_session_info` | both | Read counters and state (`ncp_info`) |
| `ncp_frame_encode`, `ncp_frame_decode`, `ncp_frame_check_dir` | any | Frame codec and direction rules |
| `ncp_seq_check`, `ncp_ring_used`, `ncp_ring_free` | any | Sequence and ring arithmetic |
| `ncp_crc32`, `ncp_utf8_valid`, `ncp_utf8_cut` | any | Checksums and text |
| `ncp_session_size`, `ncp_info_size` | any | Struct sizes for bindings |

Device-role calls write only page 0; host-role calls write only pages 1 to 7 of the image. The unit tests check both properties on every call.

The Python binding (`host/nanoclaude/ncproto.py`) wraps these as `Session.device()`, `Session.host()`, `dev_poll()`, `host_poll()`, `teardown()`, `send()`, `recv()`, `recv_all()`, `commit()`, `info()`, plus `encode()`, `decode()`, `crc32()`, `utf8_valid()`, `utf8_cut()`, `chunk_utf8()`, `seq_check()`, `check_dir()`, `mailbox_check()`, `write_ok()` and `host_writes()`.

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

1. **Discovery and attach.** The daemon finds `NCMB 0x... 0x12345678` in the trace ring, reads page 0 and gets `NCP_OK` from `ncp_mailbox_check`. It picks epoch `0x5EED0001`, calls `ncp_host_attach` (H2D head 0, D2H tail 0, heartbeat 1), and writes pages 1 to 7, page 7 last, each after a page 0 read that passes `ncp_host_write_ok`.
2. **Adoption.** On its next tick the app's `ncp_dev_poll` returns `NCP_NEW_PEER`. The app sends its `HELLO` (seq 1, version 1, capabilities 3, payload `ipod`) and commits: the device header now has head 24, epoch `0x5EED0001`.

   <!-- ncp-example: type=0x01 flags=0x00 seq=1 ref=0 arg=0x00010003 payload="ipod" -->
   ```text
   01 00 04 00 01 00 00 00 00 00 00 00 03 00 01 00 ea 30 c4 30 69 70 6f 64
   ```

3. **Host HELLO.** The daemon's `ncp_host_poll` returns `NCP_NEW_PEER`; `ncp_recv` delivers the device `HELLO` (capabilities 3, so debug frames are allowed). The daemon sends its own `HELLO` (seq 1, capabilities 0, payload `nanoclaude`), commits (D2H tail 24, H2D head 30), and writes page 1 then page 7.

   <!-- ncp-example: type=0x01 flags=0x00 seq=1 ref=0 arg=0x00010000 payload="nanoclaude" -->
   ```text
   01 00 0a 00 01 00 00 00 00 00 00 00 00 00 01 00 0b 09 a8 cc 6e 61 6e 6f 63 6c 61 75 64 65
   ```

4. **Prompt.** The user types `Hi` and taps send. The app sends `PROMPT` with seq 2 and xid 1 at D2H offset 24, and commits (head 46).

   <!-- ncp-example: type=0x02 flags=0x00 seq=2 ref=1 arg=0 payload="Hi" -->
   ```text
   02 00 02 00 02 00 00 00 01 00 00 00 00 00 00 00 cf 32 0d e7 48 69
   ```

5. **Reply.** The daemon receives the prompt, passes it to the backend and streams the answer back: a `TEXT_DELTA` (seq 2, xid 1) at H2D offset 30, then `END` (seq 3, xid 1, status `NCP_END_OK`). It commits (D2H tail 46, H2D head 76) and writes page 1, then page 7.

   <!-- ncp-example: type=0x03 flags=0x00 seq=2 ref=1 arg=0 payload="Hello!" -->
   ```text
   03 00 06 00 02 00 00 00 01 00 00 00 00 00 00 00 75 66 41 a1 48 65 6c 6c 6f 21
   ```

   <!-- ncp-example: type=0x04 flags=0x00 seq=3 ref=1 arg=0 payload="" -->
   ```text
   04 00 00 00 03 00 00 00 01 00 00 00 00 00 00 00 bc d5 be 83
   ```

6. **Display.** The app's next `ncp_dev_poll` sees H2D head 76; `ncp_recv` returns the `TEXT_DELTA` (shown at once) and the `END` (exchange closed). Its next commit publishes H2D tail 76, which frees that ring space for the host.

If the daemon is killed after step 4 and restarted, it attaches with a new epoch; the app's poll returns `NCP_NEW_PEER`, the open exchange is ended locally, and both sides start again at `HELLO` with seq 1.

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
| `NCP_DEV_COMMIT_MS` | 250 | Longest interval between device commits |
| `NCP_HOST_COMMIT_MS` | 1000 | Longest interval between host commits |
| `NCP_PEER_TIMEOUT_MS` | 5000 | Heartbeat silence that means the peer is gone |
| `NCP_PING_INTERVAL_MS` | 10000 | Idle `PING` interval (host) |
| `NCP_TEARDOWN_GRACE_MS` | 1000 | Delay between teardown and freeing the block |
| `NCP_TORN_RETRIES` | 3 | Torn polls at one position before `NCP_E_CORRUPT` |
| `NCP_PROMPT_MAX` | 4096 | Maximum prompt bytes |
| `NCP_OK` | 0 | Return code: success |
| `NCP_NEW_PEER` | 1 | Return code: a new session started (send `HELLO`) |
| `NCP_GAP` | 2 | Return code: frame delivered after a sequence gap |
| `NCP_E_ARG` | -1 | Return code: bad argument or call order |
| `NCP_E_MAGIC` | -2 | Return code: device magic missing or cleared |
| `NCP_E_VERSION` | -3 | Return code: version or page count mismatch |
| `NCP_E_NONCE` | -4 | Return code: nonce mismatch |
| `NCP_E_TORN` | -5 | Return code: checksum mismatch, retry next poll |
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
