"""Navigate on openpilot route-style controls for comma 4."""
from openpilot.selfdrive.ui.mici.widgets.button import BigMultiParamToggle
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets.scroller import NavScroller


class NavigationLayoutMici(NavScroller):
  def __init__(self):
    super().__init__()
    self.route_mode = BigMultiParamToggle(
      tr("route style"), "NavRouteMode", [tr("fastest"), tr("blended"), tr("chill")],
      description=tr("Fastest minimizes ETA. Blended accepts a small delay for simpler arterial routes. " +
                     "Chill strongly favors highways and main roads, using neighborhood streets near the trip ends."),
    )
    self._scroller.add_widget(self.route_mode)
