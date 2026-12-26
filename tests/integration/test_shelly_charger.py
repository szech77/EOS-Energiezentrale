"""The Shelly EV charger ("Top AC Portable") through the Home Assistant integration ``shelly``."""
import logging

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.eos_energiezentrale.energy.control.drivers import WALLBOX_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import generic_wallbox
from custom_components.eos_energiezentrale.energy.sdk import device_io
from custom_components.eos_energiezentrale.flow.detect import WALLBOX, DeviceRecord, EntityRecord, detect, norm

from helpers.common import NOW
from helpers.plugins import EntityHA, row

# Names of the integration (translations of Home Assistant 2026.12).
NAMES = {
    'de': {'power': 'Leistung', 'status': 'Zustand des Ladegeräts', 'enable': 'Wird geladen', 'current': 'Strombegrenzung',
           'phase': 'Leistung Phase {}', 'energy': 'Vorgangsenergie', 'duration': 'Vorgangsdauer'},
    'en': {'power': 'Power', 'status': 'Charger state', 'enable': 'Charging', 'current': 'Current limit',
           'phase': 'Phase {} power', 'energy': 'Session energy', 'duration': 'Session duration'},
}


def charger(language):
    """The device and its entities, and the entity id of each field the generic wallbox needs."""
    names = NAMES[language]
    rows = [('sensor', 'power', 'kW', names['phase'].format(phase)) for phase in 'ABC']
    rows += [('sensor', 'energy', 'kWh', names['energy']), ('sensor', 'duration', 'min', names['duration'])]
    fields = {'power': ('sensor', 'power', 'kW'), 'status': ('sensor', 'enum', None),
              'enable': ('switch', None, None), 'current': ('number', 'current', 'A')}
    rows += [(*kind, names[key]) for key, kind in fields.items()]
    entities = [EntityRecord(f'{domain}.shelly_{norm(name)}', 'box', 'shelly', device_class, unit, f'Shelly {name}')
                for domain, device_class, unit, name in rows]
    ids = {key: f'{kind[0]}.shelly_{norm(names[key])}' for key, kind in fields.items()}
    return [DeviceRecord('box', 'Shelly', 'Shelly', 'Top AC Portable EV Charger')], entities, ids


def driver(status='charger_insert', power=0, enabled='off'):
    _, _, ids = charger('en')
    ha = EntityHA({ids['power']: row(power, 'kW'), ids['status']: row(status), ids['enable']: row(enabled),
                   ids['current']: row(16, 'A', step=1, min=6, max=16), 'sensor.phases': row(3)})
    box = WALLBOX_DRIVERS['generic'](ha, {**ids, 'phases': 'sensor.phases', 'phase_switching': False})
    return box, ha, ids


@pytest.mark.parametrize('language', NAMES)
def test_the_charger_is_found_as_a_wallbox_with_its_total_power_and_controls(language):
    devices, entities, ids = charger(language)
    (wallbox,) = detect(devices, entities, registries={'wallbox': WALLBOX_DRIVERS})[WALLBOX]
    assert (wallbox.plugin, wallbox.values) == ('generic', ids)


@pytest.mark.parametrize('reported, expected', [
    ('charger_free', 'disconnected'), ('charger_insert', 'connected'), ('charger_wait', 'connected'),
    ('charger_pause', 'connected'), ('charger_complete', 'connected'), ('charger_end', 'connected'),
    ('charger_charging', 'charging'), ('charger_fault', 'error'), ('charger_free_fault', 'error'),
    ('charger_error', 'error'), ('charger_new', 'unknown')])
def test_every_state_of_the_charger_is_known_without_a_mapping_of_the_user(reported, expected):
    box, ha, _ = driver(reported)
    assert box.read(ha.rows, NOW).status == expected


def test_power_in_kilowatts_and_a_start_and_a_stop_at_the_wanted_current():
    box, ha, ids = driver()
    state = box.read(ha.rows, NOW)
    assert (state.watts, state.enabled, state.phases, state.amps, state.maximum) == (0, False, 3, 16, 16)
    box.charge(8, state)
    assert ha.commands == [(ids['current'], 8), (ids['enable'], True)]
    ha.rows[ids['status']] = row('charger_charging')
    ha.rows[ids['power']] = row(5.5, 'kW')
    state = box.read(ha.rows, NOW)
    assert (state.watts, state.status, state.charging) == (5500, 'charging', True)
    box.pause(state)
    assert ha.commands[-1] == (ids['enable'], False)


def test_a_charger_waiting_for_the_vehicle_counts_as_released_and_gets_no_second_start():
    # Its switch goes off by itself after about ten seconds; it still starts when the vehicle is ready.
    box, ha, _ = driver('charger_wait')
    state = box.read(ha.rows, NOW)
    assert (state.enabled, state.status) == (True, 'connected')
    box.charge(16, state)
    assert ha.commands == []


def test_a_waiting_charger_is_switched_on_before_off_because_it_ignores_a_repeated_off():
    box, ha, ids = driver('charger_wait')
    box.pause(box.read(ha.rows, NOW))
    assert ha.commands == [(ids['enable'], True), (ids['enable'], False)]


def test_a_waiting_charger_whose_switch_is_still_on_is_only_switched_off():
    box, ha, ids = driver('charger_wait', enabled='on')
    box.pause(box.read(ha.rows, NOW))
    assert ha.commands == [(ids['enable'], False)]


@pytest.mark.parametrize('status', ['charger_insert', 'charger_end', 'charger_free'])
def test_a_stopped_charger_gets_no_command(status):
    box, ha, _ = driver(status)
    state = box.read(ha.rows, NOW)
    assert state.enabled is False
    box.pause(state)
    assert ha.commands == []


def test_a_charger_that_starts_to_wait_after_the_reading_is_switched_off_as_well():
    box, ha, ids = driver('charger_insert')
    state = box.read(ha.rows, NOW)
    ha.rows[ids['status']] = row('charger_wait')
    box.pause(state)
    assert ha.commands == [(ids['enable'], True), (ids['enable'], False)]


@pytest.fixture
def no_wait(monkeypatch):
    """A missing confirmation is noticed at once instead of after some seconds."""
    def confirmed(ha, entity, matches, timeout=5):
        return device_io_confirmed(ha, entity, matches, timeout=0)
    device_io_confirmed = device_io.confirmed_state
    monkeypatch.setattr(device_io, 'confirmed_state', confirmed)
    monkeypatch.setattr(generic_wallbox, 'confirmed_state', confirmed)


@pytest.mark.parametrize('failure', [None, TimeoutError('no answer'), HomeAssistantError('device error')])
def test_the_off_follows_an_on_that_fails_or_is_not_confirmed(no_wait, monkeypatch, failure):
    box, ha, ids = driver('charger_wait')
    state = box.read(ha.rows, NOW)
    switch = ha.set

    def unanswered(entity, value):
        ha.commands.append((entity, value))
        if value and failure is not None:
            raise failure
    monkeypatch.setattr(ha, 'set', unanswered)
    for _ in range(3):
        # Without an answer the stop is an error, never a success.
        with pytest.raises(ValueError):
            box.pause(state)
    assert ha.commands == [(ids['enable'], True)] + 3 * [(ids['enable'], False)]
    # The start arrives late; the next stop ends it.
    monkeypatch.setattr(ha, 'set', switch)
    ha.rows[ids['enable']] = row('on')
    box.pause(state)
    assert ha.commands[-1] == (ids['enable'], False) and ha.rows[ids['enable']]['state'] == 'off'


def test_a_status_that_stays_waiting_does_not_switch_the_charger_in_every_cycle(monkeypatch):
    box, ha, ids = driver('charger_wait')
    now = [1000.0]
    monkeypatch.setattr(generic_wallbox, 'monotonic', lambda: now[0])
    both = [(ids['enable'], True), (ids['enable'], False)]
    for _ in range(4):
        box.pause(box.read(ha.rows, NOW))
        now[0] += 5
    assert ha.commands == both
    now[0] += generic_wallbox.END_WAITING_GAP_S
    box.pause(box.read(ha.rows, NOW))
    assert ha.commands == 2 * both


@pytest.fixture
def stop_waiting(monkeypatch, caplog):
    """Stop the charger again after the gap; returns the levels logged by that stop."""
    caplog.set_level(logging.INFO, logger=generic_wallbox.__name__)
    now = [1000.0]
    monkeypatch.setattr(generic_wallbox, 'monotonic', lambda: now[0])

    def stop(box, ha):
        caplog.clear()
        now[0] += generic_wallbox.END_WAITING_GAP_S
        box.pause(box.read(ha.rows, NOW))
        return [record.levelname for record in caplog.records if record.name == generic_wallbox.__name__]
    return stop


def test_ending_the_waiting_is_logged_once_and_warned_about_once_if_it_does_not_help(stop_waiting):
    box, ha, _ = driver('charger_wait')
    assert [stop_waiting(box, ha) for _ in range(4)] == [['INFO'], ['WARNING'], [], []]


@pytest.mark.parametrize('between, expected', [
    ('charger_end', ['INFO']), ('charger_free', ['INFO']), ('unavailable', ['WARNING'])])
def test_a_new_waiting_is_logged_again_but_an_outage_does_not_end_it(stop_waiting, between, expected):
    box, ha, ids = driver('charger_wait')
    assert stop_waiting(box, ha) == ['INFO']
    ha.rows[ids['status']] = row(between)
    box.read(ha.rows, NOW)
    ha.rows[ids['status']] = row('charger_wait')
    assert stop_waiting(box, ha) == expected


def test_a_new_start_is_a_new_waiting_for_the_log(stop_waiting):
    box, ha, _ = driver('charger_wait')
    assert stop_waiting(box, ha) == ['INFO']
    box.charge(16, box.read(ha.rows, NOW))
    assert stop_waiting(box, ha) == ['INFO']


def test_a_normal_stop_and_shadow_mode_log_no_end_of_the_waiting(stop_waiting):
    box, ha, _ = driver('charger_charging', power=5.5, enabled='on')
    assert stop_waiting(box, ha) == []
    box, ha, _ = driver('charger_wait')
    ha.shadow = True
    assert [stop_waiting(box, ha) for _ in range(3)] == [[], [], []]


def test_a_new_start_can_be_stopped_at_once_although_the_waiting_was_just_ended():
    box, ha, ids = driver('charger_wait')
    box.pause(box.read(ha.rows, NOW))
    ha.rows[ids['status']] = row('charger_end')
    box.charge(16, box.read(ha.rows, NOW))
    # The charger waits again and its switch went off by itself.
    ha.rows[ids['status']], ha.rows[ids['enable']] = row('charger_wait'), row('off')
    ha.commands.clear()
    box.pause(box.read(ha.rows, NOW))
    assert ha.commands == [(ids['enable'], True), (ids['enable'], False)]


def test_a_confirmed_stop_is_not_repeated_but_a_waiting_charger_is_always_stopped():
    box, ha, ids = driver('charger_charging', power=5.5, enabled='on')
    box.pause(box.read(ha.rows, NOW))
    ha.rows[ids['status']], ha.rows[ids['power']] = row('charger_end'), row(0, 'kW')
    assert box.stop_due(box.read(ha.rows, NOW)) is False
    # Started by someone else: the switch may already be off, but the vehicle could start any time.
    ha.rows[ids['status']] = row('charger_wait')
    assert box.stop_due(box.read(ha.rows, NOW)) is True
