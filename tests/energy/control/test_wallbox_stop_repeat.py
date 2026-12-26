"""Stops of a wallbox that must not charge: not repeated while fresh readings confirm them.

Real plugins talk to a go-e, NRGkick or fake OCPP charge point; only the clock of the repeat
interval is set by the test.
"""
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
import json
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import WALLBOX_DRIVERS
from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.sdk import PendingStart, contracts

from helpers.common import DEFAULTS, instruction, NOW, temporary_project_directory
from helpers.controller import LocalHA, definitions
from helpers.goe import API
from helpers.nrgkick import api as nrgkick_api
from helpers.shadow import ShadowSite

STOP = {'frc': 1}
CHARGING = [230, 231, 229, 0, 16., 16., 16., 0, 0, 0, 0, 3700.]


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


@pytest.fixture
def clock():
    """The monotonic clock of the repeat interval, in seconds, set by the test."""
    seconds = [1000.]
    with patch.object(contracts, 'monotonic', lambda: seconds[0]):
        yield seconds


@contextmanager
def goe_server(**data):
    """A go-e charger on loopback without a vehicle unless ``data`` says otherwise."""
    with API() as server:
        server.data.update({'car': 1, **data})
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        try:
            yield server, f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join(timeout=2)


def stops(server):
    return server.writes.count(STOP)


class Site:
    """A site with a real go-e plugin; EOS asks no charge of the vehicle."""

    def __init__(self, directory, url, clock, **options):
        self.clock = clock
        self.site = ShadowSite(directory, wallbox_type='goe_http_v2',
                               wallbox_parameters=json.dumps({'url': url}), **options)
        self.quiet()

    def quiet(self):
        self.site.plan = partial(ShadowSite.plan, self.site, mode='IDLE')

    def tick(self, *seconds):
        for second in seconds:
            self.clock[0] = 1000. + second
            self.site.tick(second)

    @property
    def app(self):
        return self.site.app


def armed(directory, url, clock):
    site = Site(directory, url, clock)
    site.app.set_armed(True)
    return site


def test_without_a_vehicle_the_stop_is_sent_once_and_again_after_the_interval(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0)
        assert stops(server) == 1
        site.tick(*range(5, 70, 5))
        site.tick(contracts.STOP_REPEAT_S - 1)
        assert server.writes == [STOP]
        site.tick(contracts.STOP_REPEAT_S)
        assert server.writes == [STOP, STOP]
        site.tick(contracts.STOP_REPEAT_S + 5)
        assert server.writes == [STOP, STOP]


def test_a_vehicle_waiting_for_pv_surplus_is_not_stopped_again_and_again(directory, clock):
    with goe_server(car=3) as (server, url):
        site = armed(directory, url, clock)
        site.site.settings(pv=True)
        site.tick(*range(0, 70, 5))
        assert server.writes == [STOP]


def test_a_vehicle_that_is_plugged_in_while_the_box_stays_locked_needs_no_new_stop(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0, 5)
        server.data['car'] = 3
        site.tick(10, 15)
        assert server.writes == [STOP]


@pytest.mark.parametrize('change', [
    pytest.param({'alw': True, 'frc': 2}, id='released by something else'),
    pytest.param({'frc': 0}, id='forced stop removed, not yet allowed'),
    pytest.param({'alw': True, 'frc': 0, 'car': 2, 'nrg': CHARGING}, id='charging'),
    pytest.param({'car': 2, 'nrg': CHARGING}, id='draws power although locked'),
    pytest.param({'err': 1}, id='device error'),
])
def test_a_box_that_could_charge_is_stopped_in_the_same_cycle(directory, clock, change):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0, 5)
        assert stops(server) == 1
        server.data.update({'car': 3, **change})
        site.tick(10)
        assert stops(server) == 2


def test_a_missing_measurement_is_stopped_every_cycle(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0)
        server.data['nrg'] = None
        # After the bridging time of a failed read, the unknown box is stopped as before.
        site.tick(130, 135, 140)
        assert stops(server) == 4


def test_releasing_control_always_stops_the_wallbox(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0, 5)
        assert stops(server) == 1
        site.app.set_armed(False)
        assert stops(server) == 2


def test_releasing_only_the_vehicle_area_stops_the_wallbox_too(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0, 5)
        site.app.set_control(vehicle=False)
        assert stops(server) == 2


def test_a_restarted_control_stops_the_wallbox_again(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0, 5)
        site.site.start()
        site.quiet()
        site.tick(10, 15)
        assert stops(server) == 2


def test_above_the_import_limit_the_stop_is_sent_every_cycle(directory, clock):
    with goe_server() as (server, url):
        site = armed(directory, url, clock)
        site.tick(0, 5)
        for second in (10, 15):
            clock[0] = 1000. + second
            site.site.tick(second, **{site.site.options['grid_entity']: 30000})
        assert stops(server) == 3


def test_a_stop_recorded_in_shadow_mode_does_not_count_once_control_is_real(directory, clock):
    with goe_server() as (server, url):
        site = Site(directory, url, clock)
        site.app.set_control(vehicle='shadow')
        site.tick(0, 5, 10)
        assert server.writes == []
        recorded = site.site.commands('vehicle')
        assert [(command['writes'], command['count']) for command in recorded] == [({'goe.frc': '1'}, 1)]
        site.app.set_control(vehicle=True)
        site.tick(15, 20)
        assert server.writes == [STOP]


def test_each_wallbox_of_a_fleet_keeps_its_own_stop(directory, clock):
    with goe_server() as (first, first_url), goe_server() as (second, second_url):
        rows = definitions()
        for row, url in zip(rows, (first_url, second_url)):
            row.update(wallbox_type='goe_http_v2', wallbox_parameters={'url': url})
        values = {**DEFAULTS, 'vehicles': json.dumps(rows), 'heat_entity': ''}
        app = create_controller(LocalHA(values), values, directory)
        app.config.eos = Mock()
        app.config.eos.plan.return_value = {'generated_at': NOW.isoformat(), 'instructions': [
            instruction(NOW)] + [{**instruction(NOW), 'resource_id': row['resource']} for row in rows]}
        app.config.eos.solution.return_value = {}
        app.battery_driver.apply = Mock()
        app.battery_driver.release = Mock()
        app.set_armed(True)
        for offset in (0, 5, 10):
            clock[0] = 1000. + offset
            app.tick(NOW, offset)
        assert (stops(first), stops(second)) == (1, 1)
        second.data.update(car=3, frc=2, alw=True)
        clock[0] = 1015.
        app.tick(NOW, 15)
        assert (stops(first), stops(second)) == (1, 2)


@contextmanager
def stopped_goe(clock, **params):
    """A go-e driver after a confirmed stop, with the reading that confirms it."""
    with goe_server() as (server, url):
        driver = WALLBOX_DRIVERS['goe_http_v2'](None, {'url': url, **params})
        driver.pause(driver.read({}, NOW))
        state = driver.read({}, NOW)
        assert not driver.stop_due(state)
        yield driver, server, state


@pytest.mark.parametrize('change', [
    {'sample': None}, {'watts': None}, {'watts': contracts.STOPPED_IDLE_W + 1}, {'enabled': True},
    {'status': 'charging'}, {'status': 'wakeup'}, {'status': 'error'}, {'status': 'unknown'},
    {'status': 'unavailable'},
], ids=lambda change: '-'.join(f'{key}={value}' for key, value in change.items()))
def test_any_doubt_about_the_reading_makes_the_stop_due(clock, change):
    with stopped_goe(clock) as (driver, _server, state):
        assert driver.stop_due(replace(state, **change))


def test_any_other_command_or_a_failed_stop_makes_the_next_stop_due(clock):
    with stopped_goe(clock, phase_switching=True) as (driver, server, state):
        server.data['car'] = 3
        state = driver.read({}, NOW)
        assert not driver.stop_due(state)
        for command in (lambda: driver.charge(6, state), lambda: driver.hold(6, state),
                        lambda: driver.phase(1, state)):
            driver.pause(state)
            assert not driver.stop_due(driver.read({}, NOW))
            command()
            server.data.update(frc=1, alw=False)
            assert driver.stop_due(driver.read({}, NOW))
        driver.pause(state)
        server.reject.add('frc')
        with pytest.raises(Exception, match='rejected'):
            driver.pause(state)
        assert driver.stop_due(driver.read({}, NOW))


def test_an_nrgkick_stop_is_not_repeated_until_its_pause_is_gone(clock):
    with nrgkick_api() as (driver, server):
        server.values['general']['status'] = 1  # No vehicle.
        driver.pause(driver.read({}, NOW))
        assert not driver.stop_due(driver.read({}, NOW))
        server.control['charge_pause'] = 0
        assert driver.stop_due(driver.read({}, NOW))


def test_an_ocpp_stop_holds_only_while_the_charger_has_the_zero_profile():
    driver = WALLBOX_DRIVERS['ocpp'](None, {'password': 'x' * 16})
    assert not driver.stop_holds()
    for limit, held in ((None, False), (6., False), (0., True)):
        driver.server = SimpleNamespace(limit=limit)
        assert driver.stop_holds() is held


def test_a_pending_start_of_a_switch_is_still_stopped(clock):
    """The switch may read "off" although a start is under way; the start is a command."""
    ha = Mock()
    ha.state.return_value = {'state': 'off'}
    driver = WALLBOX_DRIVERS['switched_socket'](ha, {'switch': 'switch.box', 'power': 'sensor.power'})
    state = contracts.WallboxReading(0, 'connected', False, 1, 16, 16, 16, NOW)
    driver.pause(state)
    assert not driver.stop_due(state)
    driver._pending_start = PendingStart()
    with patch('custom_components.eos_energiezentrale.energy.sdk.device_io.sleep'):
        ha.state.return_value = {'state': 'on'}
        driver.charge(16, state)
    assert driver.stop_due(state)
