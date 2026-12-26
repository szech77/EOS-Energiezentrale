"""NRGkick over Home Assistant entities, with the states its integration reports."""
import pytest

from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.plugins.nrgkick import NRGkick
from helpers.common import NOW
from helpers.shadow import FakeHA, ShadowSite

STATUS = NRGkick.defaults['status']


@pytest.mark.parametrize('state, status', [
    ('standby', 'disconnected'), ('connected', 'connected'), ('charging', 'charging'),
    ('wakeup', 'wakeup'), ('error', 'error'), ('unknown', 'unknown'),
])
def test_every_state_of_the_integration_has_a_wallbox_status(tmp_path, state, status):
    ha = FakeHA(ShadowSite(tmp_path).options)
    ha.rows[STATUS]['state'] = state
    assert NRGkick(ha, {}).read(ha.states(), NOW).status == status


def test_control_starts_after_a_restart_without_a_vehicle(tmp_path):
    site = ShadowSite(tmp_path / 'site')
    site.app.set_armed(True)
    site.tick(0)
    # Home Assistant restarts, the vehicle is gone and the storage works on its own.
    site.start()
    site.ha.rows[Fronius.defaults['mode']]['state'] = 'Auto'
    assert site.app.restore_pending
    site.ha.writes.clear()
    for seconds in range(60, 120, 5):
        site.tick(seconds, **{STATUS: 'standby'})
    assert not site.app.restore_pending
    assert site.app.vehicle_connected is False
    assert Fronius.defaults['mode'] in {entity for entity, _ in site.ha.writes}
    assert site.app.errors == {}
