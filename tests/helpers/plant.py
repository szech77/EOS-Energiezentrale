"""Shared test helper (site simulation); no tests are defined here."""
import datetime as datetimes
from datetime import timedelta
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.plugins.nrgkick import NRGkick
from custom_components.eos_energiezentrale.energy.sdk import device_io, entity_wallbox

from helpers.common import instruction, NOW
from helpers.shadow import ShadowSite

STORAGE, WALLBOX = Fronius.defaults, NRGkick.defaults
RATED_W = 4760


class PlantClock(datetimes.datetime):
    """The wallbox driver stamps its commands with the system time; here that is the simulated time."""
    current = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.current


class Plant:
    """House, PV, storage and wallbox that follow the entities the real controller writes.

    Every device obeys at once: car = current * phases * 230 V, the storage works by its mode and
    limits, grid = house + car + charge - discharge - PV. One cycle takes 5 s, as in operation.
    """

    def __init__(self, directory, **options):
        self.site = ShadowSite(directory, **options)
        self.ha, self.app, self.options = self.site.ha, self.site.app, self.site.options
        self.battery_plan, self.car_plan = ('IDLE', 1), ('IDLE', 0)
        self.threshold = None
        self.seconds, self.clock_offset, self.log = 0, 0, []
        # The wallbox reports a start only after this time, although it charges at once.
        self.start_report_s, self.started_at = 0, None
        # Age of the power reading of the wallbox.
        self.power_report_s, self.car_powers = 0, []

    def value(self, entity):
        state = self.ha.rows[entity]['state']
        try:
            return float(state)
        except ValueError:
            return state

    def plan(self, now):
        when = now - timedelta(minutes=5)
        battery = instruction(when, *self.battery_plan)
        plan = {'generated_at': now.isoformat(), 'instructions': [
            battery, {**instruction(when, *self.car_plan), 'resource_id': self.options['vehicle_resource']}]}
        if self.threshold is not None:
            battery['peak_shaving_threshold_w'] = self.threshold
            plan['id'] = 'plan-ohmrakel42@test'
        return plan

    def released(self):
        return self.started_at is not None or self.value(WALLBOX['enable']) == 'on'

    def report_start(self):
        """Show the release as the wallbox reports it now."""
        if self.started_at is not None:
            reported = self.seconds - self.started_at >= self.start_report_s
            self.ha.rows[WALLBOX['enable']]['state'] = 'on' if reported else 'off'

    def report_power(self, car, now):
        """Show the power as the wallbox measured it ``power_report_s`` ago."""
        self.car_powers.append((self.seconds, car, now.isoformat()))
        shown = [entry for entry in self.car_powers if entry[0] <= self.seconds - self.power_report_s]
        _, power, reported = (shown or self.car_powers)[-1 if shown else 0]
        self.ha.rows[WALLBOX['power']].update(state=str(power), last_reported=reported, last_updated=reported)

    def powers(self, house, pv):
        car = (self.value(WALLBOX['current']) * self.value(WALLBOX['phases']) * 230
               if self.released() else 0)
        net, mode, charge, discharge = house + car - pv, self.value(STORAGE['mode']), 0, 0
        if mode == 'Charge from Grid':
            charge = self.value(STORAGE['grid_charge'])
        elif net < 0:
            charge = min(RATED_W if mode == 'Auto' else self.value(STORAGE['pv_limit']), -net)
        elif mode != 'Block Discharging':
            discharge = min(RATED_W if mode == 'Auto' else self.value(STORAGE['discharge_limit']), net)
        return car, charge, discharge, net + charge - discharge

    def step(self, house, pv=0):
        """One cycle on the powers that follow from the commands so far; returns what it saw and wrote."""
        car, charge, discharge, grid = self.powers(house, pv)
        now = NOW + timedelta(seconds=self.seconds + self.clock_offset)
        self.ha.refresh(now)
        for entity, value in ((self.options['pv_entity'], pv), (self.options['house_entity'], house + car),
                              (self.options['grid_entity'], grid), (STORAGE['charge_power'], charge),
                              (STORAGE['discharge_power'], discharge), (WALLBOX['power'], car),
                              (WALLBOX['status'], 'charging' if car else 'connected')):
            self.ha.rows[entity]['state'] = str(value)
        self.report_start()
        self.report_power(car, now)
        self.app.config.eos.plan.return_value = self.plan(now)
        before = len(self.ha.writes)
        PlantClock.current = now
        with patch.object(entity_wallbox, 'datetime', PlantClock), patch.object(device_io, 'datetime', PlantClock):
            self.app.tick(now, self.seconds)
        row = {'seconds': self.seconds, 'car': car, 'charge': charge, 'discharge': discharge, 'grid': grid,
               'writes': self.ha.writes[before:]}
        for value in writes([row], WALLBOX['enable']):
            self.started_at = None if not value else self.seconds if self.started_at is None else self.started_at
        self.log.append(row)
        self.seconds += 5
        return row

    def run(self, seconds, house, pv=0):
        """Cycles for ``seconds``; ``house`` is a power or a function returning one per cycle."""
        return [self.step(house() if callable(house) else house, pv) for _ in range(seconds // 5)]


def writes(rows, entity):
    """The values written to ``entity``, in order."""
    return [value for row in rows for key, value in row['writes'] if key == entity]
