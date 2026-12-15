"""
Jetlink and the big-model pick, shared by the comma 4 and comma 3X Models panels.

Jetlink (jetlink_repo, zoompilot/jetlink) runs openpilot's large driving model
on a computer on the comma's USB-C port: a Jetson, a Linux PC, a Mac, or a
phone. Stock openpilot has no model manager, so this branch keeps its own pick:
the model list is jetlink's model index (jetlink_adapter.big_catalog, which
also works with the link off), kept in JetlinkModelList, and the user's pick is
JetlinkBigModel {ref, displayName}, the adapter's KEYS.big_model. With no pick,
jetlink runs its default big model, or the one picked on the Jetson or in an
app. The small model on the comma is comma's own and is not chosen here.
"""
from __future__ import annotations

import threading

from openpilot import jetlink_adapter
from openpilot.jetlink_adapter import KEYS, MODES
from openpilot.selfdrive.ui.ui_state import ui_state

MODE_TITLES = ("off", "USB", "iOS")
LIST_KEY = "JetlinkModelList"
# jetlink copies this into each listed bundle; stock openpilot parses none of it
CATALOG_SELECTOR = 1


def link_mode_index() -> int:
  """The Jetlink setting as stored, an index into MODES."""
  index = ui_state.params.get(KEYS.link, return_default=True)
  return index if isinstance(index, int) and 0 <= index < len(MODES) else 0


def set_link_mode(index: int) -> None:
  if 0 <= index < len(MODES):
    ui_state.params.put(KEYS.link, index)


def status_line() -> str:
  """One short line for the panels: what Jetlink is doing now."""
  status = ui_state.jetlink
  mode = link_mode_index()
  if status is None:
    return "unavailable" if mode else "off"
  if not getattr(status, "enabled", False):
    if mode and ui_state.chestnut_present:
      return "off: chestnut fitted"
    return "off"
  if status.reason:
    return str(status.reason)
  progress = status.progress or {}
  if progress.get("stage") not in (None, "", "ready"):
    msg = str(progress.get("msg", "")) or str(progress.get("stage"))
    return f"{msg} ({round(100 * float(progress.get('frac', 0.0)))}%)" if progress.get("frac") else msg
  if getattr(status, "active", False):
    return f"driving: {status.model or 'big model'}"
  if status.present:
    return f"connected: {status.transport}"
  return "waiting for the computer"


def model_list() -> list[dict]:
  """The big models jetlink's index lists, [{ref, name}], as last fetched."""
  rows = ui_state.params.get(LIST_KEY)
  return [r for r in rows if isinstance(r, dict) and r.get("ref") and r.get("name")] if isinstance(rows, list) else []


def picked() -> dict | None:
  pick = ui_state.params.get(KEYS.big_model)
  return pick if isinstance(pick, dict) and pick.get("ref") else None


def default_name() -> str:
  status = ui_state.jetlink
  return str(status.default_model) if status is not None and status.default_model else ""


def picked_label() -> str:
  pick = picked()
  if pick is not None:
    return str(pick.get("displayName") or pick["ref"][:7])
  default = default_name()
  return f"default ({default})" if default else "default"


def pick(ref: str | None, name: str | None) -> None:
  """Store the user's pick, or none for jetlink's default. Written only when
  the user chooses: jetlink takes the param's write time as when it was made."""
  if ref:
    ui_state.params.put(KEYS.big_model, {"ref": ref, "displayName": name or ref[:7]})
  else:
    ui_state.params.remove(KEYS.big_model)


class ListRefresher:
  """Fetches jetlink's model index off the UI thread into JetlinkModelList."""

  def __init__(self):
    self._lock = threading.Lock()
    self._thread: threading.Thread | None = None
    self.state = "idle"   # idle, updating, updated, failed

  def label(self) -> str:
    return {"updating": "updating...", "updated": "updated", "failed": "failed: check internet"}.get(self.state, "")

  def start(self) -> None:
    with self._lock:
      if self._thread is not None and self._thread.is_alive():
        return
      self.state = "updating"
      self._thread = threading.Thread(target=self._run, daemon=True)
      self._thread.start()

  def _run(self) -> None:
    try:
      catalog = jetlink_adapter.big_catalog(CATALOG_SELECTOR)
    except Exception:
      catalog = None
    bundles = catalog.get("bundles") if isinstance(catalog, dict) else None
    if not bundles:
      self.state = "failed"   # keep the list we have
      return
    rows = [{"ref": b["ref"], "name": b.get("display_name") or b["ref"][:7]} for b in bundles if b.get("ref")]
    ui_state.params.put(LIST_KEY, rows)
    # a pick the new list no longer names carries over to the ref it now lists the same model under
    pick_now = picked()
    if pick_now is not None and all(r["ref"] != pick_now["ref"] for r in rows):
      listed = jetlink_adapter.listed_ref(pick_now["ref"])
      if listed:
        pick(listed, pick_now.get("displayName"))
    self.state = "updated"


REFRESHER = ListRefresher()
