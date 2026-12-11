"""Local server for the route-learning map editor.

Serves ``map_viewer.html`` and a small JSON API over seed folders:

  GET  /api/state            folder + the seed sets / county maps found in it
  POST /api/root             {"root": "C:/..."} switch folder
  GET  /api/map?path=REL     one ``*.map.json`` sidecar
  POST /api/save             {"path": REL, "edits": {way_id: {...}}} -> map_data.save_edits
  POST /api/ping             keep-alive for the standalone editor

It binds 127.0.0.1 only.  Every /api call must carry the per-session token
(``X-Editor-Token``) and a Host header naming this server, so other web pages
open in the same browser can neither read nor modify seed files (CSRF, DNS
rebinding).  Paths are resolved inside the chosen folder.
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

try:
  from openpilot.selfdrive.navigation.route_learning import map_data
except ImportError:  # pragma: no cover
  sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
  import map_data  # type: ignore

VIEWER_FILE = "map_viewer.html"
MAX_BODY = 32 << 20
SCAN_DEPTH = 3
IDLE_EXIT_S = 90.0
CSP = ("default-src 'none'; script-src 'unsafe-inline' https://cdn.jsdelivr.net; "
       "style-src 'unsafe-inline' https://cdn.jsdelivr.net; connect-src 'self'; "
       "img-src data: https://cdn.jsdelivr.net https://tile.openstreetmap.org; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")          # standalone editor: exit this long after the last page ping


def default_root() -> pathlib.Path:
  return pathlib.Path.home() / "route-learning-seeds"


def _viewer_html() -> bytes:
  here = pathlib.Path(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))))
  return (here / VIEWER_FILE).read_bytes()


def scan_root(root: pathlib.Path) -> list[dict]:
  """Seed sets under ``root``: one entry per folder holding ``*.map.json``."""
  sets: dict[pathlib.Path, dict] = {}
  root = root.resolve()
  for dirpath, dirnames, filenames in os.walk(root):
    depth = len(pathlib.Path(dirpath).relative_to(root).parts)
    if depth >= SCAN_DEPTH:
      dirnames[:] = []
    dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
    maps = sorted(f for f in filenames if f.endswith(".map.json"))
    if not maps:
      continue
    folder = pathlib.Path(dirpath)
    meta: dict[str, dict] = {}
    index_doc = {}
    try:
      index_doc = json.loads((folder / "index.json").read_text(encoding="utf-8"))
      for c in index_doc.get("counties", []):
        meta[c.get("map")] = c
    except (OSError, ValueError):
      pass
    files = []
    for f in maps:
      m = meta.get(f, {})
      files.append({"path": (folder / f).relative_to(root).as_posix(),
                    "name": m.get("name") or map_data.bundle_stem(f),
                    "ways": m.get("ways"), "records": m.get("records"),
                    "road_km": m.get("road_km"), "bbox": m.get("bbox"),
                    "size": (folder / f).stat().st_size})
    rel = folder.relative_to(root).as_posix()
    sets[folder] = {"folder": "" if rel == "." else rel, "files": files,
                    "radius_km": index_doc.get("radius_km"), "center": index_doc.get("center"),
                    "created_unix": index_doc.get("created_unix")}
  return [sets[k] for k in sorted(sets)]


class EditorServer:
  def __init__(self, root: str | os.PathLike | None = None, port: int = 0, *, idle_exit: bool = False):
    self.root = pathlib.Path(root).expanduser().resolve() if root else default_root()
    self.token = secrets.token_urlsafe(24)
    self.idle_exit = idle_exit
    self.last_ping = time.monotonic()
    self._lock = threading.Lock()   # one save at a time
    self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), _make_handler(self))
    self.httpd.daemon_threads = True
    self.port = self.httpd.server_address[1]
    self._thread: threading.Thread | None = None

  @property
  def url(self) -> str:
    # Token in the fragment: never sent in requests, logs or Referer headers.
    return f"http://127.0.0.1:{self.port}/#token={self.token}"

  def resolve(self, rel: str) -> pathlib.Path:
    p = (self.root / rel).resolve()
    if p != self.root and self.root not in p.parents:
      raise PermissionError("path outside the editor folder")
    return p

  def start(self) -> "EditorServer":
    self._thread = threading.Thread(target=self.httpd.serve_forever, name="map-editor", daemon=True)
    self._thread.start()
    return self

  def stop(self) -> None:
    self.httpd.shutdown()
    self.httpd.server_close()

  def serve_until_idle(self) -> None:
    self.start()
    while time.monotonic() - self.last_ping < IDLE_EXIT_S:
      time.sleep(2.0)
    self.stop()


def _make_handler(srv: EditorServer):
  class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "route-learning-map/1"

    def log_message(self, fmt, *args):  # quiet: the exe has no console
      pass

    # -- helpers -----------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
      self.send_response(code)
      self.send_header("Content-Type", ctype)
      self.send_header("Content-Length", str(len(body)))
      self.send_header("Cache-Control", "no-store")
      self.send_header("X-Content-Type-Options", "nosniff")
      # Origin only: OSM's tile policy wants a Referer; the token lives in the
      # URL fragment, which is never sent.
      self.send_header("Referrer-Policy", "origin")
      if ctype.startswith("text/html"):
        self.send_header("Content-Security-Policy", CSP)
      self.end_headers()
      self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
      self._send(code, json.dumps(obj).encode("utf-8"))

    def _authorized(self) -> bool:
      host_ok = self.headers.get("Host") in (f"127.0.0.1:{srv.port}", f"localhost:{srv.port}")
      token = self.headers.get("X-Editor-Token", "")
      if host_ok and secrets.compare_digest(token, srv.token):
        srv.last_ping = time.monotonic()
        return True
      self._json(403, {"error": "forbidden"})
      return False

    def _body(self) -> dict:
      n = int(self.headers.get("Content-Length") or 0)
      if n > MAX_BODY:
        raise ValueError("request too large")
      doc = json.loads(self.rfile.read(n) or b"{}")
      if not isinstance(doc, dict):
        raise ValueError("expected a JSON object")
      return doc

    # -- routes ------------------------------------------------------------
    def do_GET(self):
      url = urllib.parse.urlsplit(self.path)
      if url.path in ("/", "/index.html"):
        if self.headers.get("Host") not in (f"127.0.0.1:{srv.port}", f"localhost:{srv.port}"):
          return self._json(403, {"error": "forbidden"})
        return self._send(200, _viewer_html(), "text/html; charset=utf-8")
      if not url.path.startswith("/api/") or not self._authorized():
        return None if url.path.startswith("/api/") else self._json(404, {"error": "not found"})
      try:
        if url.path == "/api/state":
          exists = srv.root.is_dir()
          return self._json(200, {"root": str(srv.root), "exists": exists,
                                  "sets": scan_root(srv.root) if exists else []})
        if url.path == "/api/map":
          rel = urllib.parse.parse_qs(url.query).get("path", [""])[0]
          p = srv.resolve(rel)
          if not p.name.endswith(".map.json"):
            raise PermissionError("not a map file")
          return self._send(200, p.read_bytes())
        return self._json(404, {"error": "not found"})
      except PermissionError as exc:
        return self._json(403, {"error": str(exc)})
      except (OSError, ValueError) as exc:
        return self._json(400, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self):
      url = urllib.parse.urlsplit(self.path)
      if not self._authorized():
        return None
      try:
        body = self._body()
        if url.path == "/api/ping":
          return self._json(200, {"ok": True})
        if url.path == "/api/root":
          p = pathlib.Path(str(body.get("root", ""))).expanduser()
          if not p.is_dir():
            raise ValueError(f"folder not found: {p}")
          srv.root = p.resolve()
          return self._json(200, {"root": str(srv.root)})
        if url.path == "/api/save":
          p = srv.resolve(str(body.get("path", "")))
          if not p.name.endswith(".map.json"):
            raise PermissionError("not a map file")
          edits = body.get("edits")
          if not isinstance(edits, dict) or not edits:
            raise ValueError("no edits")
          with srv._lock:
            summary = map_data.save_edits(p, edits)
          return self._json(200, summary)
        return self._json(404, {"error": "not found"})
      except PermissionError as exc:
        return self._json(403, {"error": str(exc)})
      except (OSError, ValueError, map_data.MapError) as exc:
        return self._json(400, {"error": f"{exc}"})

  return Handler


def _edge_path() -> str | None:
  for cand in (shutil.which("msedge"),
               os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
               os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")):
    if cand and os.path.isfile(cand):
      return cand
  return None


def open_window(url: str) -> None:
  """An app-style window (Edge --app) when available, else the default browser."""
  edge = _edge_path() if sys.platform == "win32" else None
  if edge:
    try:
      subprocess.Popen([edge, f"--app={url}", "--window-size=1400,900"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
      return
    except OSError:
      pass
  webbrowser.open(url)


def main(root: str | None = None, *, open_browser: bool = True) -> int:
  """Standalone editor (``osm_seed.exe --map [FOLDER]``): runs until the page
  has been closed for ``IDLE_EXIT_S``."""
  srv = EditorServer(root or None, idle_exit=True)
  if open_browser:
    open_window(srv.url)
  print(f"[map] editor at {srv.url}  (folder: {srv.root})", flush=True)
  srv.serve_until_idle()
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
