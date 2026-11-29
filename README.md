# ZoomPilot `test` — first-time signer enrollment engine

A guided, parked, three-stage first-time enrollment that captures Not-Ready-To-
Drive, Ready-To-Drive, and returned-NRTD traffic to build local Toyota TSS3
signer research evidence on one car — without hard-coding the observed bus
orientation.

Based on commaai/openpilot; builds on the `start` capture foundation.

## What this branch adds

- `signer_start.py` / `signer_setup.py` — three-stage state machine with a
  parked/engagement gate, topology consensus, state differential, and a final
  local research profile.
- On-device UI — a first-time-setup button and confirmation flow on both
  standard tici and comma 4/mici, plus a parked-only onroad prompt banner.
- `signer_setup_launcher.py` — the button-facing state/action API and process
  launch.

## Safety invariants (preserved)

- No CAN transmission or ECU diagnostic/write in the setup or start modules.
- Never captures while moving (> 0.3 m/s) or while openpilot is engaged.
- A reversed or analysis-only topology is saved for study but never changes
  panda safety or control routing automatically.
- `functional_signer_ready` stays false — this branch does not create, inject,
  or load a functional signer.

## Docs & related

- `SIGNER_TEST.md` — operator workflow and completion boundary.
- `AGENT_HANDOFF_TEST.md` — ownership map, invariants, and review boundaries.
- `start` is the capture foundation; `top` adds Toyota-B topology
  interpretation; `zoom` is the main Corolla TSS3 signer integration.
