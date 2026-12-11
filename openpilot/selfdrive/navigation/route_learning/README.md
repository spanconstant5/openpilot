# route_learning

Two-layer AV-route learning for openpilot.  Layer 1 is OSM-only and runs
on a developer PC; Layer 2 is driven observations from the car.  A merge
pass blends them per segment per factor with evidence-weighted decay.

## Files

```
schema.py           shared bundle format (allowlist-enforced, JSON Lines)
bundle_queue.py     on-car atomic staging/ready/done queue with quota
aggregator.py       Layer 2 segment-visit observer (no cereal wiring yet)
osm_seed.py         Layer 1 CLI + shared tag scoring; Overpass source
osm_extract.py      Layer 1 default source: Geofabrik extract, parsed locally
osm_factors.py      per-road traffic control, curves and lane complexity (needs numpy)
osm_seed_gui.py     Layer 1 GUI (tkinter) — target for the .exe
counties.py         county boundaries (OSM admin_level=6) + point-in-county grid
map_data.py         .map.json sidecars (geometry + scores), edits, bundle regeneration
map_server.py       local map-editor server (127.0.0.1, per-session token)
map_viewer.html     map editor page (Leaflet): legend, colour by score, edit roads
merge.py            evidence-weighted blend + per-count decay
seed_evidence.py    on-car: matches a candidate route to seeded roads for av_route
tests/              108 stdlib-unittest tests (8 need pyosmium; skipped without)
build_exe.ps1       Windows one-shot PyInstaller build
```

## Layer-1 data sources

**Geofabrik extract (default, `--source extract`).**  Picks the smallest
regional `.osm.pbf` covering the circle from Geofabrik's index (grouping
extracts such as `us-midwest` are skipped) and **streams** it: a
downloader thread appends to `%LOCALAPPDATA%\osm_seed\extracts\<id>.osm.pbf.part`
while the parser follows it blob by blob, never reading past the flushed
byte count, so parsing finishes moments after the last byte arrives.
With several regions the network keeps downloading the next one while
the current one is parsed.  Dropped connections are retried in-run with
HTTP Range; a cancelled run resumes the download next time; complete
extracts are reused for 7 days.  libosmium gets whatever has arrived
(batches share one node-location index, so geometry resolves exactly as
in a single pass).  The bar is `elapsed / (elapsed + ETA)`, where ETA is
the measured bottleneck (download or parse), so it moves linearly in
wall-clock time.  PBFs store all nodes before any ways, so roads start
appearing once the stream reaches the way section (~70 % of the file).
Needs `pip install osmium`.  Chicago at 15 km → `us/illinois` (~370 MB).

**Road filter (both sources).**  The 14 drivable `highway=*` classes,
minus `service=parking_aisle|driveway|drive-through` (alleys and untyped
service roads are kept) — those three were most of a metro seed's
service ways and are never part of a route.

**Overpass (`--source overpass`).**  The original live-API path, chunked
200 sq km at a time with a resume sidecar.  The public endpoint allows
~2 concurrent queries per IP and is often overloaded — small areas only.

## What the seeder scores

Five of av_route's seven factors can be read from OSM; the seeder writes
all five for every road (score 0–100 and confidence 0–100).  The other
two need driving: `historical_reliability` (Layer 2 visits) and
`dynamic_conditions` (a live feed) — nothing in OSM stands in for them.

| factor (av_route weight) | from OSM | confidence |
|---|---|---|
| road_layout (0.22) | road class; unpaved capped at 15 | 95 |
| lane_markings (0.20) | class, `lane_markings`, `lanes`, surface | 60 tagged / lower untagged |
| traffic_control (0.15) | 100 − cost per km of signals 3, signalled crossings 2, stops 8, all-way stops 12, yields 7, unsignalled crossings 5, rail crossings 12, mini-roundabouts 10, uncontrolled junctions 3 | 80 none / 70 controls / 55 junctions only |
| maneuver_simplicity (0.12) | tightest curve (15 m chords) vs design speed: peak lateral accel ≤1.0 m/s² → 100, 3.0 → 20, 4.0 → 0; corners (<25 m radius or >6 m/s² at speed) → 40; roundabouts 30 | 80 advisory / 70 posted / 55 default speed, +10 straight |
| lane_change_simplicity (0.10) | 95 − extra lanes, turn-lane splits, lane drops, ramps (−25 motorway/trunk, −10 other); roundabouts 40 | 70 `lanes` tagged / 45 not, +10 `turn:lanes` |

Design speed is `maxspeed:advisory` > `maxspeed` > US class default.
Junctions are nodes shared by three or more road ends (a road continuing
through a node is not a junction; ramps meeting motorways are not cross
traffic).  A stop or yield sign on a junction node is charged only to
the lower-class road — the main road doesn't stop.  Controls on a road's
end node count half, since the neighbouring road shares them.  The raw
counts are kept per road (`attrs` in the sidecar) and shown in the
editor's "Evidence from OSM" panel.

## Output: one bundle per county

`--out` without a `.jsonl[.zst]` extension is a folder.  Roads are
assigned to counties (OSM `boundary=administrative` + `admin_level=6`,
read from the same extract in three id-filtered passes, ~2 s per state,
cached next to the extract) by the county containing each road's midpoint:

```
route-learning-seeds\41.8800N_87.6500W_15km\
  index.json                   set summary: counties, road counts, bboxes
  Cook County.jsonl.zst        a normal seed bundle (header has osm_county)
  Cook County.map.json         map sidecar: way geometry + scores, for the editor
  DuPage County.jsonl.zst
  ...
  Unassigned.jsonl.zst         roads outside every county (water, missing data)
```

Counties cut by the extract's clip edge are repaired by closing the gap
(rejected if the gap exceeds 35 % of the perimeter); a county mostly
outside the extract is left to its neighbour's extract.  `--out` with a
file name still writes one bundle, plus a `.map.json` sidecar.  The GUI
writes each run to its own subfolder under the chosen output folder.

Bundles stay coordinate-free (the schema bans lat/lon); geometry lives
only in the `.map.json` sidecar.  The sidecar is read locally by the
editor and, on the car, by the route scorer (below); it is never uploaded.

## Map editor

```powershell
osm_seed.exe --map C:\Users\me\route-learning-seeds      # or the GUI's "Open map editor"
python openpilot\selfdrive\navigation\route_learning\map_server.py C:\path\to\seeds
```

Opens an app window (Edge `--app`, else the default browser) on a local
server bound to 127.0.0.1 with a random port and per-session token.

* Left: every seed set and county under the folder; click one to load it.
* Pan/zoom like a web map; basemap is OpenStreetMap tiles (dark, standard
  or muted; switch top-left).  Needs internet for tiles and Leaflet.
* **Colour by** overall score — exactly av_route's formula over the five
  OSM factors, Σ weight·conf·score / Σ weight·conf — or any single factor,
  or confidence.  The legend has five 20-point bins plus "no data"; click
  a bin to hide/show it.  Line width = road class; dashed = edited; grey
  dotted = excluded.
* Hover for details; **click a road** to edit any factor's score and
  confidence, exclude it, or reset it to the seeder's values.  The panel
  lists the OSM evidence behind the scores (signals, stops, junctions,
  tightest curve, design speed, lanes).  Edits are staged (count shown)
  until **Save** (Ctrl+S).
* Save rewrites the sidecar and regenerates that county's bundle from it
  (two direction records per two-way road, one per one-way).  The first
  save keeps the untouched bundle in `.orig\`.  The editor exits about
  90 s after its window closes (standalone mode).

## On the car: seeds in route choice (nav-learning)

Copy a seed set (the whole run folder — `.map.json` sidecars are what the
car reads) to the device:

```powershell
scp -r $HOME\route-learning-seeds\41.5900N_93.6200W_20km comma@<device-ip>:/data/media/0/route_learning/seeds/
```

`navd` creates a `SeedEvidenceProvider` (`seed_evidence.py`) at start and
passes it to `av_route.select_route`.  For each candidate route it:

1. resamples the route polyline every 25 m (≤ 6000 points);
2. loads only the sidecars whose bounding box touches the route;
3. matches each point to the nearest seeded road within 20 m whose
   direction agrees within 45° (one-way roads match forwards only;
   excluded roads never match);
4. returns, per factor, value = Σ conf·score / Σ conf and confidence =
   Σ conf / (100 × points), so a half-covered route carries half the
   confidence.

av_route blends that with its own basemap evidence for the same factor
(confidence-weighted average, higher confidence kept) and adds factors
the basemap has no opinion on (traffic control, lane markings).  Unseeded
areas return nothing and routing behaves exactly as before.  Each
sidecar is indexed once into `seeds/.cache/*.npz` (Polk County, 30k
roads: 0.4 s); later starts load the cache in ~10 ms and a route lookup
takes 1–25 ms.  Editing a sidecar (mtime/size change) rebuilds its cache;
new files are picked up within 60 s.  Any error is logged and treated as
"no seed evidence".  `NavRouteScore` gains a `seed` entry with
samples/matched/files for the selected route.  `ROUTE_SEED_DIR`
overrides the folder.

## Running the seeder from source

```powershell
python openpilot\selfdrive\navigation\route_learning\osm_seed.py `
    --center -87.6500,41.8800 --radius-km 15 `
    --out $HOME\route-learning-seeds\chicago       # folder → one bundle per county
#   --out $HOME\chicago-seed.jsonl.zst             # file   → one bundle
# offline / pre-downloaded:  add  --pbf C:\path\illinois-latest.osm.pbf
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

Produces `dist\osm_seed.exe` (one file, with tkinter, zstandard, numpy
and pyosmium bundled).  Double-click opens the GUI; `osm_seed.exe
--headless --center … --radius-km … --out …` runs the CLI; `osm_seed.exe
--map [FOLDER]` opens only the map editor.

## Running the tests

```powershell
python -m unittest discover -s openpilot\selfdrive\navigation\route_learning\tests -t .
```

108 tests, stdlib unittest (numpy needed for osm_factors/seed_evidence).  The eight end-to-end PBF tests (incl. a
throttled local HTTP server for streaming/resume, and county split) skip when
pyosmium isn't installed (e.g. on-device); queue tests cover both the
zstandard and plain-file writer paths.

## On-car performance notes

The only live piece is `seed_evidence.py`, used by navd on nav-learning
while a route is calculated (see above); with no seed folder it costs one
directory listing a minute.  Everything else is dormant library code —
nothing is wired to a cereal `SubMaster`, nothing is registered in
`system/manager/process_config.py`, nothing is started at boot.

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
