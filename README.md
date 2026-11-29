# ZoomPilot `start` — topology-first signer research capture

The original passive, read-only capture foundation for the Toyota TSS3 Corolla
oracle/signer research. The later `test` enrollment engine is built on top of
this.

Based on commaai/openpilot.

## What this branch adds

- `openpilot/selfdrive/car/signer_start.py` — a topology-first, per-vehicle
  passive CAN capture. It records only what openpilot already sees; it never
  transmits CAN, opens a diagnostic session, reads ECU memory, or writes
  RAM/flash.
- Classifies the physical CAN0/CAN2 bus roles from Toyota markers
  (`analyze_topology`) instead of trusting traffic volume.
- Compares a capture against Calvin's span reference and reports the gaps.
- Links the Calvin TSK (RAM/flash) dumper handoff for follow-on EPS dump work.
- `diagnostics`: a persistent archive and LAN viewer for captured research
  packages.

## Safety

Research tooling, strictly passive on CAN. Nothing on this branch creates,
injects, or loads a functional signer.

## Docs & related

- `SIGNER_START.md` — tool workflow and completion boundary.
- `test` builds the guided first-time enrollment engine on this foundation;
  `top` adds Toyota-B harness topology interpretation; `zoom` is the main
  Corolla TSS3 signer integration.
