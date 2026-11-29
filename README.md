# ZoomPilot `op-dev` — openpilot-dev Corolla TSS3 integration

The Toyota TSS3 Corolla oracle/signer integration tracked against current
(development) openpilot and the packaged opendbc source.

Based on commaai/openpilot (development).

## What this branch adds

- Full Corolla TSS3 signer integration — publishes the signed CONTROL_REQUEST on
  bus 2, bundles the Corolla signer kit, and adapts the pandad TSS3 handoff to
  the current transport.
- Corolla TSS3 support ported to the packaged opendbc source.
- Safety — TSS3 safety cases adapted to the current packer / clamp helpers, and
  pandad restores safety after a failed TSS3 catch.
- `diagnostics`: persistent archive and LAN viewer.

## Safety

Experimental. TSS3 signing/actuation research — validate on the car before
relying on it.

## Related

`zoom` is the main Corolla TSS3 integration branch; `op` is the openpilot-tracking
sibling.
