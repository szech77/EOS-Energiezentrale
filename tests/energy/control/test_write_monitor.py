"""The write monitor: counting, storage, the report and that control is not affected by it."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.adapters import write_log
from custom_components.eos_energiezentrale.energy.control.fleet import FleetController
from custom_components.eos_energiezentrale.energy.control.write_monitor import WriteMonitor, stored_value, watch_controller
from custom_components.eos_energiezentrale.energy.sdk.contracts import WriteDurability
from custom_components.eos_energiezentrale.energy.views.writes import report_request, write_report

from helpers.common import DEFAULTS, NOW, temporary_project_directory
from helpers.shadow import ShadowSite

BERLIN = ZoneInfo('Europe/Berlin')
DEYE = WriteDurability(cycles=1_000_000, maker='Deye', source_url='https://akkudoktor.net/t/43283',
                       volatile=frozenset({'remote_power'}))


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


def monitor(directory, clock=None):
    return WriteMonitor(directory / 'writes.sqlite3', clock or Clock(NOW))


def report(source, now, zone=BERLIN, **values):
    _, _, device = report_request(values, now, zone)
    return write_report(source.read(lambda keys, totals: device), values, now, zone)


def test_each_command_is_counted_with_whether_its_value_changed(directory):
    source = monitor(directory)
    heard = source.watch('battery:primary', 'battery', None, 'deye_modbus', DEYE)
    for value in (10, 10.0, 20):
        heard('max_charge_current', value)
    source.flush()
    data = source.read()
    assert list(data['hours'].values()) == [(3, 2)] and data['status'] == 'ok'
    assert [value for *_, value in data['recent']] == ['10', '10', '20']


def test_the_counts_survive_a_restart_and_the_first_command_counts_as_changed(directory):
    first = monitor(directory)
    first.watch('wallbox', 'wallbox')('current', 16)
    first.flush()
    second = monitor(directory)
    second.watch('wallbox', 'wallbox')('current', 16)
    data = second.read()
    assert list(data['hours'].values()) == [(2, 2)] and len(data['recent']) == 2
    assert data['since'] == {'wallbox': int(NOW.timestamp() // 3600)}
    # Nothing new: nothing is written again, and reading twice does not add up.
    assert list(second.read()['hours'].values()) == [(2, 2)]


def test_values_are_stored_short_and_as_text():
    assert stored_value(16.0) == '16' and stored_value(10.5) == '10.5' and stored_value(True) == 'true'
    assert stored_value(math.nan) == '"nan"' and json.loads(stored_value(['a'])) == "['a']"
    assert len(json.loads(stored_value('x' * 500))) == 64


def test_old_sums_and_commands_are_removed(directory):
    clock = Clock(NOW - timedelta(days=write_log.RETENTION_DAYS + 2))
    source = monitor(directory, clock)
    heard = source.watch('wallbox', 'wallbox')
    heard('current', 6)
    source.flush()
    clock.now = NOW
    for index in range(write_log.RECENT + 20):
        heard('current', index)
    source.flush()
    data = source.read()
    assert sum(count for count, _ in data['hours'].values()) == write_log.RECENT + 20
    assert len(data['recent']) == write_log.RECENT and data['recent'][-1][3] == str(write_log.RECENT + 19)
    with closing(sqlite3.connect(source.log.path)) as db:
        assert db.execute('SELECT COUNT(*) FROM recent').fetchone()[0] == write_log.RECENT


def test_a_damaged_file_stops_only_the_monitor_and_is_left_as_it_is(directory, caplog):
    path = directory / 'writes.sqlite3'
    path.write_bytes(b'not a database' * 100)
    source = monitor(directory)
    heard = source.watch('wallbox', 'wallbox')
    heard('current', 6)
    source.flush()
    heard('current', 7)
    data = source.read()
    assert (source.status, data['status'], data['hours']) == ('unreadable', 'unreadable', {})
    assert path.read_bytes() == b'not a database' * 100
    assert caplog.text.count('write_monitor storage_unreadable') == 1
    assert report(source, NOW)['status'] == 'unreadable'


def test_a_locked_file_is_stored_later(directory, monkeypatch, caplog):
    monkeypatch.setattr(write_log, 'TIMEOUT_S', .05)
    caplog.set_level(logging.INFO)
    source = monitor(directory)
    heard = source.watch('wallbox', 'wallbox')
    heard('current', 6)
    source.flush()
    with closing(sqlite3.connect(source.log.path)) as other:
        other.execute('BEGIN EXCLUSIVE')
        heard('current', 7)
        source.flush()
        assert source.status == 'locked'
        assert [value for *_, value in source.read()['recent']] == ['7']
        other.rollback()
    heard('current', 8)
    data = source.read()
    assert data['status'] == 'ok' and sum(count for count, _ in data['hours'].values()) == 3
    assert [value for *_, value in data['recent']] == ['6', '7', '8']
    assert 'write_monitor storage_locked' in caplog.text and 'write_monitor storage_restored' in caplog.text


@pytest.mark.parametrize('day,hours', [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25), (date(2026, 6, 1), 24)])
def test_a_day_with_a_time_change_has_its_real_hours(directory, day, hours):
    start = datetime.combine(day, datetime.min.time(), BERLIN).astimezone(timezone.utc)
    clock = Clock(start)
    source = monitor(directory, clock)
    heard = source.watch('wallbox', 'wallbox')
    for hour in range(hours):
        clock.now = start + timedelta(hours=hour, minutes=30)
        heard('current', 6)
    result = report(source, clock.now, date=day.isoformat())
    assert [sum(item['values']) for item in result['bins']] == [1] * hours
    assert result['kpis']['best_day'] == {'date': day.isoformat(), 'count': hours}
    month = report(source, clock.now, period='month', date=day.isoformat())
    assert sum(month['bins'][day.day - 1]['values']) == hours and sum(sum(i['values']) for i in month['bins']) == hours
    year = report(source, clock.now, period='year', date=day.isoformat())
    assert len(year['bins']) == 12 and sum(year['bins'][day.month - 1]['values']) == hours


def filled(directory, days=4):
    """A storage watched from noon ``days`` ago with the same commands on every complete day."""
    now = datetime(2026, 5, 20, 10, tzinfo=timezone.utc)  # Noon in Berlin.
    clock = Clock(now - timedelta(days=days))
    source = monitor(directory, clock)
    heard = source.watch('battery:primary', 'battery', None, 'deye_modbus', DEYE)
    for _ in range(50):
        heard('max_charge_current', 5)  # The first, partial day must not distort the projection.
    for back in range(days - 1, -1, -1):
        clock.now = now - timedelta(days=back)
        for value in (10, 20, 20):
            heard('max_charge_current', value)
        heard('remote_power', back)
    return source, now


def test_the_projection_uses_complete_days_only(directory):
    source, now = filled(directory)
    result = report(source, now)
    rows = {row['setting']: row for row in result['rows']}
    current = rows['max_charge_current']
    # Three complete days with three commands each; two of them changed the value.
    assert (current['complete_days'], current['per_year']) == (3, 3 * 365)
    assert (current['today'], current['week'], current['month'], current['peak_hour']) == (3, 62, 62, 50)
    assert current['durability']['kind'] == 'cycles' and current['durability']['years'] == 1_000_000 / (2 * 365)
    assert rows['remote_power']['durability'] == {'kind': 'ram', 'maker': 'Deye',
                                                  'source_url': 'https://akkudoktor.net/t/43283'}
    assert (result['kpis']['average'], result['kpis']['average_days'], result['kpis']['today']) == (4, 3, 4)
    assert result['since'] == '2026-05-16'
    assert result['recent'][0] == {'time': now.isoformat(timespec='seconds'),
                                   'device': 'battery:primary', 'setting': 'remote_power', 'value': 0}


def test_without_a_complete_day_there_is_no_average_or_projection(directory):
    source, now = filled(directory, days=1)
    result = report(source, now)
    assert result['kpis']['average'] is None and result['kpis']['average_days'] == 0
    assert all(row['per_year'] is None and row['complete_days'] == 0 for row in result['rows'])


def test_makers_without_a_figure_get_none_and_small_settings_are_summed(directory):
    source = monitor(directory)
    heard = source.watch('battery:primary', 'battery', 'Garage', 'fronius', WriteDurability())
    for index in range(10):
        for _ in range(10 - index):
            heard(f'setting{index}', index)
    result = report(source, NOW + timedelta(days=3))
    assert result['series'] == [f'setting{index}' for index in range(7)] + ['other']
    assert {row['durability']['kind'] for row in result['rows']} == {'unknown'} and len(result['rows']) == 10
    month = report(source, NOW, period='month')
    assert month['bins'][NOW.astimezone(BERLIN).day - 1]['values'] == [10, 9, 8, 7, 6, 5, 4, 3 + 2 + 1]


def test_the_report_picks_the_busiest_device_and_keeps_removed_ones(directory):
    first = monitor(directory)
    old = first.watch('wallbox:old', 'wallbox')
    for _ in range(5):
        old('current', 6)
    first.flush()
    source = monitor(directory)
    source.watch('battery:primary', 'battery')('mode', 'Auto')
    result = report(source, NOW)
    assert result['device'] == 'wallbox:old'
    assert [(row['key'], row['present'], row['number']) for row in result['devices']] == [
        ('battery:primary', True, 1), ('wallbox:old', False, 1)]
    assert report(source, NOW, device='battery:primary')['rows'][0]['setting'] == 'mode'
    assert report(source, NOW, device='gone')['device'] == 'wallbox:old'
    empty = report(monitor(directory / 'none'), NOW)
    assert (empty['devices'], empty['device'], empty['rows'], empty['recent']) == ([], None, [], [])


@pytest.mark.parametrize('values', [
    None, {'unknown': 1}, {'period': 'week'}, {'date': '2026-13-01'}, {'date': '1999-01-01'}, {'device': 3},
    {'device': 'x' * 201},
])
def test_invalid_report_requests_are_rejected(values):
    with pytest.raises(ValueError):
        report_request(values, NOW, BERLIN)


def run(site, monitored=None):
    """A day of the real plugins with both areas on; returns everything sent to Home Assistant."""
    if monitored is not None:
        watch_controller(monitored, site.app)
    site.app.set_control(battery=True, vehicle=True)
    for offset, mode, battery in ((0, 'GRID_SUPPORT_IMPORT', 'IDLE'), (130, 'GRID_SUPPORT_IMPORT', 'GRID_SUPPORT_IMPORT'),
                                  (400, 'IDLE', 'SELF_CONSUMPTION'), (900, 'GRID_SUPPORT_IMPORT', 'PEAK_SHAVING')):
        site.app.config.eos.plan.return_value = site.plan(NOW + timedelta(seconds=offset), mode, battery=battery)
        now = NOW + timedelta(seconds=offset)
        site.ha.refresh(now)
        site.app.tick(now, offset)
    return site.ha.writes


def test_the_controller_sends_the_same_commands_with_and_without_the_monitor(directory):
    plain = run(ShadowSite(directory / 'plain'))
    assert plain
    source = monitor(directory)
    watched = ShadowSite(directory / 'watched')
    assert run(watched, source) == plain
    counted = sum(count for device in source.read()['devices'] for count, _ in
                  source.read(lambda keys, totals: device)['hours'].values())
    assert counted == len(plain)
    assert set(source.devices) == {'battery:primary', 'wallbox'}

    class Broken:
        def watch(self, *_args):
            def heard(*_):
                raise OSError('private-detail')
            return heard

    assert run(ShadowSite(directory / 'broken'), Broken()) == plain


def test_a_site_with_assigned_cars_counts_its_storage_and_every_wallbox(directory):
    # With cars the storage driver sits behind the shared site; the listener must reach it there.
    cars = {'vehicles': json.dumps([{'id': 'first', 'name': 'Car A', 'resource': DEFAULTS['vehicle_resource']}])}
    plain = run(ShadowSite(directory / 'plain', **cars))
    source = monitor(directory)
    watched = ShadowSite(directory / 'watched', **cars)
    assert isinstance(watched.app, FleetController)
    assert run(watched, source) == plain
    counted = {device: sum(count for count, _ in source.read(lambda keys, totals, device=device: device)['hours'].values())
               for device in source.read()['devices']}
    assert set(counted) == {'battery:primary', 'wallbox:first'}
    storage = set(watched.app.battery_driver.ids.values())
    assert counted['battery:primary'] == sum(entity in storage for entity, _ in plain) > 0
    assert sum(counted.values()) == len(plain)


def test_shadow_mode_is_not_counted(directory):
    source = monitor(directory)
    site = ShadowSite(directory / 'site')
    watch_controller(source, site.app)
    site.settings(fast=True)
    site.app.set_control(battery='shadow', vehicle='shadow')
    for seconds in (0, 134, 400):
        site.tick(seconds)
    assert site.ha.writes == [] and site.commands('vehicle')
    assert source.read()['hours'] == {} and source.read()['recent'] == []


def often(caplog):
    return [record.getMessage() for record in caplog.records if 'write_monitor frequent_writes' in record.getMessage()]


def test_a_storage_setting_commanded_more_than_48_times_a_day_is_logged_once(directory, caplog):
    source = monitor(directory)
    heard = source.watch('battery:primary', 'battery', 'Private Name', 'solarassistant', DEYE)
    caplog.set_level(logging.WARNING)
    for index in range(48):
        heard('max_charge_current', index)
    assert often(caplog) == []
    for index in range(20):
        heard('max_charge_current', index)
    assert len(often(caplog)) == 1
    message = often(caplog)[0]
    assert 'plugin=solarassistant' in message and 'setting=max_charge_current' in message
    assert 'Private Name' not in message
    # Every setting has its own count and warning; a repeated value counts as a command too.
    for _ in range(49):
        heard('grid_charge', True)
    assert len(often(caplog)) == 2 and 'setting=grid_charge' in often(caplog)[1]
    # A setting the inverter keeps in working memory wears nothing.
    for index in range(100):
        heard('remote_power', index)
    assert len(often(caplog)) == 2


def test_the_warning_counts_per_local_day_and_comes_again_on_the_next(directory, caplog):
    clock = Clock(datetime(2026, 11, 8, 22, 30, tzinfo=timezone.utc))  # 23:30 in Berlin
    source = WriteMonitor(directory / 'writes.sqlite3', clock, zone=BERLIN)
    heard = source.watch('battery:primary', 'battery', None, 'deye_modbus')
    caplog.set_level(logging.WARNING)

    def commands(count):
        for index in range(count):
            heard('max_charge_current', index)
        return len(often(caplog))

    assert commands(40) == 0
    clock.now += timedelta(hours=1)  # The next day in Berlin, still the 8th in UTC.
    assert commands(48) == 0
    assert commands(1) == 1
    clock.now += timedelta(days=1)
    assert commands(48) == 1
    assert commands(1) == 2


def test_only_storage_is_warned_about_not_wallboxes_or_appliances(directory, caplog):
    source = monitor(directory)
    caplog.set_level(logging.WARNING)
    for key, kind in (('wallbox', 'wallbox'), ('appliance:one', 'appliance'), ('battery:primary', 'battery')):
        heard = source.watch(key, kind, None, f'{kind}_plugin')
        for index in range(60):
            heard('current', index)
    assert [message for message in often(caplog) if 'plugin=battery_plugin' not in message] == []
    assert len(often(caplog)) == 1


def test_the_warning_goes_on_when_the_file_is_damaged(directory, caplog):
    path = directory / 'writes.sqlite3'
    path.write_bytes(b'not a database' * 100)
    source = monitor(directory)
    heard = source.watch('battery:primary', 'battery', None, 'deye_modbus')
    heard('current', 0)
    source.flush()
    assert source.status == 'unreadable'
    caplog.set_level(logging.WARNING)
    for index in range(48):
        heard('current', index)
    assert len(often(caplog)) == 1
