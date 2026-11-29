# Toyota-B harness topology reader (`top`)

Figure out **what is wired where** on a Toyota-B harness by reading the CAN the
comma device already sees, save it to a persistent file, and interpret whether
the wiring is stock or shows the Corolla TSS3 repin — and **if/what still needs
to change**.

- Tool: `openpilot/selfdrive/car/toyota_b_topology.py`
- Tests: `openpilot/selfdrive/car/tests/test_toyota_b_topology.py`
- Output (persistent): `/data/toyota-b-topology/<timestamp>-<pid>/`

## Safety

**Strictly passive. It never transmits CAN.** It only subscribes to the `can`
stream that `pandad` already publishes — the same data openpilot is already
receiving — and writes files. No diagnostic session, no SecurityAccess, no ECU
read/write. This matches `signer_start.py`'s #1 invariant (no CAN transmission),
and the Toyota marker tables are imported from `signer_start.py` so there is a
single source of truth; this tool does not modify the capture engine or the
topology thresholds.

## Run it on the car

```bash
# capture 60s of CAN (starts on the first frame), interpret, and save
cd /data/openpilot
python -m openpilot.selfdrive.car.toyota_b_topology

# shorter capture / custom location
python -m openpilot.selfdrive.car.toyota_b_topology --duration 30 --output-root /data/toyota-b-topology

# re-interpret a saved capture later, anywhere (no car needed)
python -m openpilot.selfdrive.car.toyota_b_topology --interpret /data/toyota-b-topology/<run>/inventory.json
```

For a meaningful result, capture with the car in **Ready-To-Drive** and
openpilot **disengaged** so EPS traffic is present on the bus.

Each run writes three files to the run directory, plus a `LATEST` pointer:
- `inventory.json` — raw per-bus `{bus: {address: {count, ...}}}` (re-interpretable offline)
- `topology.json` — the full interpreted report
- `topology.md` — the human-readable summary (printed at the end of a run)

## Stock Toyota-B reference (comma official diagram)

| panda bus | wire | colours (H/L) | connector | network |
|---|---|---|---|---|
| 0 | CAN0 | orange / green | TO CAR (TE 1376106-1) | car-side ADAS / chassis |
| 1 | CAN1 | pink / blue | both (passthrough) | powertrain / body |
| 2 | CAN2 | orange / green | TO CAMERA (TE 1318386-1) | camera-side ADAS |

Power: IGN = brown, GND = black. All wires UL1007 26AWG. Comma connector =
Molex 501646-1800. **Pin-level** detail is deliberately not hard-coded in the
tool — use the official diagram and your annotated repin plan for exact pins;
the tool proves the *electrical* topology, not the pinout.

## How the verdict works

`analyze_topology()` (shared with `signer_start.py`) classifies bus 0 vs bus 2
from Toyota markers: **chassis markers** = powertrain IDs forwarded to the car
side (`0x030` EPS, `0x0AA` wheel speeds, `0x101` brake, `0x116` gas, `0x260`
steer torque, …); **camera markers** = ADAS IDs the camera emits (`0x2E4` LKA,
`0x180-0x185` radar, `0x191` LTA, `0x412` LKAS HUD, `0x08A` CONTROL_REQUEST).

The repin discriminator is **where the EPS/signer markers sit**, *not* `0x08A`:

- `0x08A` CONTROL_REQUEST is on bus 2 **even on a stock harness** (the camera
  emits it), so it cannot prove a repin by itself.
- The Corolla EPS-tap repin moves the **EPS/signer** path — `0x030` EPS status,
  `0x7A1`/`0x7A9` EPS diag, `0x777` signer transport — from **bus 0 (stock)** to
  **bus 2**, matching `opendbc/car/toyota/tss3.py: TSS3_SOURCE_BUS = 2`
  (`TSS3_CHASSIS_BUS = 0` for the other TSS3 ports).

Verdict outcomes:

| EPS/signer path observed on | verdict | repin needed |
|---|---|---|
| bus 0 | stock Toyota-B wiring | **yes** — repin must move it to bus 2 |
| bus 2 | Corolla EPS-tap repin present | no (confirm pins physically) |
| other bus | nonstandard — verify harness | yes |
| not seen | inconclusive — recapture in Ready-To-Drive | — |

Because the EPS-tap puts a *chassis* marker (`0x030`) on the *camera* bus,
`analyze_topology()` may report `resolved_reversed`/`resolved_nonstandard` after
a repin — that is expected for this repin, not an error. The `top` verdict is
driven by the EPS-path location, and reports the shared status alongside it.

## Limitations

- Confirms the **electrical** topology, not the physical pin map. Pair it with
  the official diagram and your repin plan (the annotated copy) for the pins.
- `CAN1` (bus 1, passthrough) is captured and reported but not profiled for
  side; it is the powertrain/body passthrough on a stock Toyota-B.
- The repin discriminator encodes the **Corolla** intent (`TSS3_SOURCE_BUS=2`).
  Other TSS3 ports keep the signer on bus 0; adjust `COROLLA_REPIN` if porting.
