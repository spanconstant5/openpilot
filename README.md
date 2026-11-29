# sunnypilot + Toyota TSS3 Corolla (`sun`)

A sunnypilot build with the Toyota TSS3 Corolla oracle/signer support added.

Based on sunnypilot (a fork of commaai/openpilot; also the base that zoompilot,
and therefore `zoom`, is built on).

## What this branch adds (over sunnypilot)

- Toyota TSS3 Corolla signer support carried onto the sunnypilot base.
- TSS3 bringup surfaced on the Device settings UI.
- Aligned TSS3 steering-angle references; recorded Toyota speed-sign
  observations.
- `diagnostics`: persistent archive and LAN viewer.

## Safety

Experimental research build for TSS3 Corolla work. Not for general use.

## Related

The same Toyota TSS3 Corolla signer work also lives on `op-dev` (stock
openpilot), `zoom` (zoompilot), and the `frog` / `iq` / `star` forks.
