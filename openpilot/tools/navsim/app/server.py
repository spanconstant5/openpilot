"""The navsim web app: plan routes with the AV-friendly selector, watch the expert or a model drive, and run
data generation, training, evaluation and export as background jobs.

  python -m openpilot.tools.navsim app --root navsim_runs      # then open http://127.0.0.1:8765

Standard library only (plus the navsim stack).  It binds to localhost by default; jobs run the navsim CLI with
validated arguments, never a shell.
"""
from __future__ import annotations

import base64
import json
import math
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

from openpilot.selfdrive.navigation.av_route import RouteMode
from openpilot.tools.navsim.routing import build_route, plan_trip
from openpilot.tools.navsim.sim import DESIRE_NAMES, Episode, EpisodeConfig, WorldMapRenderer
from openpilot.tools.navsim.world import World, load_world

HERE = pathlib.Path(__file__).parent
REPO = HERE.parents[3]
STARTER_DIR = pathlib.Path(__file__).resolve().parents[1] / 'starter'
NAME_RE = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
WORLD_RE = re.compile(r'^(procedural:\d{1,6}|[^\0]{1,512}\.map\.json)$')


def png_gray(image: np.ndarray) -> str:
  """A base64 PNG of a uint8 grayscale image (no imaging library needed)."""
  h, w = image.shape
  raw = b''.join(b'\x00' + image[y].tobytes() for y in range(h))

  def chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
  png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 0, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b'')
  return base64.b64encode(png).decode()


class Drive:
  """One live drive in the app: an episode stepped on demand by the browser."""

  def __init__(self, world: World, renderer: WorldMapRenderer, trip, driver_name: str, model=None):
    self.episode = Episode(trip, EpisodeConfig(perturb_prob=0.0, gps_noise=1.0, bearing_noise=1.0), seed=0, renderer=renderer)
    self.driver_name = driver_name
    self.model = model
    self.driver = None
    if model is not None:
      from openpilot.tools.navsim.evaluate import ModelDriver
      self.driver = ModelDriver(model)
    self.last_out = None
    self.trail: list[list[float]] = []
    self.done = False
    self.off_route = False
    self.lock = threading.Lock()
    self.last_used = time.monotonic()

  def advance(self, steps: int) -> dict:
    from openpilot.tools.navsim.evaluate import OFF_ROUTE_METERS
    ep = self.episode
    with self.lock:
      self.last_used = time.monotonic()
      for _ in range(steps):
        if self.done:
          break
        _, label_curv, label_accel = ep.label()
        if self.driver is not None:
          if ep.step_count % 2 == 0 or self.last_out is None:
            self.last_out = self.driver(ep.observe())
          curv, accel = float(self.last_out['action'][0]), float(self.last_out['action'][1])
        else:
          curv, accel = label_curv, label_accel
        ep.apply(curv, accel, perturb=False)
        if ep.step_count % 4 == 0:
          self.trail.append([round(ep.car.x, 1), round(ep.car.y, 1)])
        if ep.lateral_error() > OFF_ROUTE_METERS and self.driver is not None:
          self.done = self.off_route = True
        if ep.expert.done and ep.car.v < 0.3:
          self.done = True
      obs = ep.observe()
      if self.driver is not None:
        self.last_out = self.driver(obs)
      label = int(ep.ref.desire[ep.ref.index(ep.expert.s)])
      instr = ep.instruction
      state = {
        'car': [ep.car.x, ep.car.y, ep.car.yaw], 'v': ep.car.v, 'a': ep.car.a, 'curvature': ep.car.curvature,
        'trail': self.trail[-600:], 't': ep.step_count / 20.0, 'progress': ep.expert.s, 'route_length': float(ep.ref.s[-1]),
        'lateral_error': ep.lateral_error(), 'done': self.done, 'off_route': self.off_route,
        'map_png': png_gray(obs['map_full']) if obs['map_full'] is not None else None,
        'instruction': {'text': instr.maneuverPrimaryText, 'type': instr.maneuverType, 'modifier': instr.maneuverModifier,
                        'distance': instr.maneuverDistance, 'remaining': instr.distanceRemaining, 'time': instr.timeRemaining,
                        'all': [[m.distance, m.type, m.modifier] for m in instr.allManeuvers[:5]]},
        'label_desire': DESIRE_NAMES[label], 'desire_names': DESIRE_NAMES,
        'route_points': obs['route_points'].tolist(), 'nav_instructions': obs['nav_instructions'].tolist(),
        'driver': self.driver_name,
      }
      if self.last_out is not None:
        logits = self.last_out['desire_logits']
        p = np.exp(logits - logits.max())
        p /= p.sum()
        c, s = math.cos(ep.car.yaw), math.sin(ep.car.yaw)
        plan = self.last_out['plan_pos']
        world_plan = np.column_stack((ep.car.x + c * plan[:, 0] - s * plan[:, 1], ep.car.y + s * plan[:, 0] + c * plan[:, 1]))
        state.update({'desire_probs': p.round(3).tolist(), 'plan': world_plan.round(2).tolist(),
                      'plan_speed': self.last_out['plan_vel'].round(2).tolist(),
                      'action': self.last_out['action'].tolist()})
      return state


class App:
  def __init__(self, root: str | os.PathLike):
    self.root = pathlib.Path(root).resolve()
    (self.root / 'data').mkdir(parents=True, exist_ok=True)
    (self.root / 'runs').mkdir(parents=True, exist_ok=True)
    (self.root / 'jobs').mkdir(parents=True, exist_ok=True)
    self.seed_starters()
    self.worlds: dict[str, tuple[World, WorldMapRenderer]] = {}
    self.drives: dict[str, Drive] = {}
    self.jobs: dict[str, dict] = {}
    self.models: dict[str, object] = {}
    self.lock = threading.Lock()

  def seed_starters(self):
    # The shipped starter models show up as runs starter_small and starter_big, ready to drive or train from.
    for src in sorted(STARTER_DIR.glob('*/model.pt')):
      dst = self.root / 'runs' / f'starter_{src.parent.name}'
      if not dst.exists():
        shutil.copytree(src.parent, dst)

  # ---- worlds and routes ------------------------------------------------------------------------------------------
  def world(self, spec: str) -> tuple[World, WorldMapRenderer]:
    if not WORLD_RE.match(spec):
      raise ValueError('world must be procedural:N or a .map.json path')
    with self.lock:
      if spec not in self.worlds:
        if len(self.worlds) > 6:
          self.worlds.pop(next(iter(self.worlds)))
        w = load_world(spec)
        self.worlds[spec] = (w, WorldMapRenderer(w))
      return self.worlds[spec]

  def nearest_node(self, world: World, point) -> int:
    nodes = world.drivable_nodes()
    pts = np.array([world.nodes[n] for n in nodes])
    return int(nodes[int(np.argmin(np.linalg.norm(pts - np.asarray(point, dtype=float), axis=1)))])

  def route(self, body: dict) -> dict:
    world, _ = self.world(body['world'])
    a, b = self.nearest_node(world, body['start']), self.nearest_node(world, body['goal'])
    if a == b:
      raise ValueError('start and destination are the same junction')
    mode = RouteMode(int(body.get('mode', 1)))
    trip = plan_trip(world, a, b, mode)
    if trip is None:
      raise ValueError('no route between those points')
    selected = trip.score.index if mode != RouteMode.FASTEST else 0
    alternatives = []
    for i, route in enumerate(trip.alternatives):
      geom = np.concatenate([world.to_local(np.array(s['geometry']['coordinates'])) for s in route['legs'][0]['steps']])
      alternatives.append({'index': i, 'geometry': geom.round(1).tolist(), 'distance': route['distance'], 'duration': route['duration'],
                           'steps': [{'type': s['maneuver']['type'], 'modifier': s['maneuver'].get('modifier', ''), 'name': s['name'],
                                      'distance': s['distance']} for s in route['legs'][0]['steps']]})
    return {'start': a, 'goal': b, 'mode': int(mode), 'selected': selected, 'alternatives': alternatives,
            'report': trip.report}

  # ---- drives ------------------------------------------------------------------------------------------------------
  def load_model(self, run: str):
    if not NAME_RE.match(run):
      raise ValueError('bad run name')
    path = self.root / 'runs' / run / 'model.pt'
    key = f'{run}:{path.stat().st_mtime}'
    if key not in self.models:
      from openpilot.tools.navsim.train import load_checkpoint
      self.models[key] = load_checkpoint(path)[0]
    return self.models[key]

  def start_drive(self, body: dict) -> dict:
    world, renderer = self.world(body['world'])
    mode = RouteMode(int(body.get('mode', 1)))
    a, b = int(body['start_node']), int(body['goal_node'])
    trip = plan_trip(world, a, b, mode)
    if trip is None:
      raise ValueError('no route')
    alt = body.get('alternative')
    if alt is not None and 0 <= int(alt) < len(trip.alternatives):
      route = trip.alternatives[int(alt)]
      trip.route, trip.edges = route, list(route['navsim_edges'])
    driver = body.get('driver', 'expert')
    model = None if driver == 'expert' else self.load_model(driver)
    drive = Drive(world, renderer, trip, driver, model)
    did = uuid.uuid4().hex[:12]
    with self.lock:
      stale = [k for k, d in self.drives.items() if time.monotonic() - d.last_used > 600]
      for k in stale:
        self.drives.pop(k)
      self.drives[did] = drive
    ref = drive.episode.ref
    return {'id': did, 'reference': ref.xy[::3].round(1).tolist(), 'route': build_route(world, trip.edges)['distance']}

  # ---- data, runs, jobs ---------------------------------------------------------------------------------------------
  def state(self) -> dict:
    datasets = []
    for d in sorted((self.root / 'data').glob('*/dataset.json')):
      meta = json.loads(d.read_text())
      datasets.append({'name': d.parent.name, 'samples': meta.get('samples'), 'episodes': meta.get('episodes'),
                       'worlds': len(meta.get('spec', {}).get('worlds', [])), 'maneuvers': meta.get('maneuvers')})
    runs = []
    for r in sorted((self.root / 'runs').iterdir()) if (self.root / 'runs').exists() else []:
      if not (r / 'metrics.jsonl').exists():
        continue
      best, start = None, None
      for line in (r / 'metrics.jsonl').read_text().splitlines():
        rec = json.loads(line)
        if rec['event'] == 'start':
          start = rec
        if rec['event'] == 'epoch':
          best = rec['val']
      ev = json.loads((r / 'eval.json').read_text()) if (r / 'eval.json').exists() else None
      if ev:
        ev.pop('per_trip', None)
      runs.append({'name': r.name, 'has_model': (r / 'model.pt').exists(), 'onnx': (r / 'model.onnx').exists(),
                   'arch': (start or {}).get('config', {}).get('arch'), 'parameters': (start or {}).get('parameters'),
                   'lineage': (start or {}).get('lineage'), 'val': best, 'eval': ev})
    jobs = []
    for jid, job in list(self.jobs.items()):
      proc = job['proc']
      code = proc.poll()
      tail = ''
      try:
        tail = ''.join(pathlib.Path(job['log']).read_text(errors='replace').splitlines(keepends=True)[-12:])
      except OSError:
        pass
      jobs.append({'id': jid, 'kind': job['kind'], 'args': job['args'], 'status': 'running' if code is None else ('done' if code == 0 else f'failed ({code})'),
                   'started': job['started'], 'tail': tail})
    return {'root': str(self.root), 'datasets': datasets, 'runs': runs, 'jobs': jobs[::-1],
            'modes': ['fastest', 'blended', 'chill']}

  def metrics(self, run: str) -> list:
    if not NAME_RE.match(run):
      raise ValueError('bad run name')
    path = self.root / 'runs' / run / 'metrics.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

  def start_job(self, body: dict) -> dict:
    kind = body.get('kind')
    p = body.get('params', {})

    def name(key, default):
      v = str(p.get(key) or default)
      if not NAME_RE.match(v):
        raise ValueError(f'{key} must be a simple name')
      return v

    def worlds(key, default):
      specs = str(p.get(key) or default).split()
      for s in specs:
        if not re.match(r'^procedural:\d{1,6}(-\d{1,6})?$', s) and not s.endswith('.map.json'):
          raise ValueError(f'bad world {s}')
      return specs

    def num(key, default, lo, hi, cast=int):
      return str(max(lo, min(hi, cast(p.get(key, default)))))

    data, runs = self.root / 'data', self.root / 'runs'
    if kind == 'gen':
      args = ['gen', '--out', str(data / name('name', 'train')), '--worlds', *worlds('worlds', 'procedural:0-59'),
              '--episodes', num('episodes', 12, 1, 1000), '--seed', num('seed', 0, 0, 10**6)]
    elif kind == 'train':
      args = ['train', '--arch', 'big' if p.get('arch') == 'big' else 'small', '--out', str(runs / name('name', 'small')),
              '--data', *[str(data / name('data', 'train'))], '--val', str(data / name('val', 'val')),
              '--epochs', num('epochs', 10, 1, 500), '--batch-size', num('batch_size', 256, 8, 4096),
              '--lr', num('lr', 1e-3, 1e-6, 1e-1, float), '--max-samples', num('max_samples', 0, 0, 10**8)]
      for key in ('init', 'teacher'):
        if p.get(key):
          args += [f'--{key}', str(runs / name(key, '') / 'model.pt')]
    elif kind == 'eval':
      run = name('run', 'small')
      args = ['eval', '--model', str(runs / run / 'model.pt'), '--worlds', *worlds('worlds', 'procedural:2000-2004'),
              '--trips', num('trips', 4, 1, 100), '--out', str(runs / run / 'eval.json')]
    elif kind == 'export':
      run = name('run', 'small')
      args = ['export', '--model', str(runs / run / 'model.pt'), '--out', str(runs / run / 'model.onnx')]
    elif kind == 'starter':
      args = ['starter', '--out', str(self.root)] + (['--quick'] if p.get('quick') else [])
    else:
      raise ValueError('unknown job kind')
    jid = uuid.uuid4().hex[:8]
    log = self.root / 'jobs' / f'{jid}.log'
    env = dict(os.environ)
    env['PYTHONPATH'] = str(REPO) + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    proc = subprocess.Popen([sys.executable, '-m', 'openpilot.tools.navsim', *args], stdout=log.open('w'), stderr=subprocess.STDOUT,
                            env=env, cwd=str(REPO))
    self.jobs[jid] = {'proc': proc, 'kind': kind, 'args': args, 'log': str(log), 'started': time.time()}  # noqa: TID251  wall clock for the UI
    return {'id': jid, 'args': args}

  def stop_job(self, jid: str) -> dict:
    job = self.jobs.get(jid)
    if job and job['proc'].poll() is None:
      job['proc'].terminate()
    return {'stopped': jid}


def make_handler(app: App):
  class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
      pass

    def send_json(self, obj, code=200):
      data = json.dumps(obj, default=lambda o: o.tolist() if isinstance(o, np.ndarray) else float(o) if isinstance(o, np.floating) else str(o)).encode()
      self.send_response(code)
      self.send_header('Content-Type', 'application/json')
      self.send_header('Content-Length', str(len(data)))
      self.end_headers()
      self.wfile.write(data)

    def do_GET(self):
      url = urlparse(self.path)
      try:
        if url.path in ('/', '/index.html'):
          data = (HERE / 'index.html').read_bytes()
          self.send_response(200)
          self.send_header('Content-Type', 'text/html; charset=utf-8')
          self.send_header('Content-Length', str(len(data)))
          self.end_headers()
          self.wfile.write(data)
        elif url.path == '/api/state':
          self.send_json(app.state())
        elif url.path == '/api/world':
          spec = parse_qs(url.query).get('spec', ['procedural:0'])[0]
          self.send_json(app.world(spec)[0].to_json())
        elif url.path.startswith('/api/drive/'):
          did = url.path.split('/')[3]
          steps = int(parse_qs(url.query).get('steps', ['4'])[0])
          drive = app.drives.get(did)
          if drive is None:
            self.send_json({'error': 'no such drive'}, 404)
          else:
            self.send_json(drive.advance(max(0, min(steps, 100))))
        elif url.path.startswith('/api/metrics/'):
          self.send_json(app.metrics(url.path.split('/')[3]))
        else:
          self.send_json({'error': 'not found'}, 404)
      except Exception as e:  # report to the page rather than dropping the connection
        self.send_json({'error': f'{type(e).__name__}: {e}'}, 400)

    def do_POST(self):
      url = urlparse(self.path)
      try:
        length = int(self.headers.get('Content-Length', 0))
        body = json.loads(self.rfile.read(length) or b'{}')
        if url.path == '/api/route':
          self.send_json(app.route(body))
        elif url.path == '/api/drive':
          self.send_json(app.start_drive(body))
        elif url.path == '/api/jobs':
          self.send_json(app.start_job(body))
        elif url.path == '/api/jobs/stop':
          self.send_json(app.stop_job(str(body.get('id'))))
        else:
          self.send_json({'error': 'not found'}, 404)
      except Exception as e:
        self.send_json({'error': f'{type(e).__name__}: {e}'}, 400)
  return Handler


def serve(root: str = 'navsim_runs', host: str = '127.0.0.1', port: int = 8765):
  app = App(root)
  server = ThreadingHTTPServer((host, port), make_handler(app))
  print(f'navsim app on http://{host}:{port}  (root {app.root})', flush=True)
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    for job in app.jobs.values():
      if job['proc'].poll() is None:
        job['proc'].terminate()
