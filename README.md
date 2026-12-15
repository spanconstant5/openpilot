# `op-dev` — Toyota TSS3 Corolla signer integration on openpilot (comma dev build)

The Toyota TSS3 Corolla oracle/signer integration on a comma development build
of openpilot — the same work as `op`, but tracking comma's development line
and the packaged (vendored) opendbc source.

Based on comma's openpilot 1.0 development build (`nightly-dev` of master `64dce15d25`,
December 15, 2026, plus the 1.0 version bump).

**Note:** this is a comma prebuilt build (it has a `prebuilt` marker), so the device runs
the bundled binaries and does not recompile. The TSS3 changes to `pandad` and the panda
safety code are in the source here but are not active on a device; use `op` for driving.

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
zoompilot (sunnypilot) base; `frog` / `iq` / `sun` are other fork ports.
