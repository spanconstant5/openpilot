# `test` — first-time signer enrollment engine

A guided, parked, three-stage first-time enrollment that captures Not-Ready-To-
Drive, Ready-To-Drive, and returned-NRTD traffic to build local Toyota TSS3
signer research evidence on one car — without hard-coding the observed bus
orientation.

Based on commaai/openpilot (`bcb9f1f6e1`), building on the `start` capture
foundation. It is NOT based on the `zoom` integration branch and contains none
of its `toyota_tss3_oracle` code.

## What this branch adds

- `signer_start.py` / `signer_setup.py` — three-stage state machine with a
  parked/engagement gate, topology consensus, state differential, and a final
  local research profile.
- On-device UI — a first-time-setup button and confirmation flow on both
  standard tici and comma 4/mici, plus a parked-only onroad prompt banner.
- `signer_setup_launcher.py` — the button-facing state/action API and process
  launch.

## Topology behaviour

It works regardless of harness topology: it captures and classifies ANY bus
orientation (standard / reversed / unresolved) without hard-coding one. It does
NOT adapt to it — `automatic_control_routing = False`; a reversed or nonstandard
mapping is saved for offline analysis only and never changes panda safety or
control routing.

## Safety invariants (preserved)

- No CAN transmission or ECU diagnostic/write in the setup or start modules.
- Never captures while moving (> 0.3 m/s) or while openpilot is engaged.
- `functional_signer_ready` stays false — this branch does not create, inject,
  or load a functional signer.

## Docs

- `SIGNER_TEST.md` — operator workflow and completion boundary.
- `AGENT_HANDOFF_TEST.md` — ownership map, invariants, and review boundaries.
