# StarPilot + Toyota TSS3 Corolla (`star`)

A StarPilot (stable) build with the Toyota TSS3 Corolla oracle/signer support
added.

Based on StarPilot 7.1 stable through `3a144892408f48222ade82d74c083ebe53137439`
(StarPilotHQ/StarPilot `stable`, 2026-12-12; "Release StarPilot 7.1.0" is
`b9822a2fc`). Moved from the earlier `5ae118400` base on 2026-12-14. This
build uses StarPilot's AGNOS 20.8.3 pin. The outage fallback announced by
StarPilot is `install.firestar.link` for stable.

## What this branch adds (over StarPilot)

- Toyota TSS3 Corolla signer support carried onto the StarPilot stable base,
  with the signer fixes shared by the other TSS3 branches (150 ms response
  timeout, 200 ms disengaged probes plus an immediate probe on RES/SET,
  retention of a signer proven healthy by signed traffic, the EPS
  lease-handoff guard, and "Signer Unavailable" split into an entry block
  plus a `signerLost` takeover alert).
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
