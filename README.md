# `op` — Toyota TSS3 Corolla signer integration on openpilot

The Toyota TSS3 Corolla oracle/signer integration on stock commaai/openpilot.
`op-dev` is the same work on a comma development build.

Based on commaai/openpilot 1.0 (`5df3948e31`, December 15, 2026), with opendbc at the
1.0 pin (`66b40028`) plus the TSS3 work.

## What this branch adds

- Full Corolla TSS3 signer integration — the Corolla signer kit, the signed
  CONTROL_REQUEST on bus 2, and the pandad TSS3 handoff.
- `diagnostics`: persistent archive and LAN viewer.
- Manual TSS3 signer on the main Settings page (comma 4 tile, top of Device on comma 3X).
- [Jetlink](https://github.com/zoompilot/jetlink) (v0.9.0): run the large driving model on a
  Jetson, Linux PC, Mac or phone on the comma's USB-C port, wired per jetlink's porting guide
  for stock openpilot. Off by default; if the link drops while engaged the small model
  drives on ("Big Model Lost").
- Settings > Models: the Jetlink setting (Off / USB / iOS), its status, and a Big Model
  picker over jetlink's model index. The small model on the comma stays comma's own.

## Safety

Experimental TSS3 signing/actuation research. Validate on the car before use.

## Related

`op-dev` is the same work on a comma development build of openpilot; `zoom`
carries it on the zoompilot (sunnypilot) base; `frog` / `iq` / `sun` are other
fork ports.
