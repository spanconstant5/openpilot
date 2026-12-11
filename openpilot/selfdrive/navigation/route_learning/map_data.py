"""Map sidecars: road geometry + scores next to each seed bundle, and edits.

A seed bundle (``X.jsonl.zst``) is privacy-filtered and carries no
coordinates, so the map editor and the on-car route scorer read a sidecar
``X.map.json`` written alongside it.  The sidecar is the source of truth:
saving edits rewrites the sidecar and then regenerates the bundle from it,
so the two can never drift.  The first save keeps the untouched bundle as
``.orig/X.jsonl.zst``.

Sidecar format (``route-learning-map-v2``)::

  {"format": "route-learning-map-v2", "bundle": "Cook County.jsonl.zst",
   "county": "Cook County", "header": {...bundle header...},
   "factors": ["road_layout", "lane_markings", "traffic_control", ...],
   "weights": {"road_layout": 0.22, ...},          # av_route.AV_FACTOR_WEIGHTS subset
   "fields": ["id","hw","oneway","len","f","ed","x","orig","attrs","coords"],
   "ways": [[123, "primary", 0, 412, [[85,95],[80,60],[70,70],null,[95,45]],
             0, 0, null, {"signal": 2, ...}, [lon, lat, lon, lat, ...]], ...]}

``f`` holds one ``[score, confidence]`` (0..100) per name in ``factors``,
or null where the seeder had no evidence (e.g. Overpass seeds carry only
the first two).  ``ed`` = manually edited, ``x`` = excluded from the
bundle, ``orig`` = ``f`` as the seeder wrote it, kept from the first edit
so it can be reset; ``attrs`` = the raw evidence behind the scores (control
counts, junctions, peak lateral acceleration, lanes, design speed).

v1 files (fixed road_layout/lane_markings columns) are converted on load.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import time
from typing import Any

try:
  from openpilot.selfdrive.navigation.route_learning.schema import (
    OSM_SOURCEABLE_FACTORS, FactorPrior, WayPrior, encode_prior_line,
  )
except ImportError:  # pragma: no cover
  sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
  from schema import OSM_SOURCEABLE_FACTORS, FactorPrior, WayPrior, encode_prior_line  # type: ignore

try:
  import zstandard as zstd
except ImportError:  # pragma: no cover
  zstd = None

MAP_FORMAT = "route-learning-map-v2"
MAP_FORMAT_V1 = "route-learning-map-v1"
SEEDSET_FORMAT = "route-learning-seedset-v1"
FIELDS = ["id", "hw", "oneway", "len", "f", "ed", "x", "orig", "attrs", "coords"]
F = {name: i for i, name in enumerate(FIELDS)}
FACTORS = list(OSM_SOURCEABLE_FACTORS)
BACKUP_DIR = ".orig"   # first-save copy of each untouched bundle
# av_route.AV_FACTOR_WEIGHTS for the factors a seed can carry.  The editor's
# "overall" colour and the car's route score use the same formula:
# sum(w * conf * score) / sum(w * conf) over the factors present.
FACTOR_WEIGHTS = {"road_layout": 0.22, "lane_markings": 0.20, "traffic_control": 0.15,
                  "maneuver_simplicity": 0.12, "lane_change_simplicity": 0.10}

_V1_FIELDS = ["id", "hw", "oneway", "len", "rl", "rlc", "lm", "lmc", "ed", "x", "orig", "coords"]


class MapError(ValueError):
  pass


def bundle_stem(path: str | os.PathLike) -> str:
  name = pathlib.Path(path).name
  for suffix in (".jsonl.zst", ".jsonl", ".map.json"):
    if name.endswith(suffix):
      return name[: -len(suffix)]
  return pathlib.Path(name).stem


def map_path_for(bundle_path: str | os.PathLike) -> pathlib.Path:
  p = pathlib.Path(bundle_path)
  return p.with_name(bundle_stem(p) + ".map.json")


def way_row(way_id: int, highway: str, oneway: bool, length_m: int,
            factors: dict[str, FactorPrior], coords, attrs: dict | None = None) -> list:
  f = [[factors[n].score, factors[n].confidence] if n in factors else None for n in FACTORS]
  return [way_id, highway, 1 if oneway else 0, length_m, f, 0, 0, None, attrs or {}, list(coords)]


def build_map_doc(bundle_name: str, header: dict, rows: list[list], county: str | None) -> dict:
  return {"format": MAP_FORMAT, "bundle": bundle_name, "county": county, "factors": FACTORS,
          "weights": FACTOR_WEIGHTS, "header": header, "fields": FIELDS, "ways": rows}


def overall_score(f: list, factors: list[str] = FACTORS) -> float | None:
  """Confidence-weighted mean over present factors (the av_route formula)."""
  num = den = 0.0
  for name, sc in zip(factors, f):
    if sc is None:
      continue
    w = FACTOR_WEIGHTS.get(name, 0.0) * sc[1] / 100.0
    num += w * sc[0]
    den += w
  return num / den if den > 0 else None


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
  tmp = path.with_name(path.name + ".tmp")
  with open(tmp, "wb") as f:
    f.write(data)
  os.replace(tmp, path)


def write_map(path: str | os.PathLike, doc: dict) -> None:
  _atomic_write_bytes(pathlib.Path(path), json.dumps(doc, separators=(",", ":")).encode("utf-8"))


def _upgrade_v1(doc: dict) -> dict:
  v = {n: i for i, n in enumerate(_V1_FIELDS)}
  rows = []
  for r in doc["ways"]:
    f = [[r[v["rl"]], r[v["rlc"]]], [r[v["lm"]], r[v["lmc"]]]] + [None] * (len(FACTORS) - 2)
    orig = r[v["orig"]]
    orig_f = ([[orig[0], orig[1]], [orig[2], orig[3]]] + [None] * (len(FACTORS) - 2)) if orig else None
    rows.append([r[v["id"]], r[v["hw"]], r[v["oneway"]], r[v["len"]], f, r[v["ed"]], r[v["x"]],
                 orig_f, {}, r[v["coords"]]])
  return build_map_doc(doc["bundle"], doc.get("header", {}), rows, doc.get("county"))


def load_map(path: str | os.PathLike) -> dict:
  doc = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
  if isinstance(doc, dict) and doc.get("format") == MAP_FORMAT_V1 and doc.get("fields") == _V1_FIELDS:
    return _upgrade_v1(doc)
  if not isinstance(doc, dict) or doc.get("format") != MAP_FORMAT or doc.get("fields") != FIELDS:
    raise MapError(f"{path}: not a {MAP_FORMAT} file")
  if doc.get("factors") != FACTORS:     # written by an older/newer seeder: realign columns
    idx = [doc["factors"].index(n) if n in doc["factors"] else None for n in FACTORS]
    for r in doc["ways"]:
      for k in ("f", "orig"):
        if r[F[k]] is not None:
          r[F[k]] = [r[F[k]][i] if i is not None else None for i in idx]
    doc["factors"] = FACTORS
  doc["weights"] = FACTOR_WEIGHTS
  return doc


def priors_from_row(row: list) -> list[WayPrior]:
  factors = {n: FactorPrior(int(sc[0]), int(sc[1])) for n, sc in zip(FACTORS, row[F["f"]]) if sc is not None}
  directions = (0,) if row[F["oneway"]] else (0, 1)
  return [WayPrior(row[F["id"]], d, row[F["hw"]], row[F["len"]], factors) for d in directions]


def encode_bundle(header: dict, rows: list[list]) -> tuple[bytes, int]:
  """Bundle bytes (uncompressed JSONL) for the non-excluded rows."""
  lines = []
  for row in rows:
    if not row[F["x"]]:
      lines.extend(encode_prior_line(p) for p in priors_from_row(row))
  header = {**header, "record_count": len(lines)}
  head = json.dumps(header, separators=(",", ":"), sort_keys=True).encode() + b"\n"
  return head + b"".join(lines), len(lines)


def write_bundle_bytes(path: pathlib.Path, raw: bytes) -> None:
  if path.name.endswith(".zst"):
    if zstd is None:
      raise MapError("zstandard is required to write .zst bundles")
    raw = zstd.ZstdCompressor(level=10).compress(raw)
  _atomic_write_bytes(path, raw)


def read_bundle(path: str | os.PathLike) -> tuple[dict, list[dict]]:
  data = pathlib.Path(path).read_bytes()
  if str(path).endswith(".zst"):
    data = zstd.ZstdDecompressor().stream_reader(data).read()  # type: ignore[union-attr]
  lines = data.decode("utf-8").splitlines()
  return json.loads(lines[0]), [json.loads(x) for x in lines[1:] if x.strip()]


def _u7(value: Any, what: str) -> int:
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    raise MapError(f"{what} must be a number")
  v = int(round(value))
  if not 0 <= v <= 100:
    raise MapError(f"{what} must be 0..100")
  return v


def apply_edits(doc: dict, edits: dict) -> int:
  """Apply ``{way_id: {"set": {factor: [score, conf] | null}, "x": bool, "reset": true}}``.

  ``set`` to null removes a factor (no evidence).  ``reset`` restores the
  seeder's values first.  Returns how many ways changed; raises MapError
  (and changes nothing) on any invalid edit.
  """
  by_id = {row[F["id"]]: row for row in doc["ways"]}
  staged: list[tuple[list, dict]] = []
  for key, edit in edits.items():
    try:
      wid = int(key)
    except (TypeError, ValueError):
      raise MapError(f"bad way id {key!r}") from None
    row = by_id.get(wid)
    if row is None:
      raise MapError(f"way {wid} is not in this map")
    if not isinstance(edit, dict):
      raise MapError(f"edit for way {wid} must be an object")
    clean: dict[str, Any] = {"reset": bool(edit.get("reset"))}
    sets = edit.get("set") or {}
    if not isinstance(sets, dict):
      raise MapError(f"way {wid}: 'set' must be an object")
    clean["set"] = {}
    for name, sc in sets.items():
      if name not in FACTORS:
        raise MapError(f"way {wid}: unknown factor {name!r}")
      if sc is None:
        clean["set"][name] = None
      elif isinstance(sc, (list, tuple)) and len(sc) == 2:
        clean["set"][name] = [_u7(sc[0], f"way {wid} {name} score"), _u7(sc[1], f"way {wid} {name} confidence")]
      else:
        raise MapError(f"way {wid} {name}: expected [score, confidence] or null")
    if "x" in edit:
      clean["x"] = 1 if edit["x"] else 0
    staged.append((row, clean))

  changed = 0
  for row, clean in staged:
    before = json.dumps([row[F["f"]], row[F["x"]]])
    if clean["reset"]:
      if row[F["orig"]] is not None:
        row[F["f"]] = [list(sc) if sc else None for sc in row[F["orig"]]]
      row[F["orig"]] = None
      row[F["x"]] = 0
    if clean["set"]:
      if row[F["orig"]] is None:
        row[F["orig"]] = [list(sc) if sc else None for sc in row[F["f"]]]
      for name, sc in clean["set"].items():
        row[F["f"]][FACTORS.index(name)] = sc
    if "x" in clean:
      row[F["x"]] = clean["x"]
    if row[F["orig"]] is not None and row[F["orig"]] == row[F["f"]]:
      row[F["orig"]] = None
    row[F["ed"]] = 1 if (row[F["orig"]] is not None or row[F["x"]]) else 0
    if json.dumps([row[F["f"]], row[F["x"]]]) != before:
      changed += 1
  return changed


def save_edits(map_path: str | os.PathLike, edits: dict) -> dict:
  """Apply edits to a sidecar and regenerate its bundle.  Returns a summary."""
  map_path = pathlib.Path(map_path)
  doc = load_map(map_path)
  changed = apply_edits(doc, edits)
  bundle = map_path.with_name(doc["bundle"])
  if bundle.exists():
    # Hidden subfolder: tools that glob *.jsonl.zst must not load it twice.
    backup = bundle.parent / BACKUP_DIR / bundle.name
    if not backup.exists():
      backup.parent.mkdir(exist_ok=True)
      shutil.copy2(bundle, backup)
  header = {**doc["header"], "edited_unix": int(time.time())}
  raw, records = encode_bundle(header, doc["ways"])
  doc["header"] = {**header, "record_count": records}
  write_map(map_path, doc)
  write_bundle_bytes(bundle, raw)
  return {"changed": changed, "records": records,
          "edited": sum(1 for r in doc["ways"] if r[F["ed"]]),
          "excluded": sum(1 for r in doc["ways"] if r[F["x"]])}


def write_seedset_index(folder: str | os.PathLike, entries: list[dict], **meta) -> pathlib.Path:
  path = pathlib.Path(folder) / "index.json"
  doc = {"format": SEEDSET_FORMAT, "created_unix": int(time.time()), **meta, "counties": entries}
  _atomic_write_bytes(path, json.dumps(doc, indent=1).encode("utf-8"))
  return path
