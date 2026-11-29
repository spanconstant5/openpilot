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

## Running it — three parked captures

Open **Settings → Developer → First-Time Signer Setup**, then run all three
stages. Each capture is passive and takes about 60 seconds; the car stays parked
and openpilot disengaged throughout.

**1. Initial NRTD**
- Park outside or in a ventilated area and apply the parking brake.
- Put the ignition fully ON without starting the engine or entering READY.
- The dashboard must be awake and exchanging CAN traffic; keep openpilot
  disengaged.
- Don't touch the pedals, cruise buttons, LTA button, doors, or other controls.
- Tap **CAPTURE NRTD** and wait ~60 s.

**2. READY**
- Start the vehicle normally; keep it in Park with the parking brake applied.
- Confirm the dash shows READY / running.
- Do not engage cruise or openpilot; leave the factory LTA setting unchanged.
- Tap **CAPTURE READY** and wait ~60 s.

**3. Returned NRTD**
- Turn the vehicle off, then return to ignition ON — do not start it or enter
  READY.
- Confirm the dashboard is awake.
- Tap the final **CAPTURE NRTD** and wait ~60 s.

If a capture says **rejected, stopped, no CAN, or moving**, photograph the
message and retry that stage — don't start the whole process over unless
prompted. The result is saved to `/data` as an evidence profile
(`profile.json` + `HANDOFF.md`).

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
