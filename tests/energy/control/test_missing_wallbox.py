"""A wallbox that does not report (unplugged, put away, integration down) and the storage control."""
import json
import socket
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.plugins import goe_http_v2

from helpers.common import DEFAULTS, instruction, NOW, temporary_project_directory
from helpers.controller import LocalHA, state


def free_port():
    """A local port nobody listens on."""
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


ENTITIES = {'power': 'sensor.box_power', 'status': 'sensor.box_status', 'enable': 'switch.box',
            'current': 'number.box_current', 'phases': 'number.box_phases'}
SOCKET = {'switch': 'switch.box', 'power': 'sensor.box_power'}
OVER_HOME_ASSISTANT = {'generic': ENTITIES, 'nrgkick': ENTITIES, 'switched_socket': SOCKET}
DIRECT = {'goe_http_v2': lambda: {'url': f'http://127.0.0.1:{free_port()}'},
          'nrgkick_local': lambda: {'url': f'http://127.0.0.1:{free_port()}'},
          'ocpp': lambda: {'bind_address': '127.0.0.1', 'port': free_port(), 'password': 'test-only-ocpp-password'}}


class Site:
    """One vehicle with its wallbox; EOS plans grid charging of the storage at full power."""

    def __init__(self, directory, wallbox, parameters, vehicle):
        row = {'id': 'car', 'name': 'Auto', 'resource': 'ev1', 'soc_entity': 'sensor.soc_first',
               'wallbox_type': wallbox, 'wallbox_parameters': parameters}
        self.options = {**DEFAULTS, 'heat_entity': '', 'vehicles': json.dumps([row])}
        self.ha = LocalHA(self.options)
        self.report(None)
        self.grid(500)
        self.app = create_controller(self.ha, self.options, directory)
        self.app.config.eos = Mock()
        self.app.config.eos.solution.return_value = {}
        self.app.battery_driver.apply = Mock()
        self.app.battery_driver.release = Mock()
        self.app.set_control(battery=True, vehicle=vehicle)

    def grid(self, watts):
        self.ha.rows[self.options['grid_entity']] = state(watts)

    def report(self, value):
        """The entities of the wallbox: idle, or all unavailable without ``value``."""
        for entity, reported, unit in (('sensor.box_power', 0, 'W'), ('sensor.box_status', 'connected', None),
                                       ('switch.box', 'off', None), ('number.box_current', 6, 'A'),
                                       ('number.box_phases', 3, None)):
            self.ha.rows[entity] = state(reported if value else 'unavailable', unit)

    def run(self, start, end):
        """Cycles every 5 s; returns the last storage command, None without any."""
        self.app.battery_driver.apply.reset_mock()
        for second in range(start, end, 5):
            now = NOW + timedelta(seconds=second)
            for row in self.ha.rows.values():
                row['last_reported'] = row['last_updated'] = now.isoformat()
            self.app.config.eos.plan.return_value = {
                'generated_at': now.isoformat(),
                'instructions': [instruction(NOW - timedelta(minutes=5), 'FORCED_CHARGE', 1)]}
            self.app.tick(now, second)
        call = self.app.battery_driver.apply.call_args
        return call.args[0] if call else None


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(goe_http_v2, 'STATUS_RETRY_S', 0)
    sites = []
    with temporary_project_directory() as directory:
        def create(wallbox, parameters, vehicle=False):
            sites.append(Site(directory, wallbox, parameters, vehicle))
            return sites[-1]
        yield create
        for created in sites:
            created.app.close_resources()


@pytest.mark.parametrize('wallbox', [*OVER_HOME_ASSISTANT, *DIRECT])
def test_storage_control_starts_and_charges_from_the_grid_without_the_wallbox(site, wallbox):
    installed = site(wallbox, OVER_HOME_ASSISTANT.get(wallbox) or DIRECT[wallbox]())
    command = installed.run(0, 15)
    assert command is not None, 'storage control waits for the wallbox'
    assert command.mode == 'grid_charge' and command.charge_w > 0
    assert installed.ha.writes == []


@pytest.mark.parametrize('wallbox', DIRECT)
def test_a_missing_direct_wallbox_does_not_hold_the_storage_with_vehicle_control_either(site, wallbox):
    assert site(wallbox, DIRECT[wallbox](), vehicle=True).run(0, 15).mode == 'grid_charge'


@pytest.mark.parametrize('wallbox', OVER_HOME_ASSISTANT)
def test_grid_charging_of_the_storage_goes_on_when_the_wallbox_disappears(site, wallbox):
    installed = site(wallbox, OVER_HOME_ASSISTANT[wallbox])
    installed.report(True)
    before = installed.run(0, 15)
    assert before.mode == 'grid_charge'
    installed.report(None)
    # Longer than any bridging of missing readings.
    assert installed.run(15, 400) == before


@pytest.mark.parametrize('wallbox', OVER_HOME_ASSISTANT)
def test_the_import_limit_still_holds_for_a_wallbox_that_charges_without_reporting(site, wallbox):
    installed = site(wallbox, OVER_HOME_ASSISTANT[wallbox])
    full = installed.run(0, 15).charge_w
    limit = installed.options['grid_limit_w']
    # The meter shows the storage charging and an unreported load that together exceed the limit.
    installed.grid(limit + 1000)
    command = installed.run(15, 30)
    assert command.charge_w < full


def test_storage_control_still_waits_without_a_grid_reading(site):
    installed = site('generic', ENTITIES)
    installed.grid('unavailable')
    assert installed.run(0, 15) is None


@pytest.mark.parametrize('stop_refused', [False, True])
def test_switching_vehicle_control_off_resumes_grid_charging_after_an_outage(site, stop_refused):
    installed = site('switched_socket', SOCKET, vehicle=True)
    installed.report(True)
    assert installed.run(0, 30).mode == 'grid_charge'
    installed.report(None)
    if stop_refused:
        installed.ha.set = Mock(side_effect=OSError('unreachable'))
    assert installed.run(30, 300).charge_w == 0
    if stop_refused:
        with pytest.raises(OSError):
            installed.app.set_control(vehicle=False)
    else:
        installed.app.set_control(vehicle=False)
    attempts = installed.ha.set.call_count if stop_refused else 0
    assert installed.run(300, 605).mode == 'grid_charge'
    vehicle = installed.app.control_view()['vehicle']
    assert (vehicle['enabled'], vehicle['release_pending']) == (False, stop_refused)
    assert ('release' in installed.app.errors) is stop_refused
    if stop_refused:
        assert installed.ha.set.call_count > attempts, 'the stop is not repeated'
