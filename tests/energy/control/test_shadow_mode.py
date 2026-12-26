"""Shadow mode (Probebetrieb): a control area computes everything and writes nothing.

Every test runs the real plugins (Fronius storage, NRGkick wallbox) over a fake Home Assistant
that obeys every write at once. The same cycle is run with the area on, to show that it would
have written, and in shadow mode, to show that nothing is sent.
"""
from dataclasses import replace
from datetime import timedelta
import time
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control import shadow as shadow_module
from custom_components.eos_energiezentrale.energy.control.shadow import AreaAdapter, ShadowState
from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.plugins.nrgkick import NRGkick
from custom_components.eos_energiezentrale.energy.sdk import device_io
from custom_components.eos_energiezentrale.energy.sdk.device_io import ScopedHardwareAdapter, confirmed_state
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW, temporary_project_directory
from helpers.shadow import ShadowSite

BATTERY = set(Fronius.defaults.values()) - {''}
WALLBOX = set(NRGkick.defaults.values())


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """A confirmation that is awaited for real would sleep: it must never in these tests."""
    monkeypatch.setattr(device_io, 'sleep', Mock(side_effect=AssertionError('waited for a confirmation')))


def run_cycles(site, area, mode, seconds=(0, 134), **settings):
    """Cycles of one area in the given mode ('on' or 'shadow'); the other area stays off."""
    site.settings(**settings)
    site.app.set_control(**{area: True if mode == 'on' else 'shadow'})
    for offset in seconds:
        site.tick(offset)


def test_battery_in_shadow_mode_computes_the_command_and_writes_nothing(directory):
    reference = ShadowSite(directory / 'on')
    run_cycles(reference, 'battery', 'on')
    assert {entity for entity, _ in reference.ha.writes} & BATTERY, 'the area would have written'
    site = ShadowSite(directory)
    run_cycles(site, 'battery', 'shadow')
    assert site.ha.writes == []
    # What it would have sent is what the area writes when it is on, as entity -> value.
    assert site.wanted('battery') == {entity: str(value) for entity, value in dict(reference.ha.writes).items()}


def test_vehicle_in_shadow_mode_records_the_charge_and_writes_nothing(directory):
    reference = ShadowSite(directory / 'on')
    run_cycles(reference, 'vehicle', 'on', fast=True)
    assert {entity for entity, _ in reference.ha.writes} & WALLBOX
    site = ShadowSite(directory)
    run_cycles(site, 'vehicle', 'shadow', fast=True)
    assert site.ha.writes == []
    wanted = site.wanted('vehicle')
    assert NRGkick.defaults['enable'] in wanted and wanted[NRGkick.defaults['enable']] == 'on'
    assert NRGkick.defaults['current'] in wanted
    # The wallbox keeps what it was: the controller recomputes the same command every cycle.
    assert site.ha.rows[NRGkick.defaults['enable']]['state'] == 'off'
    assert len(site.commands('vehicle')) == 1 and site.commands('vehicle')[0]['count'] >= 2


def test_repeated_identical_commands_are_counted_not_listed_again(directory):
    site = ShadowSite(directory)
    run_cycles(site, 'vehicle', 'shadow', seconds=(0, 60, 120, 180, 240), fast=True)
    commands = site.commands('vehicle')
    assert len(commands) == 1
    assert commands[0]['count'] == 5 and commands[0]['at'] < commands[0]['last']


def test_the_stop_of_a_started_charge_is_recorded_and_does_not_wait(directory):
    # PendingStart.stop: the start was only recorded, no confirmation can arrive in shadow mode.
    site = ShadowSite(directory)
    run_cycles(site, 'vehicle', 'shadow', seconds=(0,), fast=True)
    site.settings(fast=False)
    started = time.monotonic()
    site.tick(10)
    assert time.monotonic() - started < 2
    assert site.ha.writes == []
    assert site.wanted('vehicle')[NRGkick.defaults['enable']] == 'off'
    assert not site.app.errors.get('runtime') and 'wallbox_stop' not in site.app.errors
    assert site.app.shadow_domains() == {'vehicle'}


def test_phases_that_the_wallbox_never_confirms_are_no_failure_in_shadow_mode(directory):
    site = ShadowSite(directory)
    site.ha.rows[NRGkick.defaults['phases']]['state'] = '1'
    run_cycles(site, 'vehicle', 'shadow', seconds=(0, 5, 10), fast=True)
    site.tick(120)
    assert site.ha.writes == []
    assert site.wanted('vehicle').get(NRGkick.defaults['phases']) == '3'
    assert any(item.get('event') == 'phase_unconfirmed' for item in site.commands('vehicle'))
    assert site.app.shadow_domains() == {'vehicle'} and not site.app.errors.get('runtime')


def test_storage_group_split_in_shadow_mode_writes_to_no_device(directory):
    from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
    from helpers.plugins import EntityHA, storage
    rows, devices = [], {}
    for name in ('one', 'two'):
        row, ha = storage()
        row = {**row, 'id': name, 'name': name, 'parameters': {key: value + '_' + name for key, value in row['parameters'].items()}}
        rows.append(row)
        devices[name] = ha
    states = {}
    for name, ha in devices.items():
        for entity, value in ha.rows.items():
            domain, _, rest = entity.partition('.')
            states[domain + '.' + rest + '_' + name] = value
    from datetime import datetime, timezone
    for row in states.values():
        row['last_reported'] = datetime.now(timezone.utc).isoformat()
    ha = EntityHA(states)
    shadow = ShadowState({'battery'})
    site = DeviceSite(AreaAdapter(ha, 'battery', shadow), rows)
    command = BatteryCommand('limits', 1500, 1500, net_demand_w=0, min_soc=20, max_soc=100)
    site.apply(command, states)
    assert ha.commands == [] and shadow.view('battery', commands=False)['version'] == 0
    shadow.close('battery', NOW)
    assert shadow.last('battery')['writes'], 'both storages would have been commanded'
    shadow.areas = set()
    site.apply(replace(command, charge_w=1400), states)
    assert ha.commands, 'the same command is written once shadow mode ends'


def test_backup_power_pause_in_shadow_mode_records_the_release_and_writes_nothing(directory):
    site = ShadowSite(directory, backup=True)
    site.ha.rows[Fronius.defaults['mode']]['state'] = Fronius.modes['limits']
    site.ha.rows[NRGkick.defaults['enable']]['state'] = 'on'
    site.ha.rows[NRGkick.defaults['status']]['state'] = 'charging'
    site.app.set_control(battery='shadow', vehicle='shadow')
    site.tick(0, **{'binary_sensor.grid_backup': 'on'})
    site.tick(5, **{'binary_sensor.grid_backup': 'on'})
    assert site.app.backup_paused
    assert site.ha.writes == []
    assert site.wanted('battery')[Fronius.defaults['mode']] == 'Auto'
    assert site.wanted('vehicle')[NRGkick.defaults['enable']] == 'off'


def test_grid_import_limit_in_shadow_mode_only_changes_what_is_recorded(directory):
    reference = ShadowSite(directory / 'on', grid_limit_w=3000)
    run_cycles(reference, 'battery', 'on', seconds=(0,))
    on = {entity: value for entity, value in reference.ha.writes}
    site = ShadowSite(directory, grid_limit_w=3000)
    run_cycles(site, 'battery', 'shadow', seconds=(0,))
    site.tick(5, **{site.options['grid_entity']: 5000})
    assert site.ha.writes == []
    assert set(site.wanted('battery')) <= BATTERY and on


def test_plan_fallback_in_shadow_mode_records_the_charge_and_writes_nothing(directory):
    from datetime import timedelta
    from custom_components.eos_energiezentrale.energy.control.plan_fallback import FALLBACK_AFTER_S
    site = ShadowSite(directory)
    site.settings(charge_plans=[{'id': 'work', 'schedule': 'once', 'target_soc': 80,
                                 'departure': (NOW + timedelta(hours=12)).isoformat()}])
    site.app.set_control(vehicle='shadow')
    for offset in (0, 134):
        site.tick(offset)
    for offset in (200, 200 + FALLBACK_AFTER_S + 60):
        now = NOW + timedelta(seconds=offset)
        site.ha.refresh(now)
        site.app.config.eos.plan.return_value = site.plan(now - timedelta(hours=2))
        site.app.tick(now, offset)
    assert site.app.live.get('plan_fallback') == 'charge'
    assert site.ha.writes == []
    assert site.wanted('vehicle').get(NRGkick.defaults['enable']) == 'on'


def test_unconfirmed_writes_never_wait_in_shadow_mode():
    shadow = ShadowState({'battery'})
    ha = Mock()
    ha.state.return_value = {'state': 'unchanged'}
    scoped = ScopedHardwareAdapter(AreaAdapter(ha, 'battery', shadow))
    scoped.bind(['select.mode'])
    scoped.set('select.mode', 'Charge')
    started = time.monotonic()
    assert confirmed_state(scoped, 'select.mode', lambda row: row['state'] == 'Charge') == {'state': 'unchanged'}
    assert time.monotonic() - started < .5
    ha.set.assert_not_called()


def test_a_missing_confirmation_still_fails_when_the_area_is_on():
    ha = Mock()
    ha.state.return_value = {'state': 'unchanged'}
    scoped = ScopedHardwareAdapter(AreaAdapter(ha, 'battery', ShadowState()))
    scoped.bind(['select.mode'])
    with pytest.raises(device_io.DeviceConfirmationError):
        confirmed_state(scoped, 'select.mode', lambda row: False, timeout=0)


def test_without_a_connected_home_assistant_the_adapter_is_not_replaced():
    from custom_components.eos_energiezentrale.energy.control.settings import Configuration
    from custom_components.eos_energiezentrale.const import DEFAULTS
    with temporary_project_directory() as directory:
        config = Configuration(dict(DEFAULTS), None, directory)
        assert config.battery.ha._adapter is None and config.wallbox.ha._adapter is None


def test_the_recorded_values_stay_small():
    shadow = ShadowState({'vehicle'})
    for index in range(40):
        shadow.record('vehicle', 'number.entity_' + str(index) + 'x' * 200, 'v' * 500)
    shadow.close('vehicle', NOW)
    command = shadow.last('vehicle')
    assert len(command['writes']) == shadow_module.MAX_WRITES
    assert all(len(key) <= 2 * shadow_module.MAX_TEXT and len(value) <= shadow_module.MAX_TEXT for key, value in command['writes'].items())
    for index in range(3 * shadow_module.RING_SIZE):
        shadow.record('vehicle', 'number.a', index)
        shadow.close('vehicle', NOW)
    assert len(shadow.view('vehicle')['commands']) == shadow_module.RING_SIZE


# --- Persistence: older versions know only on and off ------------------------------------------

def test_shadow_mode_is_stored_apart_and_older_versions_read_the_area_as_off(directory):
    site = ShadowSite(directory)
    site.app.set_control(vehicle='shadow')
    assert site.files() == {'control.json': {'enabled': False},
                            'control_scope.json': {'battery': False, 'vehicle': False},
                            'control_shadow.json': {'battery': False, 'vehicle': True}}
    site.app.set_control(battery=True)
    # The legacy flag is true only when every area is really on; shadow mode is not on.
    assert site.files()['control.json'] == {'enabled': False}
    assert site.files()['control_scope.json'] == {'battery': True, 'vehicle': False}
    site.app.set_control(vehicle=True)
    assert site.files()['control.json'] == {'enabled': True}
    assert site.files()['control_shadow.json'] == {'battery': False, 'vehicle': False}


def test_shadow_mode_survives_a_restart_and_never_turns_into_on_by_itself(directory):
    site = ShadowSite(directory)
    site.app.set_control(battery='shadow')
    site.tick(0)
    site.tick(60)
    restarted = site.start()
    assert restarted.shadow_domains() == {'battery'} and restarted.real_domains() == set()
    site.tick(120)
    site.tick(180)
    assert site.ha.writes == []
    assert site.files()['control_scope.json'] == {'battery': False, 'vehicle': False}


@pytest.mark.parametrize('content', ['', '{', '[]', '{"battery": true}', '{"battery": 1, "vehicle": 0}',
                                     '{"battery": "yes", "vehicle": false}', '\x00\xff'])
def test_a_defective_shadow_file_means_shadow_mode_off(directory, content, caplog):
    site = ShadowSite(directory)
    (directory / 'control_shadow.json').write_bytes(content.encode('latin-1'))
    with caplog.at_level('WARNING'):
        restarted = site.start()
    assert restarted.shadow_domains() == set() and restarted.shadow.areas == set()
    assert 'Shadow mode setting is unreadable' in caplog.text


def test_a_missing_shadow_file_means_shadow_mode_off_without_a_warning(directory, caplog):
    site = ShadowSite(directory)
    with caplog.at_level('WARNING'):
        restarted = site.start()
    assert restarted.shadow_domains() == set() and 'Shadow mode' not in caplog.text


def test_an_area_that_an_older_version_switched_on_is_on_not_in_shadow_mode(directory):
    import json
    site = ShadowSite(directory)
    site.app.set_control(vehicle='shadow')
    # An older version ignores the shadow file and switches the area on.
    (directory / 'control_scope.json').write_text(json.dumps({'battery': False, 'vehicle': True}), encoding='utf-8')
    restarted = site.start()
    assert restarted.real_domains() == {'vehicle'} and restarted.shadow_domains() == set()


def test_on_and_shadow_mode_exclude_each_other(directory):
    site = ShadowSite(directory)
    app = site.app
    app.set_control(battery='shadow')
    app.set_control(battery=True)
    assert app.real_domains() == {'battery'} and app.shadow_domains() == set() and app.shadow.areas == set()
    app.set_control(vehicle='shadow')
    assert app.real_domains() == {'battery'} and app.shadow_domains() == {'vehicle'}
    app.set_armed(True)
    assert app.real_domains() == {'battery', 'vehicle'} and app.shadow.areas == set()
    assert site.files()['control_shadow.json'] == {'battery': False, 'vehicle': False}
    app.set_control(battery='shadow', vehicle='shadow')
    app.set_armed(False)
    assert app.armed is False and app.shadow.areas == set()
    assert site.files()['control_shadow.json'] == {'battery': False, 'vehicle': False}
    # The configuration refuses to store an area as on and in shadow mode at once.
    app.config.set_control_scope({'battery': True, 'vehicle': False}, False)
    with pytest.raises(ValueError):
        app.config.set_control_shadow({'battery'})


def test_a_shadow_request_needs_an_explicit_value(directory):
    site = ShadowSite(directory)
    for request in ({'battery': 'on'}, {'vehicle': 'Shadow'}, {'battery': 1}, {'vehicle': None}):
        with pytest.raises(ValueError):
            site.app.set_control(**request)
    assert site.app.shadow.areas == set() and site.files() == {}


def test_a_driver_with_a_transport_of_its_own_cannot_enter_shadow_mode(directory):
    site = ShadowSite(directory)
    site.app.config.battery.writes_via_home_assistant = False
    with pytest.raises(ValueError):
        site.app.set_control(battery='shadow')
    view = site.app.snapshot(NOW)['shadow']['battery']
    assert view['available'] is False and view['direct'] is True and view['active'] is False
    # A stored shadow setting for such a driver does not compute and cannot write either.
    site.app.shadow.areas = {'battery'}
    assert site.app.shadow_domains() == set()
    site.tick(0)
    assert site.ha.writes == [] and site.app.live.get('battery_control') in (None, 'auto')


def test_every_plugin_that_writes_through_home_assistant_says_so_and_the_others_do_not():
    from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS, WALLBOX_DRIVERS
    through_ha = {('battery', 'fronius'), ('battery', 'generic'), ('battery', 'victron_ha'), ('battery', 'victron_gx'),
                  ('battery', 'solarassistant'), ('battery', 'solaredge_ha'), ('wallbox', 'nrgkick'), ('wallbox', 'generic'), ('wallbox', 'switched_socket')}
    for kind, registry in (('battery', BATTERY_DRIVERS), ('wallbox', WALLBOX_DRIVERS)):
        for identifier, factory in registry.items():
            assert (kind, identifier) in through_ha or factory.plugin_class.writes_via_home_assistant is False, (kind, identifier)
            if (kind, identifier) in through_ha:
                assert factory.plugin_class.writes_via_home_assistant is True, (kind, identifier)


def test_a_storage_group_is_in_shadow_mode_only_if_every_storage_writes_through_home_assistant():
    from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
    from helpers.plugins import storage
    row, ha = storage()
    site = DeviceSite(ha, [row])
    assert site.writes_via_home_assistant is True
    site.batteries[0][1].writes_via_home_assistant = False
    assert site.writes_via_home_assistant is False


# --- Moves between the states ---------------------------------------------------------------------

def test_moving_an_area_from_on_to_shadow_mode_releases_it_for_real_first(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(vehicle=True)
    site.tick(0)
    assert site.ha.rows[NRGkick.defaults['enable']]['state'] == 'on'
    site.ha.writes.clear()
    site.app.set_control(vehicle='shadow')
    # The release went to the wallbox; only afterwards nothing is written any more.
    assert site.ha.rows[NRGkick.defaults['enable']]['state'] == 'off'
    assert (NRGkick.defaults['enable'], False) in site.ha.writes
    assert site.app.shadow_domains() == {'vehicle'} and site.app.holding == set()
    written = list(site.ha.writes)
    site.tick(200)
    assert site.ha.writes == written


def test_a_release_that_fails_never_starts_shadow_mode(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(vehicle=True)
    site.tick(0)
    site.ha.rows[NRGkick.defaults['enable']]['state'] = 'on'

    def refuse(entity, value):
        raise OSError('device unreachable')
    site.ha.set = refuse
    with pytest.raises(OSError):
        site.app.set_control(vehicle='shadow')
    assert site.app.shadow.areas == set() and 'vehicle' in site.app.holding
    assert site.app.snapshot(NOW)['control']['vehicle']['release_pending'] is True
    assert not any(site.files().get('control_shadow.json', {}).values())
    assert site.files()['control_scope.json'] == {'battery': False, 'vehicle': False}


def test_moving_an_area_from_shadow_mode_to_on_is_an_explicit_request(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(vehicle='shadow')
    for offset in (0, 60, 120):
        site.tick(offset)
    assert site.ha.writes == []
    site.app.set_control(vehicle=True)
    assert site.app.shadow.areas == set() and site.app.real_domains() == {'vehicle'}
    for offset in (180, 240, 300):
        site.tick(offset)
    assert (NRGkick.defaults['enable'], True) in site.ha.writes
    assert site.app.shadow.view('vehicle')['commands'] == []


def test_leaving_shadow_mode_forgets_the_recorded_commands(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(vehicle='shadow')
    site.tick(0)
    assert site.commands('vehicle')
    site.app.set_control(vehicle=False)
    assert site.commands('vehicle') == [] and site.app.shadow.areas == set()
    assert site.files()['control_shadow.json'] == {'battery': False, 'vehicle': False}


def test_failing_to_store_shadow_mode_is_reported_and_the_area_stays_off(directory, monkeypatch):
    from custom_components.eos_energiezentrale.energy.control import settings
    site = ShadowSite(directory)
    monkeypatch.setattr(settings, 'save', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError):
        site.app.set_control(vehicle='shadow')
    assert site.app.shadow.areas == set() and 'control_persistence' in site.app.errors


# --- Shadow mode next to an area that is on ------------------------------------------------------

def test_the_area_that_is_on_still_writes_while_the_other_one_is_in_shadow_mode(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(battery=True, vehicle='shadow')
    for offset in (0, 60, 120):
        site.tick(offset)
    assert {entity for entity, _ in site.ha.writes} & BATTERY
    assert not {entity for entity, _ in site.ha.writes} & WALLBOX
    assert site.wanted('vehicle') and site.commands('battery') == []


def test_a_vehicle_in_shadow_mode_reserves_no_import_from_the_storage(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(battery=True, vehicle='shadow')
    site.tick(0)
    assert site.app.commanded_car_w, 'the shadow vehicle computed a charge'
    box = site.app.wallbox_reading
    assert site.app.vehicle_increase(box, NOW) == 0


def test_the_snapshot_shows_shadow_mode_but_not_control(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(vehicle='shadow')
    site.tick(0)
    snapshot = site.app.snapshot(NOW)
    assert snapshot['armed'] is False and snapshot['control']['vehicle']['enabled'] is False
    shadow = snapshot['shadow']['vehicle']
    assert shadow['active'] is True and shadow['available'] is True and shadow['cycle_writes'] > 0
    assert 'commands' not in shadow and snapshot['shadow']['battery']['active'] is False


def test_the_last_command_is_a_short_line_that_changes_only_with_the_command(directory):
    site = ShadowSite(directory)
    site.settings(fast=True)
    site.app.set_control(vehicle='shadow')
    site.tick(0)
    first = site.app.snapshot(NOW)['shadow']['vehicle']['last']
    assert first['writes'] == site.wanted('vehicle') and first['mode'] == site.app.live.get('car_control')
    # The state is at most the 255 characters of a state in Home Assistant, without the domain of the entities.
    assert 0 < len(first['text']) <= 255 and all('.' not in part.split('=')[0] for part in first['text'].split(', '))
    # Cycles with the same wish repeat it: nothing of what the sensor shows changes.
    for offset in (60, 120, 180):
        site.tick(offset)
    again = site.app.snapshot(NOW)['shadow']['vehicle']
    assert again['last'] == first and again['cycle_at'] != site.app.snapshot(NOW)['shadow']['battery']['cycle_at']
    # Nothing recorded, nothing to show.
    assert site.app.snapshot(NOW)['shadow']['battery']['last'] is None


def test_a_command_with_many_or_long_writes_stays_within_the_limits_of_a_state():
    state = ShadowState({'battery'})
    for index in range(40):
        state.record('battery', f"number.{index}_{'device_' * 20}", 'x' * 500)
    state.close('battery', NOW, 'mode' * 40)
    last = state.view('battery', commands=False)['last']
    assert len(last['text']) == 255 and last['text'].endswith('…')
    assert len(last['writes']) == shadow_module.MAX_WRITES
    assert all(len(value) <= shadow_module.MAX_TEXT for value in last['writes'].values())
    assert last['mode'] == ('mode' * 40)[:shadow_module.MAX_TEXT]


def fleet_run(path, mode):
    """A fleet of two vehicles and a shared storage: the same cycles with both areas on or in shadow mode."""
    import json
    from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
    from helpers.common import DEFAULTS, instruction
    from helpers.controller import definitions
    from helpers.shadow import FakeHA
    path.mkdir(parents=True, exist_ok=True)
    options = {**DEFAULTS, 'vehicles': json.dumps(definitions()), 'heat_entity': '', 'phase_wait_s': 10}
    ha = FakeHA(options)
    for row in definitions():
        ids = row['wallbox_parameters']
        ha.put(ids['power'], 0, 'W')
        ha.put(ids['status'], 'connected')
        ha.put(ids['enable'], 'off')
        ha.put(ids['current'], 6, 'A', min=6, max=16, step=.1)
        ha.put(ids['phases'], 1)
        ha.put(row['soc_entity'], .4)
    app = create_controller(ha, options, path)
    app.config.eos = Mock()
    app.config.eos.solution.return_value = {}
    app.config.eos.plan.return_value = {'generated_at': NOW.isoformat(), 'instructions': [instruction(NOW, 'NON_EXPORT')] + [
        {**instruction(NOW, 'NON_EXPORT'), 'resource_id': row['resource']} for row in definitions()]}
    app.set_control(battery=True if mode == 'on' else 'shadow', vehicle=True if mode == 'on' else 'shadow')
    for offset in (0, 30, 60):
        app.tick(NOW + timedelta(seconds=offset), offset)
    return app, ha


def test_a_fleet_in_shadow_mode_writes_nothing_also_for_the_fallback_to_limits(directory):
    from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
    def fallback(app, ha):
        """The fallback of the shared storage to its limits (a held reading, a charger supported by the storage)."""
        app.battery_call(app.battery_driver.apply, app.battery_dispatch(BatteryCommand('limits'), app.live), ha.states(), grid=0)

    reference, on = fleet_run(directory / 'on', 'on')
    assert {entity for entity, _ in on.writes} & BATTERY, 'the fleet would have written'
    before = len(on.writes)
    fallback(reference, on)
    assert len(on.writes) > before, 'the fallback to the limits would have written'
    app, ha = fleet_run(directory, 'shadow')
    assert ha.writes == []
    assert app.shadow.areas == {'battery', 'vehicle'} and app.control_domains() == {'battery', 'vehicle'}
    assert any(app.shadow.last(area) for area in ('battery', 'vehicle'))
    fallback(app, ha)
    assert ha.writes == []
    app.close_shadow_cycle(NOW + timedelta(seconds=90))
    assert Fronius.defaults['mode'] in app.shadow.last('battery')['writes']
