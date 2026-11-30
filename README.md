# StarPilot + Toyota TSS3 Corolla (`star`)

A StarPilot (stable) build with the Toyota TSS3 Corolla oracle/signer support
added.

Based on StarPilot stable through `5ae118400dc20c19eed04bc151069d7c37398967`
(the newest stable upstream revision available from a public mirror on
November 30, 2026).

## What this branch adds (over StarPilot)

- Toyota TSS3 Corolla signer support carried onto the StarPilot stable base.
- `diagnostics`: persistent archive and LAN viewer.

This branch intentionally has no upstream `prebuilt` marker. Its Toyota Panda
safety changes must be compiled from this source during installation; reusing
StarPilot's upstream native artifacts would leave the TSS3 safety mode out and
produce a `Check harness` failure.

## Safety

Experimental research build for TSS3 Corolla work. Not for general use.

## Related

The same Toyota TSS3 Corolla signer work also lives on `op-dev` (stock
openpilot), `zoom` (zoompilot), and the `frog` / `iq` / `sun` forks.
