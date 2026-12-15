# `test` — first-time signer enrollment engine

A guided, parked, three-stage first-time enrollment that captures Not-Ready-To-
Drive, Ready-To-Drive, and returned-NRTD traffic to build local Toyota TSS3
signer research evidence on one car — without hard-coding the observed bus
orientation.

Based on commaai/openpilot 1.0 (`5df3948e31`, December 15, 2026), building on the `start` capture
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
- A discovery-only `pandad` relay request that verifies Panda `noOutput` before
  temporarily separating CAN0/CAN2, then releases the override automatically.

## Running it — three parked captures

Open **Settings → Developer → First-Time Signer Setup**, then run all three
stages. Each capture is receive-only and takes about 60 seconds. It temporarily
isolates stock camera/FRC assistance, so the car must remain physically parked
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

For the known Toyota TSS3 harness, it can classify either supported CAN0/CAN2
orientation (standard or reversed) before openpilot has fingerprinted the car.
The selected TSS3 marker profile is explicitly recorded as an operator test
hint, not inferred identity. It does NOT adapt driving behavior to the result —
`automatic_control_routing = False`; the mapping is saved for offline analysis
and never selects a control safety policy or message route.

## Safety invariants (preserved)

- No CAN transmission or ECU diagnostic/write in the setup or start modules.
- Rejects observed speed above 0.3 m/s or openpilot engagement. While CP remains
  `MOCK`, that speed signal cannot prove the car is stationary, so physical
  parking is a mandatory operator precondition.
- Verifies `noOutput` and `controlsAllowed=false` before and throughout relay
  separation; rejects a capture if the buses remain mirrored.
- `functional_signer_ready` stays false — this branch does not create, inject,
  or load a functional signer.

## Docs

- `SIGNER_TEST.md` — operator workflow and completion boundary.
- `AGENT_HANDOFF_TEST.md` — ownership map, invariants, and review boundaries.
