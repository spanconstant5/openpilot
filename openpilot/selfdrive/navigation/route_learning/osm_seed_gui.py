"""OSM seeder GUI — tkinter (stdlib), bundles into a standalone .exe.

Shows a scaled map of the seeded region with chunks painted in as they
complete, going middle-out from the seed point.  The density of OSM ways
found in each chunk is encoded as the chunk's fill colour (dim → bright).

No external dependencies at runtime beyond Python stdlib and the optional
``zstandard`` library (same optional dep as the CLI).  Designed for
PyInstaller ``--onefile --windowed`` packaging.

Launch modes:
  * Double-click (or ``osm_seed.exe``): opens the GUI with default form.
  * ``osm_seed.exe --headless --center LON,LAT --radius-km N --out PATH``:
    identical behaviour to the plain CLI.

The GUI never phones home anywhere besides the public Overpass endpoint
(same as the headless CLI).  No account, no telemetry.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, ttk
from typing import Any

try:
  from openpilot.selfdrive.navigation.route_learning.osm_seed import (
    ChunkResult, main as cli_main, seed_iter, write_bundle,
  )
except ImportError:
  HERE = os.path.dirname(os.path.abspath(__file__))
  sys.path.insert(0, HERE)
  sys.path.insert(0, os.path.dirname(HERE))
  from osm_seed import (  # type: ignore
    ChunkResult, main as cli_main, seed_iter, write_bundle,
  )


# ---- styling ---------------------------------------------------------------
BG = "#0b0f14"
PANEL = "#141b22"
INK = "#e6edf3"
MUTED = "#6b7785"
ACCENT = "#5ac8fa"
GRID = "#1e2a36"
# Density gradient (low → high).  Approximates a navy-to-cyan-to-amber scale.
DENSITY_STOPS = [
  (0, "#1e2a36"),
  (5, "#1e4a66"),
  (25, "#1f7a9c"),
  (100, "#30bfe0"),
  (300, "#ffd166"),
]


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
    self.geometry("980x640")

    self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
    self._worker: threading.Thread | None = None
    self._stop_flag = threading.Event()
    self._chunks_drawn: list[tuple[int, int, int, int]] = []  # canvas rects
    self._center: tuple[float, float] | None = None
    self._radius_km: float = 0.0

    self._build_ui()
    self.after(60, self._pump_events)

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

    # Left panel: form + log
    form = tk.Frame(self, bg=BG, padx=16, pady=16)
    form.pack(side="left", fill="y")

    ttk.Label(form, text="OSM Route Seeder", font=("Segoe UI", 14, "bold")).pack(anchor="w")
    ttk.Label(form, text="Layer 1 of the route-learning stack.",
              style="Muted.TLabel").pack(anchor="w", pady=(0, 16))

    self.center_var = tk.StringVar(value="-87.6500,41.8800")
    self.radius_var = tk.StringVar(value="15")
    self.out_var = tk.StringVar(value=os.path.join(os.path.expanduser("~"),
                                                     "route-learning-seed.jsonl.zst"))

    for label, var in (("Center (lon,lat)", self.center_var),
                       ("Radius (km)", self.radius_var),
                       ("Output file", self.out_var)):
      ttk.Label(form, text=label).pack(anchor="w", pady=(4, 2))
      ttk.Entry(form, textvariable=var, width=36).pack(anchor="w")

    ttk.Button(form, text="Browse…", command=self._pick_output).pack(anchor="w", pady=4)

    btn_row = tk.Frame(form, bg=BG)
    btn_row.pack(anchor="w", pady=(16, 8))
    self.start_btn = ttk.Button(btn_row, text="Start", style="Accent.TButton",
                                 command=self._start)
    self.start_btn.pack(side="left", padx=(0, 6))
    self.cancel_btn = ttk.Button(btn_row, text="Cancel", command=self._cancel,
                                  state="disabled")
    self.cancel_btn.pack(side="left")

    self.status_var = tk.StringVar(value="Ready.")
    ttk.Label(form, textvariable=self.status_var, style="Muted.TLabel",
              wraplength=320).pack(anchor="w", pady=(16, 4))

    self.progress = ttk.Progressbar(form, orient="horizontal", mode="determinate",
                                     length=320)
    self.progress.pack(anchor="w")

    self.log = tk.Text(form, height=14, width=44, bg=PANEL, fg=INK,
                       insertbackground=INK, borderwidth=0, relief="flat",
                       font=("Consolas", 9))
    self.log.pack(anchor="w", pady=(16, 0))

    # Right panel: canvas
    canvas_wrap = tk.Frame(self, bg=BG, padx=0, pady=0)
    canvas_wrap.pack(side="right", fill="both", expand=True)
    self.canvas = tk.Canvas(canvas_wrap, bg=BG, highlightthickness=0)
    self.canvas.pack(fill="both", expand=True)
    self.canvas.bind("<Configure>", lambda _e: self._redraw())

  # ---- behaviour ----------------------------------------------------------
  def _pick_output(self):
    path = filedialog.asksaveasfilename(
      defaultextension=".jsonl.zst",
      initialfile="route-learning-seed.jsonl.zst",
      filetypes=[("Zstd JSONL", "*.jsonl.zst"), ("JSONL", "*.jsonl"),
                 ("All files", "*.*")],
    )
    if path:
      self.out_var.set(path)

  def _start(self):
    try:
      lon, lat = (float(x) for x in self.center_var.get().split(","))
      radius = float(self.radius_var.get())
      out = self.out_var.get().strip()
      if not out:
        raise ValueError("output path required")
    except ValueError as exc:
      self._log(f"invalid input: {exc}")
      return

    self._center = (lon, lat)
    self._radius_km = radius
    self._chunks_drawn.clear()
    self._redraw()
    self.progress["value"] = 0
    self.log.delete("1.0", "end")
    self.start_btn.configure(state="disabled")
    self.cancel_btn.configure(state="normal")
    self._stop_flag.clear()

    self._worker = threading.Thread(
      target=self._worker_main, args=((lon, lat), radius, out), daemon=True)
    self._worker.start()
    self.status_var.set("Querying Overpass…")

  def _cancel(self):
    self._stop_flag.set()
    self.status_var.set("Cancelling after current chunk…")

  def _worker_main(self, center, radius_km, out_path):
    try:
      it = seed_iter(center, radius_km)
      last_result = None
      while True:
        try:
          ev = next(it)
        except StopIteration as stop:
          last_result = stop.value
          break
        self._events.put(("chunk", ev))
        if self._stop_flag.is_set():
          self._events.put(("cancelled", None))
          return
      self._events.put(("writing", out_path))
      header_dict, priors = last_result
      write_bundle(out_path, header_dict, priors)
      self._events.put(("done", (out_path, len(priors))))
    except Exception as exc:  # pragma: no cover
      self._events.put(("error", repr(exc)))

  def _pump_events(self):
    try:
      while True:
        kind, payload = self._events.get_nowait()
        if kind == "chunk":
          self._on_chunk(payload)
        elif kind == "writing":
          self.status_var.set(f"Writing {os.path.basename(payload)}…")
        elif kind == "done":
          out_path, n = payload
          self.status_var.set(f"Done — {n} priors → {out_path}")
          self.progress["value"] = 100
          self.start_btn.configure(state="normal")
          self.cancel_btn.configure(state="disabled")
        elif kind == "cancelled":
          self.status_var.set("Cancelled.")
          self.start_btn.configure(state="normal")
          self.cancel_btn.configure(state="disabled")
        elif kind == "error":
          self._log(f"error: {payload}")
          self.status_var.set("Failed — see log.")
          self.start_btn.configure(state="normal")
          self.cancel_btn.configure(state="disabled")
    except queue.Empty:
      pass
    self.after(60, self._pump_events)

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
    self._redraw()

  def _log(self, msg: str):
    self.log.insert("end", msg + "\n")
    self.log.see("end")

  # ---- canvas drawing -----------------------------------------------------
  def _redraw(self):
    self.canvas.delete("all")
    if self._center is None:
      self._draw_placeholder()
      return
    w = max(1, self.canvas.winfo_width())
    h = max(1, self.canvas.winfo_height())
    clon, clat = self._center
    # View extent: 1.25× the requested radius, in degrees.
    import math
    dlat = self._radius_km * 1.25 / 111.0
    dlon = self._radius_km * 1.25 / (111.0 * math.cos(math.radians(clat)) + 1e-9)
    view_s, view_n = clat - dlat, clat + dlat
    view_w, view_e = clon - dlon, clon + dlon

    def to_canvas(lon: float, lat: float) -> tuple[float, float]:
      x = (lon - view_w) / (view_e - view_w) * w
      y = (view_n - lat) / (view_n - view_s) * h
      return x, y

    # Light grid: concentric rings centered on seed point at 1/3 & 2/3 radius.
    cx, cy = to_canvas(clon, clat)
    for frac in (1 / 3, 2 / 3, 1.0):
      r_deg = dlat * frac / 1.25
      x2, y2 = to_canvas(clon, clat - r_deg)
      r_px = y2 - cy
      self.canvas.create_oval(cx - r_px, cy - r_px, cx + r_px, cy + r_px,
                                outline=GRID, width=1)

    # Painted chunks.
    for s, w_lon, n, e_lon, ways in self._chunks_drawn:
      x0, y0 = to_canvas(w_lon, n)
      x1, y1 = to_canvas(e_lon, s)
      self.canvas.create_rectangle(x0, y0, x1, y1,
                                     fill=_density_color(ways),
                                     outline=GRID, width=1)

    # Center marker on top.
    self.canvas.create_oval(cx - 5, cy - 5, cx + 5, cy + 5,
                              fill=ACCENT, outline="")
    self.canvas.create_text(cx + 10, cy - 10, text="seed", anchor="sw",
                              fill=INK, font=("Segoe UI", 9))

  def _draw_placeholder(self):
    w = max(1, self.canvas.winfo_width())
    h = max(1, self.canvas.winfo_height())
    self.canvas.create_text(w / 2, h / 2,
                              text="Enter a center + radius, then click Start.",
                              fill=MUTED, font=("Segoe UI", 11))


def _is_headless_invocation(argv: list[str]) -> bool:
  return "--headless" in argv


def main() -> int:
  if _is_headless_invocation(sys.argv):
    argv = [a for a in sys.argv[1:] if a != "--headless"]
    return cli_main(argv)
  app = SeedApp()
  app.mainloop()
  return 0


if __name__ == "__main__":
  sys.exit(main())
