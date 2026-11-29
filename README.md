# ZoomPilot `top` — Toyota-B harness topology reader

A passive, read-only tool that works out which CAN network sits on each panda
bus of a Toyota-B harness, saves it persistently, and reports whether the wiring
is stock or shows the Corolla TSS3 EPS-tap repin — i.e. "what is where, and
if/what the repin still needs to change."

Based on `test` (reuses its `analyze_topology` and Toyota marker tables,
read-only).

## What this branch adds

- `openpilot/selfdrive/car/toyota_b_topology.py` — passive `can` capture →
  per-bus inventory → physical Toyota-B wire mapping: bus 0 = CAN0 (orange/green,
  TO CAR, chassis), bus 1 = CAN1 (pink/blue, passthrough), bus 2 = CAN2
  (orange/green, TO CAMERA, ADAS).
- Repin verdict from where the EPS/signer markers sit — bus 0 = stock, bus 2 =
  Corolla repin (per `tss3.py TSS3_SOURCE_BUS=2`). `0x08A` CONTROL_REQUEST alone
  is not proof, since the camera emits it on bus 2 even stock.
- Saves `/data/toyota-b-topology/<run>/{inventory,topology}.json` + `topology.md`;
  `--interpret inventory.json` re-analyzes a saved capture offline.

## Safety

Strictly passive — it never transmits CAN. It proves the electrical topology
only; exact connector pins come from comma's official Toyota_B diagram and your
annotated repin plan.

## Docs

- `TOYOTA_B_TOPOLOGY.md` — usage, safety, reference table, and verdict logic.
