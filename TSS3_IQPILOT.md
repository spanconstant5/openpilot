# IQPilot Toyota TSS3 test branch

This branch carries the Toyota TSS3 Corolla port and its RAM-resident SecOC
signer bring-up support on IQPilot. It is based on IQPilot beta `a3dc594`
(IQ.Pilot Release Commit @ `b9a8fd9`, 2026-12-13, version string 1.0c). The
port was first made on beta `df99af2` (@ `d140fbd`) and moved forward on
2026-12-14.

The public `iq` branch is published as a source snapshot because the upstream
history references two private Git LFS IQVD model objects that cannot be copied
to the public fork. Those two model files are omitted from the snapshot;
IQPilot 1.0c already keeps the IQVD process disabled, so this does not remove an
active driving or UI feature from this release.

## Layout

- Vehicle definitions, DBCs, controller/state integration, and Panda safety
  live under `artifacts/package_sources/iqdbc/iqdbc`, as requested by the
  IQPilot developers.
- The signer lifecycle, bundled signer kit, alerts, and Developer UI live in
  `iqpilot`.
- The Developer-page bring-up control remains visible on release builds. The
  bundled kit means no separate Cyberduck/SSH installation is required.

## Installation

Once the branch has been pushed, install from:

`installer.comma.ai/spanconstant5/iq`

Use this only as a later test build. The IQPilot integration has static and unit
test coverage, but it has not yet been validated in the vehicle. Keep the
known-working stable build available for rollback and perform the first test
stationary.

## Validation recorded for this port

Recorded 2026-12-14 on base `a3dc594`, x86 WSL, Python 3.12:

- IQDBC: DBC generation and the safety library build.
- IQDBC full suite (car + safety, MISRA excluded): 8672 passed, 37702
  subtests passed. The unmodified upstream beta passes the same suite
  (8637 passed), so there are no regressions.
- IQDBC Toyota car tests: 31 passed (includes 17 TSS3 signer-transport
  tests). Toyota safety tests: 833 passed.
- IQPilot: signer-kit, direct-Panda lease, diagnostics, signer event, and
  car-specific event tests: 37 passed. `test_toyota_tss3_oracle_reporting`
  imports the UI and needs IQ.Pilot's private raylib binding, so it was not
  run.
- Python sources compile; Cap'n Proto schemas load (`signerLost` @106,
  `CarState.signerControlActive` @97).
- Native: pandad sources (`pandad.cc`, `panda.cc`, `panda_safety.cc`,
  `main.cc`, `spi.cc`) pass a C++17 syntax check against freshly generated
  cereal headers, and the H7 panda firmware (main and body) links with the
  ported safety. A full on-device SCons build was not run.

Not validated in the vehicle on this base yet.

## Historical milestone

openpilot first became operational on this car at approximately 3,400 miles on
the comma device and 21,100 miles on the vehicle. This note is historical and
does not imply that this IQPilot branch has been road-tested.
