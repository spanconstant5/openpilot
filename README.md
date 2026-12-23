# Porting Toyota TSS 3.0 cars

Notes on the CAN messages used by Toyota Safety Sense 3.0 (TSS3), and how they differ from TSS2, for people working on openpilot-style car ports.

**The short version:** on TSS2, steering, gas/brake and emergency braking each have their own message. On TSS3 they share one 32-byte signed message, `0x08A`. None of the TSS2 command messages exist, so a TSS2 port cannot be adapted by changing a few IDs.

> **Disclaimer:** the measurements here come from one car, my 2025 Corolla Hybrid. So far we are finding that the signals are most likely the same on other TSS3 cars, but that is not confirmed for every model. Check them against your own car before relying on them.

## What changed

| | TSS2 | TSS3 |
|---|---|---|
| Steering command | `0x2E4` torque, or `0x191` angle | `0x08A`, angle only |
| Gas/brake command | `0x343` | `0x08A`, the same message |
| Emergency braking request | `0x344` / `0x283` | `0x08A`, the same message |
| Signed commands (SecOC) | Only some cars, such as RAV4 Prime and Sienna | Yes |
| Frame size | 8 bytes | 32 bytes for the key messages, up to 64 for radar |
| Driver steering torque | `0x260`, raw units | `0x030`, in Nm |
| EPS accepted / refused | `0x262` | `0x081` |
| Radar | One object per message | Eight objects per message |

## Is my car TSS3?

Record a log with the car on, then run:

```
python tools/scan_log.py my_drive.log
```

It reads openpilot `rlog` files (needs an openpilot checkout) and `candump -L` text files (needs nothing extra). It reports IDs, sizes and rates only, never message contents.

By hand: a 32-byte `0x08A` at 40 Hz with a 32-byte `0x030` at 100 Hz means TSS3. `0x2E4`, `0x343` or `0x260` means TSS2.

## Contents

- [docs/signals.md](docs/signals.md): where to read each car signal, TSS2 next to TSS3, and TSS2 IDs that now mean something else
- [docs/commands.md](docs/commands.md): the `0x08A` command, its reply, signing, timing and limits
- [docs/porting-checklist.md](docs/porting-checklist.md): suggested order of work and known dead ends
- [dbc/](dbc): signal definitions for the main network and the radar
- [data/corolla_hybrid_2025_messages.csv](data/corolla_hybrid_2025_messages.csv): every message seen on one car, with size and rate

## Where this comes from

- **Measured:** a 2025 Corolla Hybrid (US). Message lists and rates come from eight one-minute clips; the main network was silent in one of them.
- **From code:** the public opendbc TSS3 port, which lists the Corolla 2023, Corolla Hybrid 2025, Crown Hybrid 2024 and Camry Hybrid 2026. I did not measure the other three cars.
- TSS2 details come from opendbc.

Signals named `UNKNOWN` really are unknown. Check everything against your own car.

## What this does not cover

Commands on `0x08A` must carry a valid signature. This repo describes the message, not how to produce or bypass that signature, and it contains no keys, firmware or payloads. Reading signals needs none of that.

This is research, not a driving system. Wrong steering or brake commands can cause a crash. Follow your local laws and test safely.

Before you share a log, note that `0x580` to `0x582` carry the car's VIN, and openpilot logs contain GPS positions.

## Credits

Signal definitions come from [commaai/opendbc](https://github.com/commaai/opendbc), [sunnypilot/opendbc](https://github.com/sunnypilot/opendbc) and [kaikozlov's](https://github.com/kaikozlov) TSS3 port. MIT licensed, see [LICENSE](LICENSE). Not affiliated with Toyota.
