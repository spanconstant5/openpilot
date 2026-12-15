from collections.abc import Callable

from openpilot.selfdrive.ui import jetlink_models as jm
from openpilot.selfdrive.ui.mici.widgets.button import BigButton, BigMultiParamToggle
from openpilot.selfdrive.ui.mici.widgets.dialog import BigDialog
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.jetlink_adapter import KEYS
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.widgets.scroller import NavScroller


class BigModelSelectPage(NavScroller):
  def __init__(self, on_select: Callable[[str | None, str | None], None]):
    super().__init__()
    check_icon = gui_app.texture("icons_mici/settings/device/up_to_date.png", 64, 64)
    current = (jm.picked() or {}).get("ref")

    default_btn = BigButton("default", jm.default_name(), check_icon if current is None else None, scroll=True)
    default_btn.set_click_callback(lambda: self.dismiss(lambda: on_select(None, None)))
    buttons = [default_btn]
    for model in jm.model_list():
      btn = BigButton(model["name"], "", check_icon if model["ref"] == current else None, scroll=True)
      btn.set_click_callback(lambda m=model: self.dismiss(lambda: on_select(m["ref"], m["name"])))
      buttons.append(btn)
    self._scroller.add_widgets(buttons)


class ModelsLayoutMici(NavScroller):
  def __init__(self):
    super().__init__()

    self._link_toggle = BigMultiParamToggle(
      "jetlink", KEYS.link, list(jm.MODE_TITLES),
      description="Run the large driving model on a computer on the comma's USB-C port: USB for a Jetson, Linux PC, Mac or " +
                  "Android phone, iOS for an iPhone or iPad. Power the comma from its own power port, never this one. " +
                  "If the link drops while engaged, the small model drives on.",
    )
    self._link_toggle.set_enabled(lambda: ui_state.is_offroad())

    self._status_btn = BigButton("jetlink status", "", scroll=True)
    self._status_btn.set_click_callback(lambda: gui_app.push_widget(BigDialog("jetlink", jm.status_line())))

    self._big_model_btn = BigButton("big model", "", scroll=True)
    self._big_model_btn.set_click_callback(self._on_big_model)
    self._big_model_btn.set_enabled(lambda: ui_state.is_offroad())

    self._refresh_btn = BigButton("refresh model list", "")
    self._refresh_btn.set_click_callback(jm.REFRESHER.start)

    self._scroller.add_widgets([
      self._link_toggle,
      self._status_btn,
      self._big_model_btn,
      self._refresh_btn,
    ])

  def show_event(self):
    super().show_event()
    self._link_toggle.set_value(jm.MODE_TITLES[jm.link_mode_index()])
    if not jm.model_list():
      jm.REFRESHER.start()

  def _update_state(self):
    super()._update_state()
    self._status_btn.set_value(jm.status_line())
    self._big_model_btn.set_value(jm.picked_label())
    self._refresh_btn.set_value(jm.REFRESHER.label())

  def _on_big_model(self):
    if not jm.model_list():
      gui_app.push_widget(BigDialog("", "No model list yet. Connect to the internet and refresh the model list."))
      jm.REFRESHER.start()
      return
    gui_app.push_widget(BigModelSelectPage(jm.pick))
