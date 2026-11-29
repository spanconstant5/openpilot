# Agent handoff: `test` first-time enrollment

## Base and intent

- Base: commaai/openpilot `bcb9f1f6e1` (2026-11-28).
- Destination: `spanconstant5/openpilot:test`.
- Scope: collect and persist first-time signer research evidence on one parked car without hard-coding its observed bus orientation.
- Non-goal: this branch does not create, inject, or load a functional signer.

## Ownership map

- `openpilot/selfdrive/car/signer_start.py`: single receive-only capture and topology report foundation.
- `openpilot/selfdrive/car/signer_setup.py`: three-stage state machine, parked/engagement gate, topology consensus, state differential, final local profile.
- `openpilot/selfdrive/ui/signer_setup_launcher.py`: button-facing state/action API and process launch.
- `openpilot/selfdrive/ui/signer_setup_overlay.py`: parked-only onroad prompt banner.
- Developer layouts: button/confirmation integration for standard and mici UI.
- `SIGNER_TEST.md`: user workflow and precise completion boundary.

## Safety invariants to preserve

1. No CAN transmission or ECU diagnostic/write operation in the setup or Start modules.
2. Never capture while observed speed exceeds 0.3 m/s or openpilot is enabled. When CP is `MOCK`, observed speed cannot prove the car is stationary, so physical parking remains an operator precondition.
3. Operator labels NRTD/READY; generic traffic is evidence, not independent proof of vehicle mode.
4. Reversed topology may be saved for analysis but never selects a driving safety policy or control route automatically; the fixed discovery-only noOutput/relay sequence is the sole exception.
5. `functional_signer_ready` remains false until a separately reviewed vehicle-specific implementation exists.
6. Active dumper instructions are a handoff reference, not code executed by this branch.
7. Never advance a stage after a zero-frame, interrupted, or shorter-than-90%-duration capture.
8. Completion requires repeated-NRTD Jaccard stability of at least 0.8 and at least five READY-only/rate evidence frames.
9. Only bus-role pairs `(chassis=0, camera=2)` and `(chassis=2, camera=0)` may pass the topology gate.
10. The parked setup banner must not cover a selfdrive alert and remains hidden until standstill is positively observed.
11. `SignerSetupRelayOpen` is only a parked discovery mechanism: `pandad` must set and verify Panda `noOutput` before relay separation, reject engagement/faults, enforce its 75-second timeout, release the forced separation on every exit, and rerun normal safety selection afterward.
12. An operator-selected `toyota_tss3` topology profile may classify physical sides while identity remains `MOCK`; it must never be presented as a fingerprint or permission to control the car.

## 2026-11-28 audit corrections

- Added a capture guard callback in `signer_start.collect_live`; setup uses it to enforce speed/engagement throughout the wait and timed capture.
- Added strict report validation before state advancement, plus a 4 GiB setup preflight.
- A rejected/interrupted stage returns to that stage's waiting state so earlier valid captures are retained for retry.
- Normalized message-rate comparisons by actual capture duration and separated all READY-only observations from substantive evidence.
- Made repeated-NRTD stability, per-observation topology confidence, supported bus pairs, and cross-stage identity agreement completion gates.
- Select the best exact identity across all stages and merge firmware observations instead of trusting the READY cache alone.
- Removed redundant per-stage ZIPs after validation and made final profile report paths portable.
- Added stale no-PID launcher recovery and suppressed the onroad banner when car state/standstill is unknown or any selfdrive alert is active.
- Starting a second session cannot silently orphan an in-progress one; only the launcher's explicit stale-session recovery may replace it.
- Regression coverage now includes transient READY frames, unstable NRTD repeats, unsupported/weak topology, late/conflicting identity, invalid captures, unsafe snapshots, and stale launcher state.

## 2026-11-29 mirrored-capture correction

The first unmodified 2023 Corolla package produced three valid 60-second captures but remained `MOCK/noOutput`. Panda therefore kept its relay bridged: CAN0 and CAN2 had 100% ID overlap and frame-count similarity, including identical `0x08A`, `0x081`, and `0x00F` counts. This could not resolve physical sides.

The correction uses Panda's existing relay-drive control through `pandad`; it does not modify Panda firmware or use `allOutput`. `pandad` forces and verifies `noOutput`, temporarily separates the buses, releases that override automatically, and reruns normal safety selection. The setup capture supplies an explicit `toyota_tss3` marker-profile hint so topology can be analyzed before exact fingerprinting. Identity, firmware, EPS evidence, repeated-NRTD, and READY-contrast gates remain unchanged.

## Review/test focus

- Interrupted/restarted stage recovery and double-tap launch races.
- UI readability on comma 4/mici and standard tici; banner must remain hidden while moving or engaged.
- Large capture storage and final ZIP duplication/retention.
- Real-car proof that all three captures stay alive through ignition/mode transitions.
- Compare the locally saved bus-role consensus against physical harness continuity before any future routing work.

## Clean parallel-work boundary

Another agent may review or refine only the UI copy/layout in:

- `openpilot/selfdrive/ui/signer_setup_overlay.py`
- the first-time setup sections of both Developer layouts

Do not change the state names, launcher API, capture engine, topology thresholds, or safety invariants without coordinating with the enrollment-engine owner.
