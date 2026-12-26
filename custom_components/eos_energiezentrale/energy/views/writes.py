"""Report of the write monitor for one device: chart, key figures, table and latest commands.

Sums are kept per UTC hour; days, months and years follow the installation time zone, so a day with a
time change has 23 or 25 bars. A yearly projection uses complete days only: the first watched day
and today are partial and would distort it.
"""
import calendar
from datetime import date, datetime, time, timedelta, timezone
import json

PERIODS = ('day', 'month', 'year')
# Most series of the chart; further settings are summed as ``other``.
SERIES = 8
OTHER = 'other'
# Complete days the average and the yearly projection look at.
AVERAGE_DAYS = 30
RECENT_DAYS = 30
KINDS = ('battery', 'wallbox', 'appliance')


def report_request(values, now, zone):
    """(period, selected date, wanted device) of a validated request."""
    if not isinstance(values, dict) or values.keys() - {'period', 'date', 'device'}:
        raise ValueError('Invalid report request')
    period = values.get('period', 'day')
    device = values.get('device')
    if period not in PERIODS or not (device is None or isinstance(device, str) and len(device) <= 200):
        raise ValueError('Invalid report period')
    try:
        selected = date.fromisoformat(values.get('date') or now.astimezone(zone).date().isoformat())
    except (ValueError, TypeError) as error:
        raise ValueError('Invalid report date') from error
    if not 2000 <= selected.year <= 2100:
        raise ValueError('Report date outside supported range')
    return period, selected, device


def _hour(day, zone):
    """UTC hour number at which the local day begins."""
    return int(datetime.combine(day, time(), zone).timestamp() // 3600)


def _local(hour, zone):
    return datetime.fromtimestamp(hour * 3600, zone)


def _devices(registry):
    rows, numbers = [], {}
    for key in sorted(registry, key=lambda key: (KINDS.index(_kind(key)), registry[key] is None, key)):
        kind = _kind(key)
        numbers[kind] = numbers.get(kind, 0) + 1
        entry = registry[key] or {}
        rows.append({'key': key, 'kind': kind, 'name': entry.get('name'), 'number': numbers[kind],
                     'present': registry[key] is not None, 'plugin': entry.get('plugin')})
    return rows


def _kind(key):
    kind = key.split(':', 1)[0]
    return kind if kind in KINDS else 'appliance'


def _durability(entry, setting, changed_per_year):
    """What the maker says about this setting; years only from a documented figure."""
    durability = (entry or {}).get('durability')
    if durability is not None and setting in durability.volatile:
        return {'kind': 'ram', 'maker': durability.maker, 'source_url': durability.source_url}
    if durability is None or not durability.cycles:
        return {'kind': 'unknown'}
    years = durability.cycles / changed_per_year if changed_per_year else None
    return {'kind': 'cycles', 'cycles': durability.cycles, 'maker': durability.maker,
            'source_url': durability.source_url, 'indirect': durability.indirect, 'years': years}


def _bins(period, selected, zone):
    """[(label start, first hour, end hour)] of the chart."""
    if period == 'day':
        first, end = _hour(selected, zone), _hour(selected + timedelta(days=1), zone)
        return [(_local(hour, zone).isoformat(), hour, hour + 1) for hour in range(first, end)]
    if period == 'month':
        start = selected.replace(day=1)
        days = [start + timedelta(days=index) for index in range(calendar.monthrange(start.year, start.month)[1])]
        return [(day.isoformat(), _hour(day, zone), _hour(day + timedelta(days=1), zone)) for day in days]
    months = [date(selected.year, month, 1) for month in range(1, 13)]
    ends = months[1:] + [date(selected.year + 1, 1, 1)]
    return [(first.isoformat(), _hour(first, zone), _hour(last, zone)) for first, last in zip(months, ends)]


def write_report(data, values, now, zone):
    """The panel's view of ``WriteMonitor.read`` for one request."""
    period, selected, _ = report_request(values, now, zone)
    today = now.astimezone(zone).date()
    device = data['device']
    hours = data['hours']
    by_day, by_hour, settings = {}, {}, {}
    for (hour, setting), (count, changed) in hours.items():
        day = _local(hour, zone).date()
        total = by_day.setdefault((day, setting), [0, 0])
        total[0] += count
        total[1] += changed
        by_hour[hour] = by_hour.get(hour, 0) + count
        settings[setting] = settings.get(setting, 0) + count

    ranked = sorted(settings, key=lambda name: (-settings[name], name))
    series = ranked if len(ranked) <= SERIES else ranked[:SERIES - 1] + [OTHER]
    bins = []
    for label, first, end in _bins(period, selected, zone):
        sums = [0] * len(series)
        for hour in range(first, end):
            for setting in ranked:
                counted = hours.get((hour, setting))
                if counted:
                    sums[series.index(setting) if setting in series else len(series) - 1] += counted[0]
        bins.append({'start': label, 'values': sums})

    since = data['since'].get(device)
    first_day = _local(since, zone).date() if since is not None else None
    # Complete days: after the first watched day and before today.
    start = max(first_day + timedelta(days=1), today - timedelta(days=AVERAGE_DAYS)) if first_day else today
    complete = max(0, (today - start).days)

    def sums(setting, first, last=today):
        rows = [value for (day, name), value in by_day.items() if name == setting and first <= day <= last]
        return sum(row[0] for row in rows), sum(row[1] for row in rows)

    entry = data['devices'].get(device)
    recent_from = _hour(today - timedelta(days=RECENT_DAYS - 1), zone)
    rows = []
    for setting in ranked:
        full = sums(setting, start, today - timedelta(days=1)) if complete else (0, 0)
        month = sums(setting, today - timedelta(days=29))
        peak = max((count for (hour, name), (count, _) in hours.items() if name == setting and hour >= recent_from),
                   default=0)
        rows.append({'setting': setting, 'today': sums(setting, today)[0],
                     'week': sums(setting, today - timedelta(days=6))[0], 'month': month[0], 'changed': month[1],
                     'peak_hour': peak, 'per_year': round(full[0] * 365 / complete) if complete else None,
                     'durability': _durability(entry, setting, full[1] * 365 / complete if complete else None),
                     'complete_days': complete})
    rows.sort(key=lambda row: (-row['month'], row['setting']))

    days = {}
    for (day, _setting), (count, _changed) in by_day.items():
        days[day] = days.get(day, 0) + count
    best_day = max(days.items(), key=lambda item: (item[1], item[0]), default=None)
    best_hour = max(by_hour.items(), key=lambda item: (item[1], item[0]), default=None)
    today_sums = [value for (day, _), value in by_day.items() if day == today]
    kpis = {'today': sum(value[0] for value in today_sums), 'today_changed': sum(value[1] for value in today_sums),
            'average': sum(count for day, count in days.items() if start <= day < today) / complete
            if complete else None, 'average_days': complete,
            'best_day': None if best_day is None else {'date': best_day[0].isoformat(), 'count': best_day[1]},
            'best_hour': None if best_hour is None
            else {'start': _local(best_hour[0], zone).isoformat(), 'count': best_hour[1]}}

    recent = [{'time': moment, 'device': key, 'setting': setting, 'value': json.loads(value)}
              for moment, key, setting, value in reversed(data['recent'])]
    return {'status': data['status'], 'period': period, 'date': selected.isoformat(), 'today': today.isoformat(),
            'zone': str(zone), 'devices': _devices(data['devices']), 'device': device, 'series': series,
            'bins': bins, 'kpis': kpis, 'rows': rows, 'recent': recent,
            'since': first_day.isoformat() if first_day else None}
