# navsim: a simulator and training loop for nav-conditioned driving models

navsim turns the navigation stack on this branch (navd's route handling, mapsd's
map frame, `av_route` Fastest/Blended/Chill selection and the route-learning map
sidecars) into a simulation environment, then trains models that take
navigation as input. It ships a small and a big starter model so newer models
can be trained off them.

It reuses the on-car code instead of re-implementing it:

| piece | reused from |
| --- | --- |
| route selection and score report | `selfdrive/navigation/av_route.select_route` |
| instructions, banners, step transitions | `navd.RouteEngine.send_instruction` (mirrored in `nav.Navigator`) |
| the map frame the model sees | `selfdrive/navigation/renderer.MapRenderer.render`, route-snapped like `mapsd` |
| route geometry helpers | `selfdrive/navigation/route` |
| real-road worlds | `tools/route_learning` `.map.json` sidecars |
| plan time/distance grid | `selfdrive/modeld/constants.ModelConstants` |

Nothing here runs on the car or touches steering, the signer or panda.

## Quick start

From the repository root, with PyTorch installed (`pip install torch onnx onnxruntime`):

```bash
export PYTHONPATH=$PWD
python -m openpilot.tools.navsim starter --out navsim_runs --quick   # 5-minute smoke test of everything
python -m openpilot.tools.navsim starter --out navsim_runs           # retrain the starter models yourself (several hours on a CPU)
python -m openpilot.tools.navsim app --root navsim_runs              # open http://localhost:8765
```

The app has two tabs:

- **Simulate:** load a world (procedural or a route-learning `.map.json`), click a
  start and a destination, compare the alternatives with your AV score
  breakdown, then drive the route with the expert or any trained model. It
  shows the exact 256x256 map frame, the instruction and the desire outputs
  next to the expert's label, and draws the model's planned path.
- **Data & training:** generate datasets, train, warm-start, distill, run the
  closed-loop evaluation and export ONNX, with live logs and training curves.

## The pieces

```
world.py      road networks: procedural towns with an interstate, or route-learning map sidecars
routing.py    edge-based Dijkstra with turn costs and alternatives -> Mapbox-shaped routes -> av_route.select_route
nav.py        navd-equivalent instructions and the model's nav encodings
sim.py        bicycle model at 20 Hz, lane-level reference path, expert driver, map rendering, labels
dataset.py    parallel expert rollouts with DART-style perturbations, or DAgger rollouts of a model -> .npz shards
models.py     NavNetSmall (~0.4M params) and NavNetBig (~6.2M params), same interface
train.py      training, warm start (--init) and distillation (--teacher)
evaluate.py   closed-loop driving: completion, off-route, stalls, lateral error, desire agreement
export.py     ONNX export with onnxruntime verification
live.py       builds the same inputs from cereal messages (navRoute, navInstruction, GPS, the map frame)
pipeline.py   the starter pipeline: data -> big teacher -> small student -> DAgger round -> eval -> ONNX
app/          the web app (stdlib HTTP server, one HTML page)
```

### Model interface (v1)

| input | shape | meaning |
| --- | --- | --- |
| `map` | 1x128x128 uint8 | mapsd's frame, 2x2 averaged |
| `nav_instructions` | 150 | comma's 0.9.x encoding: 50 bins of 20 m (25 behind the car) x {straight, left, right} |
| `nav_state` | 28 | valid, distance to maneuver, distance remaining, speed limit, maneuver type and modifier one-hots |
| `route_points` | 33x2 | the route ahead in the car frame at `X_IDXS`, meters |
| `ego` | 4 | v/30, a/3, curvature*10, 1 |

| output | shape | meaning |
| --- | --- | --- |
| `nav_features` | 256 | bottleneck every head reads; the hand-off to a vision model |
| `desire_logits` / `desire_probs` | 8 | openpilot `Desire`, i.e. what to feed modeld's desire input |
| `plan_pos`, `plan_log_std` | 33x2 | future positions at `T_IDXS` with Laplace scale |
| `plan_vel` | 33 | future speeds |
| `action` | 2 | curvature (1/m, left positive) and acceleration |

navd publishes only the current maneuver today (`allManeuvers` stays empty), so
training drops the maneuvers after the first one 30% of the time and
`live.py` falls back to the current maneuver. Filling `allManeuvers` in navd
lets the models see further ahead.

## Why DAgger

Trained on expert driving alone, both models predicted turns and desires well
(97 to 98% desire accuracy on towns they never saw) but drifted off the lane
when driving themselves: the expert never leaves the path, so the data never
shows how to get back to it. A DAgger round fixes that: the small model drives,
the expert labels every state it reaches (and takes over past 4 m so the trip
continues), and both models are retrained on the mix. Plan labels for those
states come from an expert rollout from the same state. Run more rounds with
`--dagger-rounds`, or by hand with `gen --policy`.

GPS in the sim is a slowly drifting error (1 m, 10 s correlation) plus 0.3 m
of jitter, closer to a filtered fix than independent noise per frame.

## Training newer models off the starter

```bash
# DAgger: let a model drive and have the expert label where it goes
python -m openpilot.tools.navsim gen --out navsim_runs/data/dagger2 --worlds procedural:0-59 --episodes 8 --policy navsim_runs/runs/starter_small/model.pt

# more data, including real roads from your route-learning maps
python -m openpilot.tools.navsim gen --out navsim_runs/data/more --worlds procedural:100-199 path/to/area.map.json --episodes 12

# fine-tune the big model on it (warm start keeps every layer whose shape still matches)
python -m openpilot.tools.navsim train --arch big --init navsim_runs/runs/starter_big/model.pt \
  --data navsim_runs/data/train navsim_runs/data/more --val navsim_runs/data/val --out navsim_runs/runs/big2 --epochs 3

# distill a new small model from it
python -m openpilot.tools.navsim train --arch small --teacher navsim_runs/runs/big2/model.pt \
  --data navsim_runs/data/train navsim_runs/data/more --val navsim_runs/data/val --out navsim_runs/runs/small2

python -m openpilot.tools.navsim eval --model navsim_runs/runs/small2/model.pt --worlds procedural:2000-2004
python -m openpilot.tools.navsim export --model navsim_runs/runs/small2/model.pt
```

A new architecture only needs to keep the input and output names in
`models.py`; add it to `ARCHS` and it works with the dataset, losses,
distillation, evaluation, export and app. Checkpoints record their lineage
(teacher and warm-start parents), so each run says what it came from.

## Starter models

The two starter models ship in `starter/small` and `starter/big` (weights,
training log and driving test). The app copies them into its runs as
`starter_small` and `starter_big`, so you can drive them or train from them
right away (`--init navsim_runs/runs/starter_big/model.pt`). ONNX files are
tracked by git LFS in this repository, so export them locally with the command
above instead of committing them. Both export and match PyTorch to within 1e-4.

Driving test: 20 trips, 4 in each of five towns neither model trained on
(`procedural:2000-2004`), the model steering and setting speed on its own.
Desire accuracy is on the held-out validation set.

| model | parameters | trips finished | lane error mean / max | desire accuracy | plan error (avg / at 10 s) |
| --- | --- | --- | --- | --- | --- |
| small | 0.4 M | 20 of 20 | 1.10 m / 5.5 m | 98.4% | 1.64 m / 7.1 m |
| big | 6.2 M | 17 of 20 | 1.12 m / 6.1 m | 98.4% | 1.81 m / 9.0 m |

How they were made:

1. Expert data: 60 towns, 12 trips each, about 210k frames, plus a 13.7k-frame
   validation set from separate towns.
2. small: trained from scratch on the expert data plus DAgger round 1 (480 trips
   driven by an earlier small model, 170k frames), then fine-tuned with DAgger
   round 2 (480 trips driven by itself, 141k frames).
3. big: warm-started from an expert-data big model, fine-tuned on the same
   expert and DAgger data (120k-frame sample, 2 epochs).

The small model is the better driver for now because the DAgger rounds were
driven by small models. The next round to run is DAgger with the big model as
the driver (`gen --policy navsim_runs/runs/starter_big/model.pt`), then
fine-tune both. Right lane changes are the weakest desire (about 50% recall on
validation): they are rare in the data, so more trips with right exits will help.

## Limits

- No other traffic, pedestrians or signals that stop the car; the expert slows
  for turns and curvature only.
- No camera images. The models learn the navigation half of driving; joining
  them to openpilot's vision model (through `nav_features` or `desire`) is the
  next step, for example in a MetaDrive or CARLA bridge, or on logged drives.
- The AV evidence in procedural worlds (lane markings, traffic control) is
  synthetic. Route-learning maps carry your real seeded factors.
- Nothing is wired into `modeld` or the manager. `live.py` is the bridge to use
  when that happens.

Tests: `python -m pytest openpilot/tools/navsim/tests -q`.
