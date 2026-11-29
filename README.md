# `start` — topology-first signer research capture

> **⚠️ Read before you run anything.** This is experimental Toyota TSS3 research
> on a real car. `start` / `test` capture is passive and parked-only, but the
> integration branches (`zoom`, `op`, `op-dev`, and the fork ports) are
> experimental and **do affect vehicle control**. Read the branch's README — and
> `SIGNER_TEST.md` for the capture workflow — before flashing or running
> anything. Own-vehicle research: you drive, you follow the law where you live,
> and you carry the risk.

The original passive, read-only capture foundation for the Toyota TSS3 Corolla
oracle/signer research. The `test` enrollment engine is built on top of this.

Based on commaai/openpilot (independent of the `zoom` integration branch).

## What this branch adds

- `openpilot/selfdrive/car/signer_start.py` — a topology-first, per-vehicle
  passive CAN capture. It records only what openpilot already sees; it never
  transmits CAN, opens a diagnostic session, reads ECU memory, or writes
  RAM/flash.
- Classifies the physical CAN0/CAN2 bus roles from Toyota markers
  (`analyze_topology`) instead of trusting traffic volume.
- Compares a capture against Calvin's span reference and reports the gaps.
- Links the Calvin TSK (RAM/flash) dumper handoff for follow-on EPS dump work.
- `diagnostics`: a persistent archive and LAN viewer for captured packages.

## Safety

Research tooling, strictly passive on CAN. Nothing here creates, injects, or
loads a functional signer.

## Docs & related

- `SIGNER_START.md` — tool workflow and completion boundary.
- `test` builds the guided first-time enrollment engine on this; `top` adds
  Toyota-B harness topology interpretation.
