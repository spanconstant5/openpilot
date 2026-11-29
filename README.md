# ZoomPilot `sun` — sunnypilot + Toyota TSS3 Corolla

A port of the Toyota TSS3 Corolla oracle/signer work onto the sunnypilot fork.

Based on sunnypilot (a fork of commaai/openpilot).

## What this branch adds

- Toyota TSS3 Corolla signer support carried onto the sunnypilot base.
- TSS3 bringup surfaced on the Device settings UI.
- Aligned TSS3 steering-angle references; recorded Toyota speed-sign
  observations.
- `diagnostics`: persistent archive and LAN viewer.

## Safety

Experimental research build for TSS3 Corolla work. Not for general use.

## Related

`zoom` is the main Corolla TSS3 integration; the same support is also ported to
`frog` (FrogPilot), `iq` (IQPilot), and `star` (StarPilot).
