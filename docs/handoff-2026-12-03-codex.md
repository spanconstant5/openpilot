# Handoff — 2026-12-03 for Codex (end of day)

Fourth supplement after:
- `handoff-2026-12-03.md` (morning — EPS lease-handoff race fix + SIGNER_TIMEOUT_NS 90→150ms bump)
- `handoff-2026-12-03-evening.md` (Codex's afternoon work + my notes on it)
- `handoff-2026-12-03-night.md` (the sun install-error cascade + pandad fixes + WSL CI)

This one captures what landed after Night: model bump to v27 on sun and the
three-branch jetlink port (sun, op, op-dev). Everything from the earlier
handoffs still applies unchanged.

## Current tips (end of day)

- `sun` → **`d304d392f25f`** — "jetlink: port to sun (adapter + submodule + modeld hooks)"
- `op` → **`afe9f5aabfdb`** — "modeld,jetlink_adapter: port jetlink to op (stock-adapter path)"
- `op-dev` → **`aa5e804403b8`** — "modeld,jetlink_adapter: port jetlink to op-dev (vendored, adapter-only)"
- `star` → `384049658` — unchanged from Codex evening
- `zoom` → `ebd5d930b` — unchanged, shelved
- `frog` → `e1718b50a` — unchanged

Submodule pins on sun unchanged from night handoff:
- `panda` → `d38893e15854066934dc6232dab3bc7e079e059b` on `spanconstant5/panda:sun-premigration`
- `opendbc_repo` → `53570a151` on `spanconstant5/opendbc.git:sun`
- `jetlink_repo` → `9cfde98eec1d7cc714d800504944cf1a3944513d` on `zoompilot/jetlink.git` **(new, same SHA on op and sun)**

## Post-Night work on sun

### Model bump v25 → v27 (cherry-picked from sunnypilot)

Nayan landed `37502d4a3` on sunnypilot master — fetcher URLs moved to the v27
bundle and the CI workflow renamed from "Custom sunnypilot Models" to
"sunnypilot Models". Cherry-picked verbatim onto sun as `074c1e28c` with
Nayan preserved as author (no spanconstant5 authorship rewrite).

Files touched:
- `openpilot/sunnypilot/models/fetcher.py`
- `.github/workflows/build-single-tinygrad-model.yaml`

No functional risk. Current big-model slot (ModelManager_ActiveBundleChestnut)
will download v27 bundle next provisioning.

### jetlink port (d304d392f25f)

Adapter at `openpilot/sunnypilot/jetlink_adapter/__init__.py` + 5 verbatim
test files from zoom. The adapter uses the sun branch's full feature set —
`modeld_v2` constants, Blendful `action_function`, MADS `engaged()` check,
sunnypilot `DEFAULT_BIG_MODEL`.

Submodule `jetlink_repo` → `9cfde98eec1d7cc714d800504944cf1a3944513d`
(zoompilot/jetlink v0.9.0 "release: v0.9.0, jetlink keeps its own model
index"). Added to `.gitmodules` at root.

modeld.py gets 4 jetlink hook points (import + CHESTNUT via `chestnut_cable`
+ `prepare(CHESTNUT)` before realtime + `attach()` after model load +
`handed_over()` counter reset in run loop).

Deferred for later sessions:
- `jetlinkd` manager process registration
- `modelDataV2SP` cereal nest for `state()` publishing
- UI Jetlink setting panel
- Blendful indicator

The deferred pieces are UI/registration — the plumbing port is complete and
modeld runs exactly as before when `JetlinkLink` is unset (adapter's `_Off`
fallback). No regression.

## jetlink port to op (afe9f5aabfdb)

Stock-comma branch has no `openpilot/sunnypilot/` dir, so the adapter sits at
`openpilot/jetlink_adapter/__init__.py` (one level up, no sunnypilot
namespace). Only `KEYS` overrides `Stock` on this branch — the
sunnypilot-specific overrides (`model_constants`, `action_function`,
`engaged`) that exist on sun's adapter are **not** carried here because stock
openpilot has no MADS and no modeld_v2. The Adapter just inherits those from
Stock.

`default_big_model()` returns `''` on op (no sunnypilot
models.model_name.DEFAULT_BIG_MODEL exists), so an empty big-model slot
without a jetlink default has no model to run — matches stock behavior where
stock only runs the small model if there's no chestnut.

modeld.py patched with the same 4 hook points as sun. jetlink submodule added
to `.gitmodules` at the same SHA as sun.

**No tests ported.** sun's 5 tests all depend on `sunnypilot.modeld_v2.*`
stubs that don't exist on op. Writing op-compatible tests is its own session.

## jetlink port to op-dev (aa5e804403b8)

Same adapter + same modeld.py blob SHA as op (`9eb892241eeb` and
`661c62765cb2`). But op-dev has **no .gitmodules** — it's one of the vendored
branches (panda, opendbc_repo, etc. all live as regular directories in the
tree). So jetlink_repo isn't added as a submodule here.

The adapter's `_Off` fallback handles this cleanly: on op-dev, `import
jetlink` in `_guard()` raises `ModuleNotFoundError(name='jetlink')`, `_guard`
returns `_Off()`, every hook answers as if the link were off. modeld.py runs
exactly as before.

If jetlink is ever wanted on op-dev, vendor `jetlink_repo/` as a regular
directory (not a submodule) — the adapter module is already in place.

## Cross-branch jetlink port summary

| Branch  | Adapter path                                    | Submodule? | KEYS only? | Tests? |
|---------|-------------------------------------------------|------------|------------|--------|
| sun     | openpilot/sunnypilot/jetlink_adapter/           | yes        | no (MADS overrides) | 5 copied verbatim |
| op      | openpilot/jetlink_adapter/                      | yes        | yes        | none |
| op-dev  | openpilot/jetlink_adapter/                      | no (vendored branch) | yes | none |

All three use the same adapter blob SHAs where applicable:
- `661c62765cb208df177e1a38578b206153def887` (op + op-dev `__init__.py`)
- `9eb892241eeb099eef25c11eb8c5ef57546d1754` (op + op-dev modeld.py)

## What this port is NOT

- Not an activation. `JetlinkLink` param is unset by default; `link_on()`
  returns False; hook `_Off` fallback is engaged. modeld, manager,
  selfdrived, UI all behave identically to pre-port.
- Not a safety change. No new processes started, no new cereal fields
  published, no CAN transmit changes.
- Not a signer code change. TSS3 signer/EPS code is untouched by any
  jetlink work today.

## Everything still live from earlier sessions

- Morning: `ensure_eps_application_or_reset()`, `APPLICATION_REAPPEAR_TIMEOUT_SECONDS=6.0`, `SIGNER_TIMEOUT_NS=150_000_000`, `signerd`, `harnessd`
- Afternoon (Codex): cereal ordinal fixes (sun uses 105→?, op uses 107/108), signer loss vs handoff classification, opendbc retention-across-disengaged-misses fix
- Night: pandad.cc post-#39374 fix (`check_connected` dropped, `set_safety_model(NO_OUTPUT)` unconditional on exit), panda pin to pre-migration d38893e15 on `sun-premigration` branch, MADS lateral/long split degraded to single CONTROLS_ALLOWED flag
- Night: `~/openpilot_ci/check_pandad.sh` WSL CI script (verified end-to-end against the `controls_allowed_sp_pkt` error)

## Still open

1. **op-dev boot audit** — Codex planned, still not shipped. Worth it before
   installing op-dev on a 20.7 device (downgrade-attempt risk).
2. **Validate next drive's `signer_trace.jsonl`** against the new signer
   model — `signerUnavailable` edges should appear only during startup or
   active-control timeout, not during ordinary disengagement.
3. **StarPilot source** — star is "latest known" fork code with AGNOS 20.7
   layered on top. Proper rebase needed if StarPilot source becomes
   available.
4. **zoom** — still shelved.
5. **sun opendbc rebase onto post-#2508 safety-struct API** — long-term
   proper fix for MADS lateral/long split. Big session: rebase
   spanconstant5/opendbc:sun base from pre-migration to
   sunnypilot/opendbc:master, re-apply 8 TSS3 signer commits adapted to
   the new `safety.struct` API, then bump panda forward.
6. **jetlink deferred pieces on sun** — `jetlinkd` manager process reg,
   `modelDataV2SP` cereal nest for state(), UI Jetlink panel, Blendful
   indicator. All UI/registration, none load-bearing for driving.
7. **jetlink tests on op/op-dev** — sun's 5 tests all import from
   `sunnypilot.modeld_v2.*`. Need op-compatible test suite if we want
   coverage there.

## Hard constraints (unchanged across all sessions today)

- No payload internals, no RAM addresses, no exploit payload details.
- No automated capture→inject pipeline work.
- Do not shorten `SIGNER_TIMEOUT_NS` below 150 ms without field evidence of
  consistently-fast responses.
- Do not remove the EPS application-return guard without equivalent
  replacement.
- Do not re-collide cereal ordinals; check upstream commaai master before
  publishing a new event.
- Do not carry a 4 KiB MPU region as sunnypilot fork divergence (per
  sunnyhaibin). Upstream via commaai PR #3811 if ever needed.
- Always resolve short→full SHA via `gh api repos/OWNER/REPO/commits/<short>`
  before using in a submodule pin tree entry. A short SHA is enough to read
  but not to pin — GitHub's git-data API does not validate SHA existence on
  the target repo.
- User email `spanconstant5@gmail.com` is private; never share in external
  requests.

## Attribution

Work pushed under `spanconstant5` with co-author
`Claude Opus 4.7 <noreply@anthropic.com>`. The 37502d4a3 cherry-pick retains
Nayan as commit author.

## For Codex to pick up

If you (Codex) are continuing this thread, these are the natural next moves:

1. **op-dev boot audit** — you planned it yesterday evening and it still
   hasn't shipped. The downgrade-attempt risk on a 20.7 device is real.
2. **Verify the jetlink port on op** by adding op-compatible tests. sun's
   test_adapter.py is the best template; it just needs
   `sunnypilot.modeld_v2.*` stubs replaced with their stock-openpilot
   equivalents or removed.
3. **If sunnyhaibin's PR #3811** lands upstream on commaai/panda, that's the
   long-term path for a bigger safety region — and it'd unblock bumping the
   sun opendbc rebase forward. Watch for it.
