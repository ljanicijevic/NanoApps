# Device

The one iPod this project develops and tests against. Update this file when something here is measured or changes, and add a dated line to `docs/DECISIONS.md` if the change affects a decision.

| Property | Value |
| --- | --- |
| Model | iPod nano 7th generation |
| USB product ID | `0x1267` |
| Capacity | 16 GB |
| Hardware revision (2012 or 2015) | Not yet recorded, see #13 |
| Software | NanoApps installed |
| Host | macOS on Apple silicon |

## Notes

- The iPod is a single shared resource. Any command that touches it runs under the device lock on `/tmp/nanoapps-device.lock` (see `HANDOFF-nanoclaude.md`, Parallelism and Verification).
- The hardware revision decides which firmware image applies. Firmware work is human-only (see Safety rails), so agents never need to act on it, but it must be recorded before anyone reasons about revision-specific behaviour.
