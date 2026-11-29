# `op-dev` — Toyota TSS3 Corolla signer integration on openpilot (comma dev build)

The Toyota TSS3 Corolla oracle/signer integration on a comma development build
of openpilot — the same work as `op`, but tracking comma's development line
(ahead of the release that `op` sits on) and the packaged opendbc source.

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

`op` is the same work on stock release openpilot; `zoom` carries it on the
zoompilot (sunnypilot) base; `frog` / `iq` / `star` / `sun` are other fork ports.
