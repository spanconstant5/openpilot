"""navsim command line.

  python -m openpilot.tools.navsim gen     --out data/train --worlds procedural:0-59 --episodes 12
  python -m openpilot.tools.navsim train   --arch small --data data/train --val data/val --out runs/small
  python -m openpilot.tools.navsim eval    --model runs/small/model.pt --worlds procedural:2000-2003
  python -m openpilot.tools.navsim export  --model runs/small/model.pt
  python -m openpilot.tools.navsim starter --out navsim_runs          # the whole pipeline: data, big, small, eval, ONNX
  python -m openpilot.tools.navsim app     --root navsim_runs         # the web app (http://localhost:8765)

A world is ``procedural:SEED`` (or ``procedural:A-B`` for a range) or a path to a
route-learning ``.map.json`` sidecar.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

STARTER_KNOBS = ('big_epochs', 'big_max_samples', 'small_epochs', 'small_max_samples', 'eval_worlds', 'eval_trips',
                 'dagger_rounds', 'dagger_episodes', 'dagger_epochs')


def expand_worlds(specs: list[str]) -> list[str]:
  out = []
  for spec in specs:
    if spec.startswith('procedural:') and '-' in spec.split(':', 1)[1]:
      a, b = spec.split(':', 1)[1].split('-')
      out += [f'procedural:{i}' for i in range(int(a), int(b) + 1)]
    else:
      out.append(spec)
  return out


def cmd_gen(args):
  from openpilot.tools.navsim.dataset import DatasetSpec, generate
  spec = DatasetSpec(worlds=expand_worlds(args.worlds), episodes_per_world=args.episodes, seed=args.seed, policy=args.policy)
  meta = generate(spec, args.out, args.workers, progress=lambda p: print(f"{p['done']}/{p['total']} jobs, {p['samples']} samples", flush=True))
  print(json.dumps({k: v for k, v in meta.items() if k != 'spec'}, indent=2))


def cmd_train(args):
  from openpilot.tools.navsim.train import TrainConfig, train
  cfg = TrainConfig(arch=args.arch, data=tuple(args.data), val=tuple(args.val or ()), out=args.out, epochs=args.epochs,
                    batch_size=args.batch_size, lr=args.lr, init=args.init, teacher=args.teacher, threads=args.threads,
                    max_samples=args.max_samples, seed=args.seed)

  def show(rec):
    if rec['event'] == 'epoch':
      print(f"epoch {rec['epoch']} loss {rec['train_loss']} val {json.dumps(rec['val'])}", flush=True)
    else:
      print(f"step {rec['step']}/{rec['total_steps']} loss {rec['loss']}", flush=True)
  print(json.dumps(train(cfg, show), indent=2))


def cmd_eval(args):
  from openpilot.tools.navsim.evaluate import evaluate_model
  from openpilot.tools.navsim.train import load_checkpoint
  model, _ = load_checkpoint(args.model)
  res = evaluate_model(model, expand_worlds(args.worlds), args.trips, progress=lambda p: print(f"{p['done']}/{p['total']}", flush=True))
  res.pop('per_trip')
  print(json.dumps(res, indent=2))
  if args.out:
    pathlib.Path(args.out).write_text(json.dumps(res, indent=2))


def cmd_export(args):
  from openpilot.tools.navsim.export import export_onnx
  print(json.dumps(export_onnx(args.model, args.out), indent=2, default=str))


def cmd_starter(args):
  from openpilot.tools.navsim.pipeline import StarterConfig, run_starter
  cfg = StarterConfig(root=args.out, quick=args.quick, distill=args.distill)
  for k in STARTER_KNOBS:
    if getattr(args, k) is not None:
      setattr(cfg, k, getattr(args, k))
  print(json.dumps(run_starter(cfg, log=lambda m: print(m, flush=True)), indent=2, default=str))


def cmd_app(args):
  from openpilot.tools.navsim.app.server import serve
  serve(args.root, args.host, args.port)


def main(argv=None):
  p = argparse.ArgumentParser(prog='navsim', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  sub = p.add_subparsers(dest='cmd', required=True)

  g = sub.add_parser('gen', help='generate a dataset from expert episodes')
  g.add_argument('--out', required=True)
  g.add_argument('--worlds', nargs='+', default=['procedural:0-59'])
  g.add_argument('--episodes', type=int, default=12, help='episodes per world')
  g.add_argument('--seed', type=int, default=0)
  g.add_argument('--workers', type=int, default=None)
  g.add_argument('--policy', help='checkpoint to drive with; the expert labels the states it visits (DAgger)')
  g.set_defaults(fn=cmd_gen)

  t = sub.add_parser('train', help='train, fine-tune (--init) or distill (--teacher) a model')
  t.add_argument('--arch', choices=['small', 'big'], default='small')
  t.add_argument('--data', nargs='+', required=True)
  t.add_argument('--val', nargs='*')
  t.add_argument('--out', required=True)
  t.add_argument('--epochs', type=int, default=10)
  t.add_argument('--batch-size', type=int, default=256)
  t.add_argument('--lr', type=float, default=1e-3)
  t.add_argument('--init', help='warm start from this checkpoint (any arch; matching layers are copied)')
  t.add_argument('--teacher', help='distill from this checkpoint')
  t.add_argument('--threads', type=int, default=0)
  t.add_argument('--max-samples', type=int, default=0)
  t.add_argument('--seed', type=int, default=0)
  t.set_defaults(fn=cmd_train)

  e = sub.add_parser('eval', help='closed-loop evaluation in the simulator')
  e.add_argument('--model', required=True)
  e.add_argument('--worlds', nargs='+', default=['procedural:2000-2004'])
  e.add_argument('--trips', type=int, default=4)
  e.add_argument('--out')
  e.set_defaults(fn=cmd_eval)

  x = sub.add_parser('export', help='export a checkpoint to ONNX and verify it')
  x.add_argument('--model', required=True)
  x.add_argument('--out')
  x.set_defaults(fn=cmd_export)

  s = sub.add_parser('starter', help='build the starter models end to end')
  s.add_argument('--out', default='navsim_runs')
  s.add_argument('--quick', action='store_true', help='a few minutes, for a smoke test')
  for k in STARTER_KNOBS:
    s.add_argument('--' + k.replace('_', '-'), type=int, dest=k)
  s.add_argument('--distill', action='store_true', help='also distill the small model from the big one')
  s.set_defaults(fn=cmd_starter)

  a = sub.add_parser('app', help='run the web app')
  a.add_argument('--root', default='navsim_runs', help='folder with data/ and runs/')
  a.add_argument('--host', default='127.0.0.1')
  a.add_argument('--port', type=int, default=8765)
  a.set_defaults(fn=cmd_app)

  args = p.parse_args(argv)
  args.fn(args)


if __name__ == '__main__':
  sys.exit(main())
