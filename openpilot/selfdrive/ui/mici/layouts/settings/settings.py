from openpilot.common.params import Params
from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigButton
from openpilot.selfdrive.ui.mici.layouts.settings.driving import DrivingLayoutMici
from openpilot.selfdrive.ui.mici.layouts.settings.network.network_layout import NetworkLayoutMici
from openpilot.selfdrive.ui.mici.layouts.settings.device.device_layout import DeviceLayoutMici
from openpilot.selfdrive.ui.mici.layouts.settings.developer import DeveloperLayoutMici
from openpilot.selfdrive.ui.mici.layouts.settings.software import SoftwareLayoutMici
from openpilot.selfdrive.ui.mici.layouts.settings.firehose import FirehoseLayout
from openpilot.selfdrive.ui.mici.layouts.settings.models import ModelsLayoutMici
from openpilot.selfdrive.ui.mici.layouts.settings.tss3_oracle import Tss3OracleBringupPage
from openpilot.selfdrive.ui.tss3_oracle_runner import tool_available
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.car.toyota_tss3_oracle_kit import oracle_ui_state
from openpilot.system.ui.lib.application import gui_app, FontWeight


class SettingsBigButton(BigButton):
  def _get_label_font_size(self):
    return 64


class SettingsLayout(NavScroller):
  def __init__(self):
    super().__init__()
    self._params = Params()

    driving_panel = DrivingLayoutMici()
    driving_btn = SettingsBigButton("driving", "", gui_app.texture("icons_mici/wheel.png", 64, 64))
    driving_btn.set_click_callback(lambda: gui_app.push_widget(driving_panel))

    # Manual RAM-only TSS3 signer, kept at the front of Settings: hybrid sleep/wake
    # state is too ambiguous for automatic bringup to be the primary path.
    self._tss3_oracle_button = SettingsBigButton(
      "signer", "ARM", gui_app.texture("icons_mici/settings/network/new/lock.png", 56, 64),
      description="Manually invoke the RAM-only TSS3 signer while the vehicle is fully off and in Park.",
    )
    self._tss3_oracle_button.set_click_callback(self._on_tss3_oracle_bringup)

    models_panel = ModelsLayoutMici()
    models_btn = SettingsBigButton("models", "", gui_app.texture("icons_mici/chestnut.png", 64, 64))
    models_btn.set_click_callback(lambda: gui_app.push_widget(models_panel))

    network_panel = NetworkLayoutMici()
    network_btn = SettingsBigButton("network", "", gui_app.texture("icons_mici/settings/network/wifi_strength_full.png", 76, 56))
    network_btn.set_click_callback(lambda: gui_app.push_widget(network_panel))

    self._device_panel = DeviceLayoutMici()
    self._device_button = SettingsBigButton("device", "", gui_app.texture("icons_mici/settings/device_icon.png", 72, 58))
    self._device_button.set_click_callback(lambda: gui_app.push_widget(self._device_panel))

    software_panel = SoftwareLayoutMici()
    software_btn = SettingsBigButton("software", "", gui_app.texture("icons_mici/settings/software.png", 64, 75))
    software_btn.set_click_callback(lambda: gui_app.push_widget(software_panel))

    developer_panel = DeveloperLayoutMici()
    developer_btn = SettingsBigButton("developer", "", gui_app.texture("icons_mici/settings/developer_icon.png", 64, 60))
    developer_btn.set_click_callback(lambda: gui_app.push_widget(developer_panel))

    firehose_panel = FirehoseLayout()
    firehose_btn = SettingsBigButton("firehose", "", gui_app.texture("icons_mici/settings/firehose.png", 52, 62))
    firehose_btn.set_click_callback(lambda: gui_app.push_widget(firehose_panel))

    self._scroller.add_widgets([
      driving_btn,
      self._tss3_oracle_button,
      models_btn,
      network_btn,
      self._device_button,
      software_btn,
      firehose_btn,
      developer_btn,
    ])

    self._font_medium = gui_app.font(FontWeight.MEDIUM)

  def _update_state(self):
    super()._update_state()
    fingerprint = ui_state.CP.carFingerprint if ui_state.CP is not None else None
    oracle_visible, tss3, oracle_label = oracle_ui_state(
      fingerprint, is_release=ui_state.is_release, tool_available=tool_available(),
    )
    self._tss3_oracle_button.set_visible(oracle_visible)
    self._tss3_oracle_button.set_enabled(tss3 and ui_state.is_offroad() and not ui_state.engaged)
    self._tss3_oracle_button.set_value(oracle_label)

  @staticmethod
  def _on_tss3_oracle_bringup():
    if ui_state.is_offroad():
      # The page owns compatibility diagnostics; keep it reachable when the kit is missing.
      gui_app.push_widget(Tss3OracleBringupPage())

  def show_pairing(self):
    gui_app.push_widget(self)
    # add settings in the back stack without showing its entrance animation.
    self._y_pos_filter.x = 0.0
    self.set_visible(lambda: self.enabled or self._device_panel.is_dismissing)
    self.set_shown_callback(self._scroll_to_device)
    gui_app.push_widget(self._device_panel)
    self._device_panel.set_shown_callback(self._on_pairing_shown)

  def _scroll_to_device(self):
    self._scroller._layout()
    offset = (self._device_button.rect.x + self._device_button.rect.width / 2) - (self._rect.x + self._rect.width / 2)
    self._scroller.scroll_to(offset, smooth=False)

  def _on_pairing_shown(self):
    self.set_visible(True)
    self._device_panel.scroll_to_pairing()
