# Reading the car: TSS2 and TSS3

"Main" is the car's chassis network. "Radar" is the private network between the radar and the camera. Panda bus numbers depend on how your harness is wired, so identify each network by its messages, not by its number.

Rates were measured on a 2025 Corolla Hybrid.

## Signal map

| What | TSS2 | TSS3 | TSS3 rate | Notes |
|---|---|---|---|---|
| Steering angle | `0x025`, 8 bytes | `0x025`, 32 bytes | 100 Hz | Same signal positions, longer frame |
| Precise steering angle | `0x260` | `0x030` `STEER_ANGLE` | 100 Hz | Use only when `STEER_ANGLE_STATUS` is 1 |
| Driver torque | `0x260`, raw units | `0x030`, coarse + fine, in Nm | 100 Hz | The port treats 0.6 Nm as "driver steering"; TSS2 uses 100 raw units |
| EPS fault | `0x262` | `0x030` `EPS_FAULT_INHIBIT` | 100 Hz | |
| Wheel speeds | `0x0AA` | `0x0AA` | 100 Hz | Unchanged |
| Brake pedal | `0x226` (`0x224` on some) | `0x101` `BRAKE_PRESSED` | 50 Hz | |
| Gas pedal | `0x1D2` `GAS_RELEASED` | `0x116` `GAS_PEDAL_USER` | 42 Hz | Now a position, not just on/off |
| Gear, hybrid | `0x3BC` (`0x127` on SecOC cars) | `0x127` | 61 Hz | P R N D B = 0 1 2 3 4 |
| Gear, gas | `0x3BC` | `0x3BF` | 1 Hz | P R N D = 128 64 32 16 |
| Cruise engaged | `0x1D2` | `0x08A` `CRUISE_OPERATING_LATCH` | 40 Hz | |
| Cruise main switch | `0x1D3` | `0x251` `CRUISE_MAIN_STATE` | 1 Hz | |
| Set speed | `0x1D3` | `0x08A` `SET_SPEED` in km/h, `0x251` as shown on the dash | 40 / 1 Hz | |
| Adaptive or plain cruise | `0x1D2` `CRUISE_STATE` | `0x27C` `CRUISE_MODE` | 1 Hz | 1 adaptive, 2 plain |
| Cruise buttons | | `0x0FE` | 31 Hz | Hybrid. The gas Corolla has no known `0x0FE`; its `0x24D` buttons are not mapped |
| Following distance | `0x1D3` | `0x251` `SET_VEHICLE_INTERVAL_TIME` | 1 Hz | 1 to 4 |
| Lane assist display | `0x412` | `0x412` | 1 Hz | Same ID, different layout. `LTA_MODE`: 16 off, 18 available, 20 active |
| Collision warning | `0x411` | `0x5AE` `FCW` | 5 Hz | `0x411` still exists, but the port reads `0x5AE` |
| Emergency braking | `0x344` / `0x283` | `0x08A` `PCS_BRAKE_REQUEST` | 40 Hz | |
| Blind spot | `0x3F6` | `0x3F6` | 1 Hz idle | Same bits. On a network of its own on the Corolla; the port reads it beside the camera's messages on other cars |
| Seatbelt | `0x620` | `0x2E5` | 3 Hz | |
| Doors, parking brake | `0x620` | `0x620` | 3 Hz | Same ID |
| Turn signals | `0x614` | `0x614` | 1 Hz | Same values: 1 left, 2 right, 3 none |
| Brake hold, traction control | `0x3B7` | `0x3B7` | 3 Hz | |
| Dash speed and units | `0x610` | `0x610` | 2 to 3 Hz | |
| Car ready to drive | | `0x51E` `READY_STATUS` | 1 Hz | |
| Speed limit signs | `0x489` | `0x489` | 1 Hz | Same ID |

A blank TSS2 cell means the TSS2 port doesn't read it from a single equivalent message.

## Radar

| | TSS2 | TSS3 |
|---|---|---|
| Messages | `0x180`-`0x18F` and `0x190`-`0x19F` | `0x180`-`0x185` |
| Size | 8 bytes | 64 bytes |
| Objects | 16, one per message pair | 24, in three banks of eight |
| Layout | Distance and speed together | Distance and side offset in `0x180`-`0x182`, relative speed and track state in `0x183`-`0x185` |
| Rate | 20 Hz | 20 Hz |

Pair the banks: `0x180` with `0x183`, `0x181` with `0x184`, `0x182` with `0x185`. Use both halves from the same cycle. Skip a slot when `TRACK_STATE` is 0 or the distance is 0 or at its maximum.

`0x186` to `0x18C`, `0x200`, `0x201` and `0x230` are also there and are not decoded.

## TSS2 IDs that mean something else now

These will give you wrong data instead of an error.

| ID | On TSS2 | On TSS3 (measured) |
|---|---|---|
| `0x183` | Signed gas/brake command on SecOC cars | Radar object speeds, 64 bytes |
| `0x180`-`0x18C` | One radar object each | Packed radar data, 48 or 64 bytes |
| `0x160` | 8-byte message on older driver-support units | 32 bytes at 40 Hz on the radar network |
| `0x230` | Brake data | 64 bytes on the radar network |
| `0x371` | Lane assist data, 8 bytes | 32 bytes, layout not mapped |
| `0x3FC` | Solar sensor | 20 Hz on this car, so probably something else |
| `0x176` | Cruise state on SecOC cars | Still sent, but the cruise bits stayed 0 with cruise engaged |

## TSS2 messages that are gone

Not seen at all on the 2025 Corolla Hybrid:

`0x024` `0x0B4` `0x131` `0x191` `0x1C4` `0x1D2` `0x1D3` `0x224` `0x226` `0x260` `0x262` `0x283` `0x2E4` `0x2E6` `0x343` `0x344` `0x399` `0x3BC`

## Checksums

The usual Toyota checksum still applies, but **on 32-byte frames it sits in byte 7 and covers only the first 8 bytes**:

```
checksum = (sum of bytes 0..6 + 8 + ID high byte + ID low byte) & 0xFF
```

This matched every frame of `0x025`, `0x030`, `0x081`, `0x08A`, `0x101` and `0x127`. The CSV in `data/` marks every message where it holds. Radar messages use a 16-bit checksum in bytes 0 and 1 instead.
