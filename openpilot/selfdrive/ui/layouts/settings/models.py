from openpilot.selfdrive.ui import jetlink_models as jm
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.widgets import Widget, DialogResult
from openpilot.system.ui.widgets.list_view import button_item, multiple_button_item, text_item
from openpilot.system.ui.widgets.option_dialog import MultiOptionDialog
from openpilot.system.ui.widgets.scroller_tici import Scroller

DESCRIPTIONS = {
  'jetlink': tr_noop(
    "Run the large driving model on a computer on the comma's USB-C port: USB for a Jetson, Linux PC, Mac or Android phone, " +
    "iOS for an iPhone or iPad. Power the comma from its own power port, never this one. If the link drops while engaged, " +
    "the small model drives on."
  ),
  'big_model': tr_noop(
    "The large driving model Jetlink runs, from Jetlink's model index. Default runs Jetlink's default, or the model picked " +
    "on the Jetson or in its app. The small model on the comma is comma's own."
  ),
}


class ModelsLayout(Widget):
  def __init__(self):
    super().__init__()
    self._select_dialog: MultiOptionDialog | None = None

    self._link_btn = multiple_button_item(
      lambda: tr("Jetlink"), lambda: tr(DESCRIPTIONS['jetlink']), buttons=[lambda: tr("Off"), lambda: tr("USB"), lambda: tr("iOS")],
      selected_index=jm.link_mode_index(), callback=jm.set_link_mode,
    )
    self._link_btn.action_item.set_enabled(lambda: ui_state.is_offroad())
    self._big_model_btn = button_item(lambda: tr("Big Model"), lambda: tr("SELECT"), lambda: tr(DESCRIPTIONS['big_model']),
                                      callback=self._on_big_model, enabled=ui_state.is_offroad)
    self._refresh_btn = button_item(lambda: tr("Model List"), lambda: tr("REFRESH"), callback=jm.REFRESHER.start)

    self._scroller = Scroller([
      self._link_btn,
      text_item(lambda: tr("Jetlink Status"), jm.status_line),
      self._big_model_btn,
      text_item(lambda: tr("Current Big Model"), jm.picked_label),
      self._refresh_btn,
      text_item(lambda: tr("Model List Status"), jm.REFRESHER.label),
    ], line_separator=True, spacing=0)

  def show_event(self):
    super().show_event()
    self._scroller.show_event()
    self._link_btn.action_item.set_selected_button(jm.link_mode_index())
    if not jm.model_list():
      jm.REFRESHER.start()

  def _render(self, rect):
    self._scroller.render(rect)

  def _on_big_model(self):
    models = jm.model_list()
    if not models:
      jm.REFRESHER.start()
      return
    options = [tr("Default")] + [m["name"] for m in models]
    current_ref = (jm.picked() or {}).get("ref")
    current = next((m["name"] for m in models if m["ref"] == current_ref), options[0])

    def on_result(result: DialogResult):
      if result == DialogResult.CONFIRM and self._select_dialog is not None:
        selection = self._select_dialog.selection
        chosen = next((m for m in models if m["name"] == selection), None)
        jm.pick(chosen["ref"] if chosen else None, chosen["name"] if chosen else None)
      self._select_dialog = None

    self._select_dialog = MultiOptionDialog(tr("Select a big model"), options, current, callback=on_result)
    gui_app.push_widget(self._select_dialog)
