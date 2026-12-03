# Handoff — 2026-12-03 night

Third supplement after `handoff-2026-12-03.md` (morning) and
`handoff-2026-12-03-evening.md`. Covers the cascade of sun install errors
after Codex's evening work and how they resolved. Everything from the morning
and evening handoffs still applies unchanged.

## Current tips (end of night session)

- `sun` → **`b3d44c847`** — "pandad: fall back to single CONTROLS_ALLOWED when sp_pkt absent"
- `op` → `acbc241be` — unchanged from evening
- `op-dev` → `0c750837d` — unchanged, audit still pending
- `star` → `384049658` — unchanged
- `zoom` → `ebd5d930b` — unchanged, shelved
- `frog` → `e1718b50a` — unchanged

Submodule pins on `sun`:
- `panda` → `d38893e15854066934dc6232dab3bc7e079e059b` on
  `spanconstant5/panda:sun-premigration` (new branch, points at sunnypilot/panda
  commit d38893e15 "siren only while engaged (#2503)", parent of the
  safety-struct migration #2508 `9fc107ced`).
- `opendbc_repo` → `53570a151` on `spanconstant5/opendbc.git:sun` (unchanged).

## What happened

Codex's evening fixes got `sun` past the boot logo. On-device scons then hit
four sequential errors, revealing that `openpilot:sun`'s pandad.cc had been
written against a specific vintage of sunnypilot/panda that the openpilot:sun
submodule pin was not coherent with. Each error was a different API/pin
coherence problem, none caused by anyone's today-session work.

### Error 1 — `safety state doesn't fit its MPU region` (board/stm32h7/flash.ld)

Panda pin at the time: sunnypilot/panda `bb6cef0d6` (current sunny master).
TSS3 signer additions (approved[8] + ts[8] + valid[8] + ~11 bools) plus
sunnypilot MADS state exceed the 2 KiB MPU region holding safety_a + safety_b
+ current_copy + safety_redundancy_fault.

### Error 2 — `no member named 'connected' in 'Panda'` (pandad.cc:356, :767)

commaai PR #39374 (`ff5a4e567` "pandad: remove comms_healthy") removed
`Panda::connected()` and `Panda::comms_healthy()` from the C++ Panda class
upstream. Codex's AGNOS 20.7 merge pulled it in, but my TSS3 integration
commit (`d68de7571`) still called `panda->connected()` at three sites.

Pre-existing incompatibility, unrelated to the MPU bump. Fixed in commit
`d2ba370ae` by matching upstream's post-#39374 shape: dropped the
`check_connected()` helper, main loop becomes `while (!do_exit)`, exit relay
close calls `set_safety_model(NO_OUTPUT)` unconditionally. The outer
`!oracle_handoff && is_onroad && !engaged` guard is preserved so active TSS3
leases still don't get the relay yanked.

### Error 3 — `'safety' undeclared` at panda/board/stm32h7/llmpu.h:49:35

The real root cause. `sunnypilot/panda` PR #2508 (`9fc107ced`, 2026-11-07)
migrated to `safety.controls_allowed` (struct-based), but
`spanconstant5/opendbc:sun` still declares the pre-migration loose globals
(`extern bool controls_allowed`) because its 8 TSS3 signer commits were
written against that older API. The pinned panda and the pinned opendbc were
API-incompatible.

sunnyhaibin's Discord guidance (2026-12-03):

> we use whatever comma has in their safety code. if you need to bump it's
> prob best done upstream with #3811 so we don't carry it as a fork divergence
> in sunnypilot

Resolution: pin panda to `d38893e15` (parent of #2508). At that revision the
safety region is 64 B holding only mode/param/config, so the MPU overflow from
Error 1 does not exist either, and `controls_allowed` is the loose extern
global that opendbc:sun expects. Pure sunnypilot upstream, no
spanconstant5/panda fork divergence.

### Error 3b — install hung at 100%, "back to start screen as if nothing happened"

The first attempt at Error 3's fix (commit `633990b90`) pinned at
`d38893e155c6eb1d0ac98aa3e4aa4a2cd3b55dec` — a **nonexistent SHA**. The
real full SHA for `d38893e15` is `d38893e15854066934dc6232dab3bc7e079e059b`.

GitHub's submodule-pin REST API does not validate that the SHA exists in the
target repo, so the garbage pin was accepted. On device, download hit 100%,
then `git submodule update` silently failed to resolve the nonexistent commit
and the installer bailed. No red reboot screen because scons never ran.

Fixed in `35a364c39` with the real SHA. Also created a new branch
`spanconstant5/panda:sun-premigration` at that SHA so a shallow installer
clone would always find it as a ref tip.

**Rule for future handoff recipients:** always resolve short→full SHA with
`gh api repos/OWNER/REPO/commits/SHORT_SHA --jq .sha` before using it in a
submodule-pin tree entry. A short SHA is enough to read but not to pin.

### Error 4 — `no member named 'controls_allowed_sp_pkt' in 'health_t'` (pandad.cc:466, :467)

With d38893e15 compiling cleanly, the next error surfaced. sunnypilot added
`controls_allowed_sp_pkt` to `health_t` to split MADS into separate lateral +
longitudinal controls_allowed bits. The field oscillates in sunnypilot/panda
history: sunnypilot's merge commits add it; commaai syncs reset it; until the
next merge resolves it back in. d38893e15 happens to fall on a commaai-sync
side without it.

No single sunnypilot/panda commit satisfies BOTH:
- has `controls_allowed_sp_pkt` (so pandad.cc compiles)
- pre-dates #2508 (so opendbc:sun's loose globals match)

The best candidate that might (`67788c3db`, 2026-10-17) is a 50-commit
regression with unknown build-system scope. Not worth it.

Resolution: patch pandad.cc to fall back to the single
`HEALTH_FLAG_CONTROLS_ALLOWED` bit when the field isn't exposed. Both lateral
and long bits mirror the global flag. MADS still works at the base level; the
per-axis split degrades to "both follow the global flag" until opendbc:sun is
rebased onto the post-#2508 struct API.

Fixed in `b3d44c847`. No fork divergence on the panda side — the fallback
lives entirely in pandad.cc.

## Cascade summary (sun commit chain, in order)

1. `d2ba370ae` — pandad.cc drop `Panda::connected()` calls (fixes Error 2).
2. `a40204952` — diagnostic revert, superseded.
3. `35a364c39` — pin to real d38893e15 SHA on spanconstant5/panda:sun-premigration (fixes Errors 1 + 3 + 3b).
4. `b3d44c847` — pandad.cc single-CONTROLS_ALLOWED fallback (fixes Error 4).

Degradations accepted:
- MADS lateral/longitudinal split is OFF. Both bits mirror the single
  CONTROLS_ALLOWED flag. Base MADS works. Restore after opendbc:sun is
  rebased onto the post-#2508 safety-struct API.
- Lose sunnypilot/panda's post-Nov-7 cleanups incl. PR #2510 dual-computation
  hardening, PR #2524 reserved identifiers, misc MISRA, comma master syncs.

## WSL pre-push CI check

New reusable tool at `~/openpilot_ci/check_pandad.sh` in user's WSL Ubuntu.
~5 sec cold, <1 sec warm. Compiles pandad.cc + panda.cc + panda_safety.cc +
main.cc + spi.cc with g++ -fsyntax-only against the pinned panda headers.

Verified end-to-end: catches the exact `controls_allowed_sp_pkt` error the
device red-screened with. Sanity test confirms.

Dependencies (installed by user tonight):
- `build-essential capnproto libcapnp-dev scons python3`

**Usage from any session:**
```bash
wsl ~/openpilot_ci/check_pandad.sh sun     # fetch latest tip and check
wsl ~/openpilot_ci/check_pandad.sh         # whatever's currently checked out
```

**Use it before every panda-side push to openpilot:sun** (or any branch where
pandad.cc↔panda.h API coherence matters). Each failed device install burns
20-30 min; this script catches the same class of errors in seconds.

**What it does NOT cover:**
- Python errors.
- scons build failures.
- ARM-firmware (panda MCU, cross-compile) errors.
- Linker errors (uses `-fsyntax-only`).

## Submodule pin audit — all branches clean

Full audit on all 10 openpilot branches (sun, op, op-dev, star, zoom, frog,
test, start, top, iq). Every pin on every .gitmodules-carrying branch
resolves on its target repo. The 4 vendored-submodule branches (op-dev, star,
frog, iq) have no pins — safe by construction. No other "fabricated SHA" bugs
like the one that caused Error 3b.

## Still open (unchanged from evening handoff)

1. **op-dev boot audit** — Codex planned, not shipped.
2. **Validate next drive's signer_trace.jsonl** against the new model.
3. **StarPilot source** — star is on "latest known" fork code with upstream
   AGNOS 20.7 layered on top. Needs proper rebase if StarPilot source becomes
   available.
4. **zoom** — shelved. Would need Codex's schema ordinal fixes and signer
   health work before boot-worthy on 20.7.
5. **sun opendbc rebase onto post-#2508 struct API** — long-term proper fix
   for MADS lateral/long split. Big session: rebase spanconstant5/opendbc:sun
   base from pre-migration to sunnypilot/opendbc:master (5c82036a8), then
   re-apply the 8 TSS3 signer commits adapted to the new safety.struct API.

## Hard constraints (unchanged, all three sessions)

- No payload internals, no RAM addresses, no exploit payload details.
- No automated capture→inject pipeline work.
- Do not shorten `SIGNER_TIMEOUT_NS` below 150 ms without field evidence of
  consistently-fast responses.
- Do not remove the EPS application-return guard without equivalent
  replacement.
- Do not re-collide cereal ordinals; check upstream commaai master before
  publishing a new event.
- Do not carry the 4 KiB MPU region as a sunnypilot fork divergence. Upstream
  via commaai PR #3811 if ever needed.
- Always resolve short→full SHA via `gh api .../commits/<short>` before using
  it in a submodule pin tree entry.

## Attribution

Work pushed under `spanconstant5` with co-author
`Claude Opus 4.7 <noreply@anthropic.com>`.
