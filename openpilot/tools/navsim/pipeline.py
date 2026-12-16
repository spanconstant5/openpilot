"""The starter pipeline: data -> big teacher -> small student distilled from it -> closed-loop eval -> ONNX.

Everything lands under one root folder that the app also reads:

  ROOT/data/train, ROOT/data/val        datasets
  ROOT/runs/big, ROOT/runs/small        checkpoints and metrics
  ROOT/runs/<name>/model.onnx           exported models
  ROOT/runs/<name>/eval.json            closed-loop results
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass

from openpilot.tools.navsim.dataset import DatasetSpec, generate


@dataclass
class StarterConfig:
  root: str = 'navsim_runs'
  quick: bool = False
  train_worlds: int = 60
  episodes_per_world: int = 12
  big_epochs: int = 3
  big_max_samples: int = 60000
  small_epochs: int = 12
  small_max_samples: int = 0
  eval_worlds: int = 5
  eval_trips: int = 4


def run_starter(cfg: StarterConfig, log=print) -> dict:
  root = pathlib.Path(cfg.root)
  if cfg.quick:
    cfg.train_worlds, cfg.episodes_per_world, cfg.big_epochs, cfg.big_max_samples = 4, 4, 1, 4000
    cfg.small_epochs, cfg.eval_worlds, cfg.eval_trips = 2, 1, 2
  data, runs = root / 'data', root / 'runs'
  summary: dict = {}
  if not (data / 'train' / 'dataset.json').exists():
    log('generating training data')
    summary['train_data'] = generate(DatasetSpec([f'procedural:{i}' for i in range(cfg.train_worlds)], cfg.episodes_per_world, seed=1), data / 'train')
  if not (data / 'val' / 'dataset.json').exists():
    log('generating validation data')
    summary['val_data'] = generate(DatasetSpec([f'procedural:{1000 + i}' for i in range(max(2, cfg.train_worlds // 10))], 8, seed=2), data / 'val')

  from openpilot.tools.navsim.evaluate import evaluate_model
  from openpilot.tools.navsim.export import export_onnx
  from openpilot.tools.navsim.train import TrainConfig, load_checkpoint, train

  def step_log(rec):
    if rec['event'] == 'epoch':
      log(f"  epoch {rec['epoch']}: {json.dumps(rec['val'])}")

  log('training the big teacher')
  summary['big'] = train(TrainConfig(arch='big', data=(str(data / 'train'),), val=(str(data / 'val'),), out=str(runs / 'big'),
                                     epochs=cfg.big_epochs, batch_size=128, lr=5e-4, max_samples=cfg.big_max_samples), step_log)
  log('training the small model, distilled from the big one')
  summary['small'] = train(TrainConfig(arch='small', data=(str(data / 'train'),), val=(str(data / 'val'),), out=str(runs / 'small'),
                                       epochs=cfg.small_epochs, batch_size=256, lr=1e-3, max_samples=cfg.small_max_samples,
                                       teacher=str(runs / 'big' / 'model.pt')), step_log)
  eval_worlds = [f'procedural:{2000 + i}' for i in range(cfg.eval_worlds)]
  for name in ('small', 'big'):
    log(f'closed-loop evaluation: {name}')
    model, _ = load_checkpoint(runs / name / 'model.pt')
    res = evaluate_model(model, eval_worlds, cfg.eval_trips)
    (runs / name / 'eval.json').write_text(json.dumps(res, indent=2))
    summary[f'{name}_eval'] = {k: v for k, v in res.items() if k != 'per_trip'}
    summary[f'{name}_onnx'] = export_onnx(runs / name / 'model.pt', runs / name / 'model.onnx')
  (root / 'starter_summary.json').write_text(json.dumps(summary, indent=2, default=str))
  return summary
