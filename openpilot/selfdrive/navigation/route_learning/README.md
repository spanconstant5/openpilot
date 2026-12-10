# route_learning

Two-layer AV-route learning for openpilot.  Layer 1 is OSM-only and runs
on a developer PC; Layer 2 is driven observations from the car.  A merge
pass blends them per segment per factor with evidence-weighted decay.

## Files

```
schema.py           shared bundle format (allowlist-enforced, JSON Lines)
queue.py            on-car atomic staging/ready/done queue with quota
aggregator.py       Layer 2 segment-visit observer (no cereal wiring yet)
osm_seed.py         Layer 1 CLI: Overpass → prior scores, middle-out chunks
osm_seed_gui.py     Layer 1 GUI (tkinter) — target for the .exe
merge.py            evidence-weighted blend + per-count decay
tests/              37 stdlib-unittest tests
build_exe.ps1       Windows one-shot PyInstaller build
```

## Running the seeder from source

```powershell
python openpilot\selfdrive\navigation\route_learning\osm_seed.py `
    --center -87.6500,41.8800 --radius-km 15 `
    --out $HOME\chicago-seed.jsonl.zst
```

GUI:

```powershell
python openpilot\selfdrive\navigation\route_learning\osm_seed_gui.py
```

## Building the Windows .exe

```powershell
cd openpilot\selfdrive\navigation\route_learning
.\build_exe.ps1
```

Produces `dist\osm_seed.exe` (one file, ~20 MiB with tkinter + zstandard
bundled).  Double-click opens the GUI; `osm_seed.exe --headless --center
… --radius-km … --out …` runs the CLI.

## Running the tests

```powershell
python -m unittest discover -s openpilot\selfdrive\navigation\route_learning\tests -t .
```

37 tests, stdlib-only.  No pytest, no openpilot build required.

## On-car performance notes

Today the files are dormant library code — nothing is wired to a cereal
`SubMaster`, nothing is registered in `system/manager/process_config.py`,
nothing is started at boot.  Dropping these files into any branch has
**zero** runtime impact.

When the `route_learningd` service is wired in a later commit it must:

* **1 Hz** subscribe rate (vs. controlsd's 100 Hz).  Segment visits are
  slow events; sub-Hz sampling is plenty.
* **Pinned to a low-priority core** (core 4 or 5 on the comma 4).  Never
  share a core with controlsd or longcontrol.
* **Fail-closed in isolation** — any exception in the aggregator must not
  touch navd or controlsd.  Wrap `update()` in a top-level `try/except`
  that logs and returns.
* **Default off** behind a Params toggle `RouteLearningEnabled`.  The
  service only runs when the toggle is on; the process can be left in
  `process_config.py` either way.
* **Memory cap** — the in-RAM visit-state is one `_VisitState` dataclass
  (~a few hundred bytes).  The queue uses `os.replace` for atomicity and
  evicts oldest `done/` files first when the 250 MiB quota is hit.

## Why two layers

Running the model on every segment in the US would burn a lot of AI
budget for low information gain — most road geometry is already labelled
in OSM.  Layer 1 is a cheap offline pass that turns `highway=*` tags
into prior factor scores, generated once per month per region by running
the seeder locally.  Layer 2 is where real driving data actually
contributes signal that OSM can't give us (historical interventions,
alert frequency, lane-model confidence).  The merge decays each piece of
evidence on a time constant that grows with the amount of evidence
behind it — so a well-attested segment resists forgetting longer than a
singleton visit, and a stale segment smoothly hands back to the prior.
