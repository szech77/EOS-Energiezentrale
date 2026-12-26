/** Names, colours and the chart model of the write monitor page. */
import type { Host } from '@/types/host'
import type { WritesCommand, WritesDevice, WritesReport } from '@/types/writes'
import type { BinGroup, ChartModel } from '@/utils/usageCharts'

/** Eight series colours that read on light and dark; "other" is grey. */
export const SERIES_COLORS = ['#f2c94c', '#55c7cb', '#5794f2', '#b877d9', '#ff9830', '#73bf69', '#f2495c', '#8ab8ff'] as const
export const OTHER_COLOR = '#8e8e8e'

/** Preferred colour of a setting, so it keeps it across devices and periods. */
const PREFERRED: Readonly<Record<string, number>> = {
  max_charge_current: 0, max_charge_power: 0, charge_power: 0, enable: 0, charge_limit: 0, power_switch: 0,
  max_discharge_current: 1, max_discharge_power: 1, discharge_power: 1, current: 1, discharge_limit: 1, program: 1,
  max_grid_charge_current: 2, grid_setpoint: 2, phases: 2, grid_charge: 2, switch: 2, grid_charging: 2,
  work_mode: 3, mode: 3, ess_mode: 3, remote_power: 3, charging_profile: 3, button: 3,
  solar_export_when_battery_full: 4, pv_limit: 4, remote_mode: 4, forcible_command: 4, grid_setpoint_volatile: 4,
  remote_timeout: 5, forcible_period: 5, storage_control_mode: 5, grid_discharge: 5,
  charge_discharge_rate: 6, forcible_charge_power: 6, remote_start: 6,
  remote_side: 7, remote_strategy: 7, rate_timeout: 7, meter_config: 7,
}

/** One colour per series: the preferred one, or the next free one in the order of the names. */
export function seriesColors(series: readonly string[]): Record<string, string> {
  const colors: Record<string, string> = {}
  const taken = new Set<number>()
  const names = series.filter(name => name !== 'other').sort()
  const hash = (name: string) => [...name].reduce((sum, letter) => (sum * 31 + letter.charCodeAt(0)) % 9973, 7)
  for (const name of names) {
    let index = PREFERRED[name] ?? hash(name) % SERIES_COLORS.length
    for (let step = 0; taken.has(index) && step < SERIES_COLORS.length; step++) index = (index + 1) % SERIES_COLORS.length
    taken.add(index)
    colors[name] = SERIES_COLORS[index] as string
  }
  if (series.includes('other')) colors.other = OTHER_COLOR
  return colors
}

type Text = Pick<Host, 't' | 'lookup' | 'decimal'>

export function settingName(host: Text, setting: string): string {
  if (setting === 'other') return host.t('writes.other')
  const direct = host.lookup(`writes.setting.${setting}`)
  if (direct) return direct
  const numbered = /^(.*)_(\d+)$/.exec(setting)
  if (numbered) {
    const [, name, number] = numbered as unknown as [string, string, string]
    if (name === 'register') return host.t('writes.register', { number })
    if (host.lookup(`writes.setting.${name}`)) return host.t(`writes.setting.${name}`, { n: number })
  }
  return setting
}

export function deviceName(host: Text, device: WritesDevice | undefined): string {
  if (!device) return ''
  const kind = host.t(`writes.kind.${device.kind}`)
  const label = device.name ? `${kind} – ${device.name}` : device.number > 1 ? `${kind} ${device.number}` : kind
  return device.present ? label : host.t('writes.former', { name: label })
}

export function commandValue(host: Text, value: WritesCommand['value']): string {
  if (typeof value === 'boolean') return host.t(value ? 'writes.on' : 'writes.off')
  return typeof value === 'number' ? host.decimal(value, 2) : value
}

const HEIGHT = 240
const LEFT = 44
const RIGHT = 12
const TOP = 18
const BOTTOM = 38

/** A tick step of 1, 2 or 5 times a power of ten that reaches `maximum` in four steps. */
function tickStep(maximum: number): number {
  const rough = maximum / 4
  const power = 10 ** Math.floor(Math.log10(Math.max(rough, 0.1)))
  return Math.max(1, [1, 2, 5, 10].map(factor => factor * power).find(step => step >= rough) ?? 10 * power)
}

function binLabel(report: WritesReport, start: string, locale: string): { label: string; date: string } {
  if (report.period === 'day') {
    const label = new Intl.DateTimeFormat(locale, { timeZone: report.zone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date(start))
    return { label, date: report.date }
  }
  const day = new Date(`${start}T12:00:00Z`)
  const label = report.period === 'year' ? new Intl.DateTimeFormat(locale, { month: 'short', timeZone: 'UTC' }).format(day) : String(day.getUTCDate())
  return { label, date: start }
}

/** Stacked bars per hour, day or month, one part per setting; null when nothing was written. */
export function writesChart(host: Text, report: WritesReport, locale: string, viewportWidth: number): ChartModel | null {
  const sums = report.bins.map(bin => bin.values.reduce((sum, value) => sum + value, 0))
  if (!report.bins.length || !sums.some(sum => sum > 0)) return null
  const colors = seriesColors(report.series)
  const width = Math.max(280, Math.min(1000, viewportWidth - 100))
  const step = tickStep(Math.max(1, ...sums))
  const maximum = step * 4
  const plot = HEIGHT - TOP - BOTTOM
  const y = (value: number) => TOP + ((maximum - value) / maximum) * plot
  const slot = (width - LEFT - RIGHT) / report.bins.length
  const barWidth = Math.max(1, slot * 0.7)
  const every = Math.max(1, Math.ceil(report.bins.length / (viewportWidth < 600 ? 5 : 10)))
  const groups: BinGroup[] = report.bins.map((bin, index) => {
    const { label, date } = binLabel(report, bin.start, locale)
    const x = LEFT + (index + 0.5) * slot
    let from = 0
    const shapes = bin.values.flatMap((value, part) => {
      if (!value) return []
      const to = from + value
      const shape = { x: x - barWidth / 2, y: y(to), width: barWidth, height: y(from) - y(to), color: colors[report.series[part] as string] as string }
      from = to
      return [shape]
    })
    const lines = bin.values.flatMap((value, part) => (value ? [`${settingName(host, report.series[part] as string)}: ${host.decimal(value, 0)}`] : []))
    const tooltip = [host.t('writes.tooltip', { time: label, count: host.decimal(sums[index] as number, 0) }), ...lines].join('\n')
    return { date, tooltip, title: true, shapes, hit: { x: x - slot / 2, y: TOP, width: slot, height: plot } }
  })
  return {
    width,
    height: HEIGHT,
    label: host.t('writes.chart'),
    left: LEFT,
    right: RIGHT,
    top: TOP,
    bottom: BOTTOM,
    axis: Array.from({ length: 5 }, (_, index) => ({ y: y(index * step), label: host.decimal(index * step, 0), strong: false })),
    areas: [],
    forecastLine: null,
    groups,
    labels: report.bins.flatMap((bin, index) => (index % every === 0 ? [{ x: LEFT + (index + 0.5) * slot, y: HEIGHT - 12, text: binLabel(report, bin.start, locale).label }] : [])),
    hover: null,
  }
}
