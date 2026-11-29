# `test-ui-review` — enrollment engine + mici confirm-flow fix

The `test` first-time signer enrollment engine with one reviewed UI change: the
comma 4/mici first-time-setup confirmation now surfaces the full prompt
(parked-only, "contains private vehicle identifiers and raw CAN data") on a
scroll-to-confirm page instead of a bare title slider, matching standard tici.

UI copy/layout only — no capture engine, launcher API, topology threshold, or
parked/disengaged safety-gate changes.

Based on `test` (and therefore on commaai/openpilot, not the `zoom` branch).

## What differs from `test`

- `selfdrive/ui/mici/layouts/settings/developer.py` — adds
  `SignerSetupConfirmPage` (modeled on `AlphaLongConfirmPage`) so the mici
  confirmation shows the launcher prompt line by line before launching.

## Docs

- `SIGNER_TEST.md`, `AGENT_HANDOFF_TEST.md`. See `test` for the engine itself;
  this branch is a UI review split intended for cherry-pick.
