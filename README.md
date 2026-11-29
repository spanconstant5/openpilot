# FrogPilot + Toyota TSS3 Corolla (`frog`)

A FrogPilot build with the Toyota TSS3 Corolla oracle/signer support added.

Based on FrogPilot (a fork of commaai/openpilot).

## What this branch adds (over FrogPilot)

- Toyota TSS3 Corolla signer support carried onto the FrogPilot base.
- Keeps the FrogPilot developer panel reachable and the TSS3 recovery path
  always reachable.
- Recovers TSS3 target evidence from cached params on fingerprint loss.
- `diagnostics`: persistent archive and LAN viewer.

## Safety

Experimental research build for TSS3 Corolla work. Not for general use.

## Related

The same Toyota TSS3 Corolla signer work also lives on `op-dev` (stock
openpilot), `zoom` (zoompilot), and the `iq` / `star` / `sun` forks.
