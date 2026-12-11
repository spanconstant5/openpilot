"""OSM seeder GUI — tkinter, bundles into a standalone .exe.

Two data sources:
  * Geofabrik extract (default): streams a regional .osm.pbf (cached,
    resumable) and parses it on all cores WHILE it downloads.  The bar is
    elapsed/(elapsed+ETA) against the real bottleneck, so it moves
    linearly; every parsed road is painted onto the map as it lands.
  * Overpass live API: the original chunked query path, for small areas.

Basemap tiles come from tile.openstreetmap.org with a documented
User-Agent, disk-cached, viewport-bounded; attribution is drawn on the
canvas as OSM's tile policy requires.

Launch modes:
  * Double-click (or ``osm_seed.exe``): opens the GUI.
  * ``osm_seed.exe --headless --center LON,LAT --radius-km N --out PATH``:
    identical behaviour to the plain CLI.  PATH without a ``.jsonl[.zst]``
    extension is a folder: one bundle per county.
  * ``osm_seed.exe --map [FOLDER]``: just the map editor (legend, colour by
    score, click a road to edit it; saving rewrites that county's bundle).

Network: download.geofabrik.de, overpass-api.de (Overpass mode only),
tile.openstreetmap.org.  No account, no telemetry.
"""
from __future__ import annotations

import array
import base64
import concurrent.futures
import math
import os
import pathlib
import queue
import sys
import threading
import time
import tkinter as tk
import urllib.request
from tkinter import filedialog, ttk
from typing import Any


SQ_KM_PER_SQ_MI = 2.58999

try:
  from openpilot.selfdrive.navigation.route_learning.osm_seed import (
    ChunkResult, IncrementalSeedWriter, main as cli_main, seed_iter,
  )
  from openpilot.selfdrive.navigation.route_learning import osm_extract, map_server
except ImportError:
  HERE = os.path.dirname(os.path.abspath(__file__))
  sys.path.insert(0, HERE)
  sys.path.insert(0, os.path.dirname(HERE))
  from osm_seed import (  # type: ignore
    ChunkResult, IncrementalSeedWriter, main as cli_main, seed_iter,
  )
  import osm_extract  # type: ignore
  import map_server  # type: ignore

# Road overlay: 2-px cells painted into a transparent PhotoImage, coloured
# by road class rank (osm_extract.HIGHWAY_RANK); higher rank wins a cell.
ROAD_CELL_PX = 2
ROAD_COLORS = {3: "#ff9f1c", 2: "#ffd166", 1: "#8fe088", 0: "#5ac8fa"}
RASTER_BUDGET_S = 0.025      # GUI-thread time per tick spent painting roads


# ---- styling ---------------------------------------------------------------
BG = "#0b0f14"
PANEL = "#141b22"
INK = "#e6edf3"
MUTED = "#6b7785"
ACCENT = "#5ac8fa"
GUIDE = "#e040fb"   # radius rings + seed marker (distinct from road colours)
GRID = "#1e2a36"
# Overlay colours drawn on top of the OSM basemap.  Stipple is applied
# separately so the tiles remain visible through the shading.
DENSITY_STOPS = [
  (0, "#304050"),     # unmapped-looking grey
  (5, "#1e88c7"),     # dim cyan
  (25, "#2bb3e0"),    # brighter cyan
  (100, "#8fe088"),   # green — healthy density
  (300, "#ffd166"),   # amber — city-level dense
]

# OSM tile endpoint.  Standard tile.openstreetmap.org has a published
# usage policy: valid User-Agent, in-process caching (we do this), no
# bulk downloading (we're viewport-bounded).  Attribution is drawn on
# the canvas below.
TILE_URL_TEMPLATE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
TILE_USER_AGENT = "openpilot-route-learning/1.0 (+https://github.com/spanconstant5/openpilot)"
TILE_SIZE_PX = 256
TILE_FETCH_TIMEOUT = 15.0
MIN_ZOOM, MAX_ZOOM = 6, 16
MAX_TILES_PER_VIEW = 48      # hard cap on tile requests per redraw
TILE_FETCH_CONCURRENCY = 4   # OSM fair-use: keep this conservative


def _tile_cache_root() -> pathlib.Path:
  """Platform-appropriate persistent tile cache location."""
  if sys.platform == "win32":
    base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home())
    return pathlib.Path(base) / "osm_seed" / "tiles"
  if sys.platform == "darwin":
    return pathlib.Path.home() / "Library" / "Caches" / "osm_seed" / "tiles"
  return pathlib.Path.home() / ".cache" / "osm_seed" / "tiles"


TILE_CACHE_ROOT = _tile_cache_root()


# ---- OSM tile helpers ------------------------------------------------------
MERC_M_PER_PX_Z0 = 156543.03392   # Web-Mercator metres/pixel at z0, equator


def _merc_px(lon: float, lat: float, zoom: int) -> tuple[float, float]:
  """Global Web-Mercator pixel coordinates at ``zoom`` (256-px tiles)."""
  n = TILE_SIZE_PX * (1 << zoom)
  x = (lon + 180.0) / 360.0 * n
  y = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
  return x, y


def _choose_zoom(radius_km: float, canvas_w: int, canvas_h: int, lat: float) -> int:
  """Largest zoom at which the whole radius circle (plus margin) fits."""
  mpp0 = MERC_M_PER_PX_Z0 * math.cos(math.radians(lat))
  fit = max(1, min(canvas_w, canvas_h)) * mpp0 / (2.3 * radius_km * 1000.0)
  z = int(math.floor(math.log2(max(fit, 1e-9))))
  return max(MIN_ZOOM, min(MAX_ZOOM, z))


class TileCache:
  """Thread-safe in-process PNG cache keyed by (z, x, y).

  Returns a ``tk.PhotoImage`` built from the fetched bytes via a base64
  wrapper (standard PhotoImage trick that keeps stdlib-only).  We decode
  the base64 output to ASCII because some Tk builds silently reject
  bytes for the ``data=`` argument.
  """
  def __init__(self):
    self._lock = threading.Lock()
    self._bytes: dict[tuple[int, int, int], bytes] = {}
    self._images: dict[tuple[int, int, int], tk.PhotoImage] = {}
    self._failed: set[tuple[int, int, int]] = set()

  def has_bytes(self, key: tuple[int, int, int]) -> bool:
    with self._lock:
      return key in self._bytes or key in self._failed

  def store_bytes(self, key: tuple[int, int, int], data: bytes | None) -> None:
    with self._lock:
      if data is None:
        self._failed.add(key)
      else:
        self._bytes[key] = data

  def failure_count(self) -> int:
    with self._lock:
      return len(self._failed)

  def photoimage(self, key: tuple[int, int, int]) -> tk.PhotoImage | None:
    """Must be called on the Tk main thread — PhotoImage touches Tcl."""
    with self._lock:
      img = self._images.get(key)
      data = self._bytes.get(key)
    if img is not None:
      return img
    if data is None:
      return None
    try:
      img = tk.PhotoImage(data=base64.b64encode(data).decode("ascii"))
    except tk.TclError:
      with self._lock:
        self._failed.add(key)
      return None
    with self._lock:
      self._images[key] = img
    return img


def _disk_cache_path(z: int, x: int, y: int) -> pathlib.Path:
  return TILE_CACHE_ROOT / str(z) / str(x) / f"{y}.png"


def _load_tile_from_disk(z: int, x: int, y: int) -> bytes | None:
  p = _disk_cache_path(z, x, y)
  if p.exists() and p.stat().st_size > 0:
    try:
      return p.read_bytes()
    except OSError:
      return None
  return None


def _save_tile_to_disk(z: int, x: int, y: int, data: bytes) -> None:
  p = _disk_cache_path(z, x, y)
  try:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".png.part")
    tmp.write_bytes(data)
    os.replace(tmp, p)
  except OSError:
    pass  # cache is best-effort


def _fetch_tile(z: int, x: int, y: int) -> tuple[bytes | None, str | None]:
  """Disk cache → HTTP.  Returns (data, error_message)."""
  cached = _load_tile_from_disk(z, x, y)
  if cached is not None:
    return cached, None
  url = TILE_URL_TEMPLATE.format(z=z, x=x, y=y)
  req = urllib.request.Request(url, headers={"User-Agent": TILE_USER_AGENT,
                                               "Accept": "image/png"})
  try:
    with urllib.request.urlopen(req, timeout=TILE_FETCH_TIMEOUT) as resp:
      if resp.status != 200:
        return None, f"HTTP {resp.status}"
      data = resp.read()
  except urllib.error.HTTPError as exc:
    return None, f"HTTP {exc.code}"
  except urllib.error.URLError as exc:
    return None, f"URL error: {exc.reason}"
  except Exception as exc:
    return None, f"{type(exc).__name__}: {exc}"
  _save_tile_to_disk(z, x, y, data)
  return data, None


def _density_color(ways: int) -> str:
  for i in range(len(DENSITY_STOPS) - 1):
    n0, c0 = DENSITY_STOPS[i]
    n1, c1 = DENSITY_STOPS[i + 1]
    if ways <= n1:
      t = 0.0 if n1 == n0 else (ways - n0) / (n1 - n0)
      r0, g0, b0 = int(c0[1:3], 16), int(c0[3:5], 16), int(c0[5:7], 16)
      r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
      return "#%02x%02x%02x" % (int(r0 + (r1 - r0) * t),
                                int(g0 + (g1 - g0) * t),
                                int(b0 + (b1 - b0) * t))
  return DENSITY_STOPS[-1][1]


class SeedApp(tk.Tk):
  def __init__(self):
    super().__init__()
    self.title("OSM Route Seeder")
    self.configure(bg=BG)
    self.geometry("1060x760")

    self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
    self._worker: threading.Thread | None = None
    self._tile_pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=TILE_FETCH_CONCURRENCY, thread_name_prefix="tile")
    self._stop_flag = threading.Event()
    self._editor = None          # map_server.EditorServer, started on first use
    self._split = True
    self._chunks_drawn: list[tuple[float, float, float, float, int]] = []
    self._center: tuple[float, float] | None = None
    self._radius_km: float = 0.0
    self._tile_cache = TileCache()
    self._current_zoom: int = 10
    # Track tile keys we've asked the pool for so we don't duplicate.
    self._requested_tiles: set[tuple[int, int, int]] = set()

    # Live metrics accumulators.  Reset at _start().
    self._run_start_ts: float | None = None
    self._area_mapped_sq_km: float = 0.0
    self._chunks_done: int = 0
    self._chunks_total: int = 0
    self._ways_total: int = 0
    self._priors_total: int = 0
    self._tiles_loaded: int = 0
    self._tiles_needed: int = 0
    self._last_chunk_s: float = 0.0

    # Extract-mode state.
    self._mode: str = "extract"
    self._stats: dict | None = None
    self._draw_ways: list[tuple[int, array.array]] = []
    self._raster_idx: int = 0
    self._overlay: tk.PhotoImage | None = None
    self._overlay_key: tuple | None = None
    self._overlay_cells: dict[tuple[int, int], int] = {}

    # Tk StringVars for the metrics grid — set in _build_ui.
    self._metric_vars: dict[str, tk.StringVar] = {}

    # Shut the pool down cleanly on window close so no daemon threads leak.
    self.protocol("WM_DELETE_WINDOW", self._on_close)

    self._run_end_ts: float | None = None
    self._build_ui()
    self.after(60, self._pump_events)
    self.after(250, self._metrics_tick)

  def _on_close(self):
    self._stop_flag.set()
    try:
      self._tile_pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
      pass
    self.destroy()

  # ---- UI construction ----------------------------------------------------
  def _build_ui(self):
    style = ttk.Style(self)
    try:
      style.theme_use("clam")
    except tk.TclError:
      pass
    style.configure("TLabel", background=BG, foreground=INK)
    style.configure("Muted.TLabel", background=BG, foreground=MUTED)
    style.configure("TButton", background=PANEL, foreground=INK, borderwidth=0,
                    focusthickness=0, padding=6)
    style.configure("Accent.TButton", background=ACCENT, foreground="#0b0f14",
                    borderwidth=0, padding=6)
    style.configure("TEntry", fieldbackground=PANEL, foreground=INK,
                    insertcolor=INK, borderwidth=0)
    style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL,
                    bordercolor=PANEL, lightcolor=ACCENT, darkcolor=ACCENT, thickness=14)

    # Left panel: form + log
    form = tk.Frame(self, bg=BG, padx=16, pady=16)
    form.pack(side="left", fill="y")

    ttk.Label(form, text="OSM Route Seeder", font=("Segoe UI", 14, "bold")).pack(anchor="w")
    ttk.Label(form, text="Layer 1 of the route-learning stack.",
              style="Muted.TLabel").pack(anchor="w", pady=(0, 16))

    self.center_var = tk.StringVar(value="-87.6500,41.8800")
    self.radius_var = tk.StringVar(value="15")
    self.out_var = tk.StringVar(value=str(map_server.default_root()))
    self.split_var = tk.BooleanVar(value=True)

    for label, var in (("Center (lon,lat)", self.center_var),
                       ("Radius (km)", self.radius_var)):
      ttk.Label(form, text=label).pack(anchor="w", pady=(4, 2))
      ttk.Entry(form, textvariable=var, width=36).pack(anchor="w")
    self.out_label = ttk.Label(form, text="Output folder")
    self.out_label.pack(anchor="w", pady=(4, 2))
    ttk.Entry(form, textvariable=self.out_var, width=36).pack(anchor="w")

    style.configure("TCheckbutton", background=BG, foreground=INK)
    style.map("TCheckbutton", background=[("active", BG)])
    out_row = tk.Frame(form, bg=BG)
    out_row.pack(anchor="w", pady=4, fill="x")
    ttk.Button(out_row, text="Browse…", command=self._pick_output).pack(side="left")
    ttk.Checkbutton(out_row, text="Split by county", variable=self.split_var,
                    command=self._on_split_toggle).pack(side="left", padx=(10, 0))
    ttk.Label(form, text="Each run gets its own subfolder: <County>.jsonl.zst + .map.json",
              style="Muted.TLabel", font=("Segoe UI", 8)).pack(anchor="w")

    style.configure("TRadiobutton", background=BG, foreground=INK)
    style.map("TRadiobutton", background=[("active", BG)])
    ttk.Label(form, text="Data source").pack(anchor="w", pady=(8, 2))
    self.source_var = tk.StringVar(value="extract")
    for value, text in (("extract", "Geofabrik extract — fast, local (recommended)"),
                        ("overpass", "Overpass live API — small areas only")):
      ttk.Radiobutton(form, text=text, value=value,
                      variable=self.source_var).pack(anchor="w")

    btn_row = tk.Frame(form, bg=BG)
    btn_row.pack(anchor="w", pady=(12, 6))
    self.start_btn = ttk.Button(btn_row, text="Start", style="Accent.TButton",
                                 command=self._start)
    self.start_btn.pack(side="left", padx=(0, 6))
    self.cancel_btn = ttk.Button(btn_row, text="Cancel", command=self._cancel,
                                  state="disabled")
    self.cancel_btn.pack(side="left")
    self.map_btn = ttk.Button(btn_row, text="Open map editor", command=self._open_map_editor)
    self.map_btn.pack(side="left", padx=(6, 0))

    self.status_var = tk.StringVar(value="Ready.")
    ttk.Label(form, textvariable=self.status_var, style="Muted.TLabel",
              wraplength=320).pack(anchor="w", pady=(16, 4))

    self.progress = ttk.Progressbar(form, orient="horizontal", mode="determinate",
                                     length=320)
    self.progress.pack(anchor="w")

    # Live metrics grid.  Headline: area mapped in sq mi.
    style.configure("Headline.TLabel", background=BG, foreground=INK,
                    font=("Segoe UI", 20, "bold"))
    style.configure("HeadlineUnit.TLabel", background=BG, foreground=MUTED,
                    font=("Segoe UI", 11))

    headline_row = tk.Frame(form, bg=BG)
    headline_row.pack(anchor="w", pady=(16, 0))
    self._metric_vars["area"] = tk.StringVar(value="0.0")
    ttk.Label(headline_row, textvariable=self._metric_vars["area"],
              style="Headline.TLabel").pack(side="left")
    ttk.Label(headline_row, text=" sq mi mapped",
              style="HeadlineUnit.TLabel").pack(side="left", padx=(6, 0))
    self._metric_vars["area_sub"] = tk.StringVar(value="")
    ttk.Label(form, textvariable=self._metric_vars["area_sub"],
              style="Muted.TLabel").pack(anchor="w")

    metrics = tk.Frame(form, bg=BG)
    metrics.pack(anchor="w", pady=(6, 0), fill="x")
    rows = (
      ("phase",    "Phase"),
      ("download", "Download"),
      ("parse",    "Parse"),
      ("elements", "OSM elements"),
      ("ways",     "Roads in radius"),
      ("priors",   "Priors"),
      ("rate",     "Throughput"),
      ("eta",      "ETA"),
      ("elapsed",  "Elapsed"),
      ("tiles",    "Basemap tiles"),
    )
    for i, (key, label) in enumerate(rows):
      var = tk.StringVar(value="—")
      self._metric_vars[key] = var
      ttk.Label(metrics, text=label, style="Muted.TLabel",
                font=("Segoe UI", 9)).grid(row=i, column=0, sticky="w", padx=(0, 10))
      ttk.Label(metrics, textvariable=var, font=("Consolas", 10)).grid(
        row=i, column=1, sticky="w")

    self.log = tk.Text(form, height=8, width=48, bg=PANEL, fg=INK,
                       insertbackground=INK, borderwidth=0, relief="flat",
                       font=("Consolas", 9))
    self.log.pack(anchor="w", pady=(14, 0))

    # Right panel: canvas
    canvas_wrap = tk.Frame(self, bg=BG, padx=0, pady=0)
    canvas_wrap.pack(side="right", fill="both", expand=True)
    self.canvas = tk.Canvas(canvas_wrap, bg=BG, highlightthickness=0)
    self.canvas.pack(fill="both", expand=True)
    self.canvas.bind("<Configure>", lambda _e: self._redraw())

  # ---- behaviour ----------------------------------------------------------
  def _pick_output(self):
    if self.split_var.get():
      path = filedialog.askdirectory(initialdir=self.out_var.get() or None, mustexist=False,
                                     title="Folder for seed sets")
    else:
      path = filedialog.asksaveasfilename(
        defaultextension=".jsonl.zst",
        initialfile="route-learning-seed.jsonl.zst",
        filetypes=[("Zstd JSONL", "*.jsonl.zst"), ("JSONL", "*.jsonl"),
                   ("All files", "*.*")],
      )
    if path:
      self.out_var.set(os.path.normpath(path))

  def _on_split_toggle(self):
    out = self.out_var.get().strip()
    if self.split_var.get():
      self.out_label.configure(text="Output folder")
      if out and not osm_extract.is_folder_output(out):
        self.out_var.set(os.path.dirname(out))
    else:
      self.out_label.configure(text="Output file")
      if out and osm_extract.is_folder_output(out):
        self.out_var.set(os.path.join(out, "route-learning-seed.jsonl.zst"))

  @staticmethod
  def _run_tag(lon: float, lat: float, radius: float) -> str:
    return (f"{abs(lat):.4f}{'N' if lat >= 0 else 'S'}_{abs(lon):.4f}{'E' if lon >= 0 else 'W'}"
            f"_{radius:g}km")

  def _editor_root(self) -> str:
    out = self.out_var.get().strip() or str(map_server.default_root())
    return out if osm_extract.is_folder_output(out) else os.path.dirname(out)

  def _open_map_editor(self, root: str | None = None):
    root = root or self._editor_root()
    try:
      if self._editor is None:
        self._editor = map_server.EditorServer(root).start()
      else:
        self._editor.root = pathlib.Path(root).expanduser().resolve()
      map_server.open_window(self._editor.url)
      self._log(f"map editor: {self._editor.root}")
    except Exception as exc:
      self._log(f"map editor failed: {type(exc).__name__}: {exc}")

  def _start(self):
    try:
      lon, lat = (float(x) for x in self.center_var.get().split(","))
      radius = float(self.radius_var.get())
      out = self.out_var.get().strip()
      if not out:
        raise ValueError("output path required")
      if not (-85 <= lat <= 85) or not (-180 <= lon <= 180):
        hint = (" — looks like lat,lon; this field is lon,lat "
                "(Chicago is -87.65,41.88)") if -85 <= lon <= 85 else ""
        raise ValueError(f"center {lon},{lat} out of range{hint}")
      if not 0 < radius <= 300:
        raise ValueError("radius must be between 0 and 300 km")
    except ValueError as exc:
      self._log(f"invalid input: {exc}")
      self.status_var.set("Fix the input — see log.")
      return

    self._mode = self.source_var.get()
    split = self.split_var.get() and self._mode == "extract"
    tag = self._run_tag(lon, lat, radius)
    if self.split_var.get() and osm_extract.is_folder_output(out):
      out = os.path.join(out, tag)               # one subfolder per run
      if self._mode != "extract":                # Overpass has no geometry/counties
        out += ".jsonl.zst"
        self._log("Overpass source: one bundle, no county split or map sidecar")
    elif not self.split_var.get() and osm_extract.is_folder_output(out):
      out = os.path.join(out, tag + ".jsonl.zst")
    self._split = split
    self._center = (lon, lat)
    self._radius_km = radius
    self._chunks_drawn.clear()
    self._requested_tiles.clear()
    self._stats = None
    self._draw_ways = []
    self._raster_idx = 0
    self._overlay = None
    self._overlay_key = None
    self._overlay_cells = {}
    self.progress["value"] = 0
    self.log.delete("1.0", "end")
    self.start_btn.configure(state="disabled")
    self.cancel_btn.configure(state="normal")
    self._stop_flag.clear()

    # Reset metrics.
    self._run_start_ts = time.time()
    self._run_end_ts = None
    self._area_mapped_sq_km = 0.0
    self._chunks_done = 0
    self._chunks_total = 0
    self._ways_total = 0
    self._priors_total = 0
    self._tiles_loaded = 0
    self._last_chunk_s = 0.0

    # Kick off the basemap tile fetcher so the view fills in while Overpass
    # runs.  Both workers share the same event queue.
    self._kick_tile_worker()
    self._tiles_needed = len(self._requested_tiles)
    self._redraw()
    self._refresh_metrics()

    # One-shot reachability probe.  If the OSM tile server is refusing us
    # (firewall, blocked User-Agent, TLS issue) the user sees it in the
    # log within a few seconds instead of waiting for the whole fetch
    # queue to time out.
    def _probe():
      t0 = time.time()
      data, err = _fetch_tile(1, 0, 0)
      dt = time.time() - t0
      if err is not None:
        self._events.put(("log", f"connectivity probe FAILED in {dt:.1f}s: {err}"))
      elif data is None:
        self._events.put(("log", f"connectivity probe returned no data in {dt:.1f}s"))
      else:
        self._events.put(("log",
                          f"connectivity probe OK ({len(data)} bytes in {dt:.2f}s)"))
    threading.Thread(target=_probe, daemon=True).start()

    target = self._worker_extract if self._mode == "extract" else self._worker_main
    self._worker = threading.Thread(target=target, args=((lon, lat), radius, out),
                                    daemon=True)
    self._worker.start()
    self.status_var.set("Planning…" if self._mode == "extract"
                        else "Fetching basemap + querying Overpass…")

  def _cancel(self):
    self._stop_flag.set()
    self.status_var.set("Cancelling…" if self._mode == "extract"
                        else "Cancelling after current chunk…")

  def _worker_extract(self, center, radius_km, out_path):
    def emit(kind, payload):
      self._events.put((kind, payload))
    try:
      n = osm_extract.run(center, radius_km, out_path, emit=emit, stop=self._stop_flag,
                          split_counties=self._split)
      self._events.put(("done", (out_path, n)))
    except osm_extract.Cancelled:
      self._events.put(("log", "cancelled — downloaded bytes are kept; "
                               "Start again to resume the download"))
      self._events.put(("cancelled", None))
    except Exception as exc:  # pragma: no cover
      self._events.put(("error", f"{type(exc).__name__}: {exc}"))

  def _worker_main(self, center, radius_km, out_path):
    try:
      max_area = 200.0
      skip = IncrementalSeedWriter.load_resume(out_path, center, radius_km, max_area)
      if skip:
        self._events.put(("log",
                          f"resuming — {len(skip)} chunks already on disk"))
      self._events.put(("overpass_start",
                         f"Overpass: querying {radius_km:.0f}km around "
                         f"{center[0]:.3f},{center[1]:.3f}…"))
      writer = IncrementalSeedWriter(out_path, center, radius_km, max_area,
                                     resume_bboxes=skip)
      if not writer.completed_bboxes:
        skip = set()   # no usable .part → refetch everything
      it = seed_iter(center, radius_km, max_bbox_area=max_area, skip_bboxes=skip)
      last_result = None
      while True:
        try:
          ev = next(it)
        except StopIteration as stop:
          last_result = stop.value
          break
        if not ev.skipped:
          # Flush THIS chunk's records before we tell the UI about it —
          # that way the UI's counter never leads the on-disk state.
          writer.record_chunk(ev.bbox, ev.priors)
        self._events.put(("chunk", ev))
        if self._stop_flag.is_set():
          self._events.put(("log",
                            f"cancelled — {writer.record_count} priors kept "
                            f"in {writer.part_path}"))
          self._events.put(("cancelled", None))
          return
      self._events.put(("writing", out_path))
      header_dict, _ = last_result
      header_dict = {**header_dict, "record_count": writer.record_count}
      writer.finalize(header_dict)
      self._events.put(("done", (out_path, writer.record_count)))
    except Exception as exc:  # pragma: no cover
      self._events.put(("error", repr(exc)))

  def _pump_events(self):
    tile_arrived = False
    try:
      while True:
        kind, payload = self._events.get_nowait()
        if kind == "chunk":
          self._on_chunk(payload)
        elif kind == "stats":
          self._stats = payload
          self.progress["value"] = 100.0 * payload["frac"]
          if payload["phase"] != "done":
            self.status_var.set(f"{payload['label']}  {payload['frac'] * 100:.1f}%")
        elif kind == "ways":
          for rank, flat in payload:
            self._draw_ways.append((rank, array.array("f", flat)))
        elif kind == "tile":
          tile_arrived = True  # batch redraws so N tile events = 1 paint
          self._tiles_loaded += 1
        elif kind == "tile_err":
          key, err = payload
          # only log the first few to avoid flooding
          if self._tile_cache.failure_count() <= 3:
            z, x, y = key
            self._log(f"tile z{z}/{x}/{y} failed: {err}")
        elif kind == "log":
          self._log(payload)
        elif kind == "overpass_start":
          self._log(f"querying overpass: {payload}")
          self.status_var.set(payload)
        elif kind == "writing":
          self.status_var.set(f"Writing {os.path.basename(payload)}…")
        elif kind == "done":
          out_path, n = payload
          self.status_var.set(f"Done — {n:,} priors → {out_path}")
          self._log(f"done: {n:,} priors written to {out_path}")
          if self._mode == "extract":
            self._log("click 'Open map editor' to review / edit the scores")
          self.progress["value"] = 100
          self._run_end_ts = time.time()
          self.start_btn.configure(state="normal")
          self.cancel_btn.configure(state="disabled")
        elif kind == "cancelled":
          self.status_var.set("Cancelled.")
          self._run_end_ts = time.time()
          self.start_btn.configure(state="normal")
          self.cancel_btn.configure(state="disabled")
        elif kind == "error":
          self._log(f"error: {payload}")
          self.status_var.set("Failed — see log.")
          self._run_end_ts = time.time()
          self.start_btn.configure(state="normal")
          self.cancel_btn.configure(state="disabled")
    except queue.Empty:
      pass
    if tile_arrived:
      self._redraw()
    self._raster_some(RASTER_BUDGET_S)
    self.after(50, self._pump_events)

  def _on_chunk(self, ev: ChunkResult):
    self.progress["value"] = 100.0 * ev.index / ev.total
    self.status_var.set(
      f"Chunk {ev.index}/{ev.total} — {ev.ways_in_chunk} new ways "
      f"in {ev.elapsed_s:.1f}s"
    )
    self._log(f"[{ev.index:>3}/{ev.total}] "
              f"{ev.bbox.area_sq_km():>5.0f} sq km  "
              f"ways +{ev.ways_in_chunk:<4}  priors +{ev.priors_generated:<4}  "
              f"{ev.elapsed_s:>4.1f}s")
    self._chunks_drawn.append((ev.bbox.south, ev.bbox.west, ev.bbox.north,
                                ev.bbox.east, ev.ways_in_chunk))
    # Metrics accumulation.
    self._chunks_total = ev.total
    self._chunks_done = ev.index
    self._area_mapped_sq_km += ev.bbox.area_sq_km()
    self._ways_total += ev.ways_in_chunk
    self._priors_total += ev.priors_generated
    self._last_chunk_s = ev.elapsed_s
    self._redraw()
    self._refresh_metrics()

  # ---- metrics display ---------------------------------------------------
  @staticmethod
  def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
      return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60:
      return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"

  @staticmethod
  def _fmt_steps(steps, kind: str) -> str:
    sel = [s for s in steps if s[0] == kind]
    if not sel:
      return "cached" if kind == "dl" else "—"
    done = sum(s[2] for s in sel)
    total = sum(s[3] for s in sel)
    return f"{done / 1e6:,.0f} / {total / 1e6:,.0f} MB  ({100 * done / max(1, total):.0f}%)"

  def _refresh_metrics(self):
    if self._mode == "extract":
      self._refresh_extract_metrics()
    else:
      self._refresh_overpass_metrics()
    if self._run_start_ts is not None:
      end = self._run_end_ts or time.time()
      self._metric_vars["elapsed"].set(self._fmt_duration(end - self._run_start_ts))
    else:
      self._metric_vars["elapsed"].set("—")
    if self._tiles_needed:
      failed = self._tile_cache.failure_count()
      suffix = f" ({failed} failed)" if failed else ""
      self._metric_vars["tiles"].set(
        f"{self._tiles_loaded} / {self._tiles_needed}{suffix}  · z{self._current_zoom}")
    else:
      self._metric_vars["tiles"].set("—")

  def _metrics_tick(self):
    # The only self-re-arming loop; _refresh_metrics itself never schedules,
    # so direct calls from event handlers can't stack extra timer chains.
    try:
      self._refresh_metrics()
    finally:
      self.after(250, self._metrics_tick)

  def _refresh_extract_metrics(self):
    st = self._stats
    mv = self._metric_vars
    if not st:
      for k in ("phase", "download", "parse", "elements", "ways", "priors", "rate", "eta"):
        mv[k].set("—")
      mv["area"].set("0.0")
      mv["area_sub"].set("")
      return
    mv["area"].set(f"{st['area_sq_mi']:,.1f}")
    mv["area_sub"].set(f"of {st['circle_sq_mi']:,.0f} sq mi in radius  ·  "
                       f"{st['road_mi']:,.0f} road mi")
    mv["phase"].set(st["label"])
    mv["download"].set(self._fmt_steps(st["steps"], "dl"))
    mv["parse"].set(self._fmt_steps(st["steps"], "parse"))
    mv["elements"].set(f"≈{st['elements'] / 1e6:,.1f} M scanned" if st["elements"] else "—")
    mv["ways"].set(f"{st['ways']:,}")
    mv["priors"].set(f"{st['priors']:,}")
    # Download and parse overlap ("stream"): show whichever rates are live.
    # Parse rate is capacity (MB/s while actually parsing), so it reading
    # far above the download rate means the network is the bottleneck.
    rates = st["rates"]
    parts = []
    if rates.get("dl"):
      parts.append(f"↓ {rates['dl'] / 1e6:,.1f} MB/s")
    if rates.get("parse"):
      parts.append(f"parse {rates['parse'] / 1e6:,.0f} MB/s")
    el = st["elapsed_s"]
    if el > 0 and st["ways"]:
      parts.append(f"{st['ways'] / el * 60:,.0f} roads/min")
    mv["rate"].set("  ·  ".join(parts) or "—")
    mv["eta"].set("done" if st["phase"] == "done"
                  else "measuring…" if st["eta_s"] is None
                  else self._fmt_duration(st["eta_s"]))

  def _refresh_overpass_metrics(self):
    sqmi = self._area_mapped_sq_km / SQ_KM_PER_SQ_MI
    mv = self._metric_vars
    mv["area"].set(f"{sqmi:,.1f}")
    mv["area_sub"].set("")
    mv["phase"].set("Overpass chunks")
    mv["download"].set("—")
    mv["elements"].set("—")
    mv["parse"].set(f"chunk {self._chunks_done} / {self._chunks_total}"
                    if self._chunks_total else "—")
    mv["ways"].set(f"{self._ways_total:,}")
    mv["priors"].set(f"{self._priors_total:,}")
    if self._run_start_ts is not None and self._chunks_done and self._chunks_total:
      elapsed = time.time() - self._run_start_ts
      per_chunk = elapsed / self._chunks_done
      mv["eta"].set(self._fmt_duration(per_chunk * (self._chunks_total - self._chunks_done)))
      mv["rate"].set(f"{self._ways_total / max(elapsed / 60.0, 1 / 60.0):,.0f} ways/min "
                     f"· {per_chunk:.1f}s/chunk")
    else:
      mv["eta"].set("—")
      mv["rate"].set("—")

  # ---- basemap tile fetching ---------------------------------------------
  def _view(self) -> tuple[int, float, float, int, int]:
    """Canvas frame as (zoom, origin_x, origin_y, w, h) in global
    Web-Mercator pixels, centred on the seed.  Tiles, roads, chunks and
    guide circles all project through this one frame, so they align
    exactly and tiles butt together without gaps."""
    w = max(1, self.canvas.winfo_width())
    h = max(1, self.canvas.winfo_height())
    clon, clat = self._center  # type: ignore[misc]
    z = _choose_zoom(self._radius_km, w, h, clat)
    cx, cy = _merc_px(clon, clat, z)
    return z, cx - w / 2.0, cy - h / 2.0, w, h

  def _tiles_in_view(self) -> list[tuple[int, int, int]]:
    """Enumerate OSM tile keys needed to cover the current view, sorted
    middle-out from the seed point so the center fills in first."""
    if self._center is None:
      return []
    z, ox, oy, w, h = self._view()
    self._current_zoom = z
    last = (1 << z) - 1
    tiles = [(z, x, y)
             for x in range(max(0, int(ox // TILE_SIZE_PX)), min(last, int((ox + w) // TILE_SIZE_PX)) + 1)
             for y in range(max(0, int(oy // TILE_SIZE_PX)), min(last, int((oy + h) // TILE_SIZE_PX)) + 1)]
    cxt = (ox + w / 2.0) / TILE_SIZE_PX
    cyt = (oy + h / 2.0) / TILE_SIZE_PX
    tiles.sort(key=lambda t: (t[1] + 0.5 - cxt) ** 2 + (t[2] + 0.5 - cyt) ** 2)
    return tiles[:MAX_TILES_PER_VIEW]

  def _kick_tile_worker(self) -> None:
    """Queue every uncached tile in the current view onto the thread pool.

    Returns immediately; results land on the event queue as each tile
    completes.  The pool handles concurrency (TILE_FETCH_CONCURRENCY),
    the disk cache handles persistence, and the middle-out ordering
    means the pool's first N tiles are the ones around the seed point.
    """
    tiles = [t for t in self._tiles_in_view() if t not in self._requested_tiles]
    if not tiles:
      return
    for t in tiles:
      self._requested_tiles.add(t)

    def _one(key: tuple[int, int, int]) -> None:
      if self._stop_flag.is_set():
        return
      if self._tile_cache.has_bytes(key):
        return
      z, x, y = key
      data, err = _fetch_tile(z, x, y)
      self._tile_cache.store_bytes(key, data)
      if err is not None:
        self._events.put(("tile_err", (key, err)))
      else:
        self._events.put(("tile", key))

    for key in tiles:
      try:
        self._tile_pool.submit(_one, key)
      except RuntimeError:
        # pool already shut down (window closed) — ignore.
        return

  def _log(self, msg: str):
    self.log.insert("end", msg + "\n")
    self.log.see("end")

  # ---- road overlay (extract mode) ----------------------------------------
  def _ensure_overlay(self) -> bool:
    """(Re)create the transparent road layer when the canvas size or view
    changes; a rebuilt layer is repainted from scratch, a slice per tick."""
    if self._center is None:
      return False
    w = max(1, self.canvas.winfo_width())
    h = max(1, self.canvas.winfo_height())
    key = (w, h, self._center, self._radius_km)
    if self._overlay is None or self._overlay_key != key:
      self._overlay = tk.PhotoImage(width=w, height=h)
      self._overlay_key = key
      self._overlay_cells = {}
      self._raster_idx = 0
    return True

  def _raster_some(self, budget_s: float) -> None:
    if self._center is None or self._raster_idx >= len(self._draw_ways):
      return
    if not self._ensure_overlay():
      return
    z, ox, oy, w, h = self._view()
    npx = TILE_SIZE_PX * (1 << z)
    asinh, tan, rad, pi = math.asinh, math.tan, math.radians, math.pi
    c = ROAD_CELL_PX
    gw, gh = w // c + 1, h // c + 1
    cells = self._overlay_cells
    put = self._overlay.put
    colors = ROAD_COLORS
    ways = self._draw_ways
    i = self._raster_idx
    t_end = time.perf_counter() + budget_s
    while i < len(ways):
      if (i & 63) == 0 and time.perf_counter() > t_end:
        break
      rank, flat = ways[i]
      i += 1
      pcx = pcy = None
      for k in range(0, len(flat), 2):
        cx = int((flat[k] + 180.0) / 360.0 * npx - ox) // c
        cy = int((1.0 - asinh(tan(rad(flat[k + 1]))) / pi) / 2.0 * npx - oy) // c
        if pcx is None:
          seg = ((cx, cy),)
        else:
          steps = max(abs(cx - pcx), abs(cy - pcy))
          seg = ((pcx + (cx - pcx) * s // steps, pcy + (cy - pcy) * s // steps)
                 for s in range(1, steps + 1)) if steps else ()
        for gx, gy in seg:
          if 0 <= gx < gw and 0 <= gy < gh and cells.get((gx, gy), -1) < rank:
            cells[(gx, gy)] = rank
            put(colors[rank], to=(gx * c, gy * c, gx * c + c, gy * c + c))
        pcx, pcy = cx, cy
    self._raster_idx = i

  # ---- canvas drawing -----------------------------------------------------
  def _redraw(self):
    self.canvas.delete("all")
    if self._center is None:
      self._draw_placeholder()
      return
    clon, clat = self._center
    z, ox, oy, w, h = self._view()
    self._current_zoom = z

    def to_canvas(lon: float, lat: float) -> tuple[float, float]:
      x, y = _merc_px(lon, lat, z)
      return x - ox, y - oy

    # A resize can change zoom / visible tiles: request anything new (the
    # requested-set dedupes, so this is cheap when nothing changed).
    self._kick_tile_worker()
    self._tiles_needed = len(self._requested_tiles)

    # --- 1. Basemap tiles: native 256-px tiles at exact Mercator offsets --
    for key in self._tiles_in_view():
      img = self._tile_cache.photoimage(key)
      if img is None:
        continue
      _, tx, ty = key
      self.canvas.create_image(tx * TILE_SIZE_PX - ox, ty * TILE_SIZE_PX - oy,
                               image=img, anchor="nw")

    # --- 1b. Road overlay (extract mode): live PhotoImage, so roads painted
    # later by _raster_some show up without another _redraw.
    if self._mode == "extract" and self._ensure_overlay():
      self.canvas.create_image(0, 0, image=self._overlay, anchor="nw")

    # --- 2. Painted chunks (stipple overlay keeps the map readable) -----
    for s, w_lon, n, e_lon, ways in self._chunks_drawn:
      x0, y0 = to_canvas(w_lon, n)
      x1, y1 = to_canvas(e_lon, s)
      self.canvas.create_rectangle(x0, y0, x1, y1,
                                     fill=_density_color(ways),
                                     outline=ACCENT, width=1,
                                     stipple="gray50")

    # --- 3. Concentric radius guides -------------------------------------
    cx, cy = to_canvas(clon, clat)
    m_per_px = MERC_M_PER_PX_Z0 * math.cos(math.radians(clat)) / (1 << z)
    # Dark under-stroke + magenta dash: readable on both light tiles and
    # the cyan/amber road overlay.
    for frac in (1 / 3, 2 / 3, 1.0):
      r_px = self._radius_km * 1000.0 * frac / m_per_px
      box = (cx - r_px, cy - r_px, cx + r_px, cy + r_px)
      self.canvas.create_oval(*box, outline="#1b1f24", width=3 if frac == 1.0 else 2)
      self.canvas.create_oval(*box, outline=GUIDE, width=2 if frac == 1.0 else 1,
                              dash=(6, 4))

    # --- 4. Center marker + OSM attribution ------------------------------
    self.canvas.create_oval(cx - 7, cy - 7, cx + 7, cy + 7, fill="#1b1f24", outline="")
    self.canvas.create_oval(cx - 5, cy - 5, cx + 5, cy + 5, fill=GUIDE, outline="white",
                            width=1)
    self.canvas.create_text(cx + 11, cy - 9, text="seed", anchor="sw",
                            fill="#1b1f24", font=("Segoe UI", 9, "bold"))
    # OSM asks for attribution anywhere tiles are shown.  Draw with a
    # dark shadow for readability over both light and dark tiles.
    attr = "© OpenStreetMap contributors"
    self.canvas.create_text(w - 9, h - 7, text=attr, anchor="se",
                              fill="#000000", font=("Segoe UI", 8))
    self.canvas.create_text(w - 10, h - 8, text=attr, anchor="se",
                              fill="#ffffff", font=("Segoe UI", 8))

  def _draw_placeholder(self):
    w = max(1, self.canvas.winfo_width())
    h = max(1, self.canvas.winfo_height())
    self.canvas.create_text(w / 2, h / 2,
                              text="Enter a center + radius, then click Start.",
                              fill=MUTED, font=("Segoe UI", 11))


def _is_headless_invocation(argv: list[str]) -> bool:
  return "--headless" in argv


def main() -> int:
  if "--map" in sys.argv:
    rest = sys.argv[sys.argv.index("--map") + 1:]
    return map_server.main(rest[0] if rest and not rest[0].startswith("-") else None)
  if _is_headless_invocation(sys.argv):
    argv = [a for a in sys.argv[1:] if a != "--headless"]
    return cli_main(argv)
  app = SeedApp()
  app.mainloop()
  return 0


if __name__ == "__main__":
  sys.exit(main())
