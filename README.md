# ZoomPilot `frog` — FrogPilot + Toyota TSS3 Corolla

A port of the Toyota TSS3 Corolla oracle/signer support onto the FrogPilot
openpilot fork.

Based on FrogPilot (itself a fork of commaai/openpilot).

## What this branch adds

- Toyota TSS3 Corolla signer support carried onto the FrogPilot base.
- Keeps the FrogPilot developer panel reachable and the TSS3 recovery path
  always reachable.
- Recovers TSS3 target evidence from cached params on fingerprint loss.
- `diagnostics`: persistent archive and LAN viewer.

## Safety

Experimental research build for TSS3 Corolla work. Not for general use.

## Related

`zoom` is the main Corolla TSS3 integration; `op-dev` tracks the openpilot-dev
port of the same work.
