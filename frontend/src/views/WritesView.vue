<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import KpiCards from '@/components/device/KpiCards.vue'
import UsageChart from '@/components/usage/UsageChart.vue'
import { useViewport } from '@/composables/useViewport'
import { useWritesStore } from '@/stores/writes'
import type { Durability, WritesPeriod, WritesReport } from '@/types/writes'
import type { BinGroup } from '@/utils/usageCharts'
import { commandValue, deviceName, seriesColors, settingName, writesChart } from '@/utils/writes'

/**
 * Commands the integration sent to storage, wallbox and appliances: how often per setting, as a
 * chart, key figures, table and the latest commands. All counting and the projection come from
 * the backend; this page only formats them.
 */
const props = defineProps<{ /** Time of the panel snapshot; a newer one may reload the report. */ tick: number }>()
const store = useWritesStore()
const { host, period, report, loading, error } = store
const { t } = host
const viewport = useViewport()
const bin = ref<string | null>(null)

onMounted(() => void store.load())
watch(() => props.tick, () => void store.load())
watch([period, store.date, store.device], () => (bin.value = null))

const periods: readonly WritesPeriod[] = ['day', 'month', 'year']
const dayLabel = (date: string, options: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(host.locale(), { timeZone: 'UTC', ...options }).format(new Date(`${date}T12:00:00Z`))
const moment = (data: WritesReport, stamp: string, options: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(host.locale(), { timeZone: data.zone, ...options }).format(new Date(stamp))
const number = (value: number) => host.decimal(value, 0)

const range = computed(() => {
  const day = report.value?.date ?? store.date.value
  if (!day) return ''
  const options: Record<WritesPeriod, Intl.DateTimeFormatOptions> = { day: { dateStyle: 'long' }, month: { year: 'numeric', month: 'long' }, year: { year: 'numeric' } }
  return dayLabel(day, options[period.value])
})
const current = computed(() => {
  const data = report.value
  if (!data) return true
  const digits = { day: 10, month: 7, year: 4 }[period.value]
  return data.date.slice(0, digits) >= data.today.slice(0, digits)
})
const devices = computed(() => report.value?.devices ?? [])
const selected = computed(() => devices.value.find(device => device.key === report.value?.device))
const devicesByKey = computed(() => new Map(devices.value.map(device => [device.key, device])))
// A damaged counter file has nothing to show; the warning alone says why.
const stopped = computed(() => report.value?.status === 'unreadable')
const nothing = computed(() => report.value !== null && !report.value.recent.length && !report.value.rows.length)

const cards = computed(() => {
  const data = report.value
  if (!data) return []
  const { kpis } = data
  return [
    { title: t('writes.kpi_today'), value: number(kpis.today), context: t('writes.kpi_changed', { count: number(kpis.today_changed) }) },
    {
      title: t('writes.kpi_average'),
      value: kpis.average === null ? '—' : host.decimal(kpis.average, 1),
      context: kpis.average === null ? t('writes.too_little') : t('writes.kpi_days', { days: number(kpis.average_days) }),
    },
    { title: t('writes.kpi_best_day'), value: kpis.best_day ? number(kpis.best_day.count) : '—', context: kpis.best_day ? dayLabel(kpis.best_day.date, { dateStyle: 'medium' }) : '' },
    {
      title: t('writes.kpi_best_hour'),
      value: kpis.best_hour ? number(kpis.best_hour.count) : '—',
      context: kpis.best_hour ? moment(data, kpis.best_hour.start, { dateStyle: 'medium', timeStyle: 'short' }) : '',
    },
  ]
})

const chart = computed(() => (report.value ? writesChart(host, report.value, host.locale(), viewport.value.width) : null))
const colors = computed(() => seriesColors(report.value?.series ?? []))
const legend = computed(() => (report.value?.series ?? []).map(name => ({ label: settingName(host, name), color: colors.value[name] as string })))
const unit = computed(() => t(`writes.unit_${period.value}`))
const noReadout = () => ({ title: '', lines: [] })
const binHint = computed(() => bin.value ?? t(period.value === 'day' ? 'writes.bin_hint' : 'writes.bin_drill'))

function choose(group: BinGroup) {
  if (period.value === 'day') bin.value = group.tooltip
  else store.drill(group.date)
}

function life(durability: Durability, complete: number): string[] {
  if (durability.kind === 'unknown') return [t('writes.life_unknown')]
  const maker = durability.maker ?? ''
  if (durability.kind === 'ram') return [t('writes.life_ram', { maker })]
  const lines = [t(durability.indirect ? 'writes.life_indirect' : 'writes.life_cycles', { cycles: number(durability.cycles ?? 0), maker })]
  const years = durability.years
  if (!complete) lines.push(t('writes.too_little'))
  else if (years === null || years === undefined) lines.push(t('writes.life_unchanged'))
  else lines.push(years > 100 ? t('writes.life_long') : t('writes.life_years', { years: number(Math.max(1, Math.floor(years))) }))
  return lines
}

const rows = computed(() => (report.value?.rows ?? []).map(row => ({
  ...row,
  name: settingName(host, row.setting),
  year: row.per_year === null ? t('writes.too_little') : number(row.per_year),
  life: life(row.durability, row.complete_days),
})))
// One note per maker that names a figure or keeps settings in volatile memory.
const sources = computed(() => {
  const found = new Map<string, string>()
  for (const row of report.value?.rows ?? []) {
    const { maker, source_url: url } = row.durability
    if (maker && url) found.set(maker, url)
  }
  return [...found].map(([maker, url]) => ({ url, label: host.lookup(`writes.source_${maker.toLowerCase()}`) ?? maker }))
})
// Said once below the table: the figure is a maker's, but the plugin may drive other inverters too.
const indirect = computed(() => report.value?.rows.find(row => row.durability.indirect)?.durability.maker)
const recent = computed(() => {
  const data = report.value
  if (!data) return []
  return data.recent.map(command => ({
    time: moment(data, command.time, { dateStyle: 'short', timeStyle: 'medium' }),
    device: deviceName(host, devicesByKey.value.get(command.device)),
    setting: settingName(host, command.setting),
    value: commandValue(host, command.value),
  }))
})

function pick(event: Event) {
  store.selectDevice((event.target as HTMLSelectElement).value)
}
</script>

<template>
  <section id="writes">
    <a class="back" href="#overview">{{ t('nav.back') }}</a>
    <div class="page-top">
      <div><p class="eyebrow">{{ t('writes.eyebrow') }}</p><h1>{{ t('writes.title') }}</h1></div>
      <label v-if="devices.length" class="write-device">{{ t('writes.device') }}
        <select :value="report?.device ?? ''" @change="pick">
          <option v-for="device in devices" :key="device.key" :value="device.key">{{ deviceName(host, device) }}</option>
        </select>
      </label>
    </div>
    <p class="lead">{{ t('writes.lead') }}</p>
    <p class="footnote">{{ t('writes.note') }}</p>
    <p v-if="report && report.status !== 'ok'" class="write-alert" role="status">{{ t(`writes.status_${report.status}`) }}</p>
    <p role="status">{{ error ? t('writes.unavailable') : loading && !report ? t('writes.loading') : '' }}</p>

    <p v-if="nothing && !stopped" class="empty-state">{{ t('writes.empty') }}</p>
    <template v-else-if="report && !stopped">
      <div class="period">
        <div class="segctl" role="group" :aria-label="t('writes.period')">
          <button v-for="item in periods" :key="item" type="button" :aria-pressed="period === item" @click="store.selectPeriod(item)">{{ t(`billing.${item}`) }}</button>
        </div>
        <div class="pnav">
          <button type="button" class="pbtn" :aria-label="t('billing.previous')" @click="store.move(-1)">‹</button>
          <b aria-live="polite">{{ range }}</b>
          <button type="button" class="pbtn" :aria-label="t('billing.next')" :disabled="current" @click="store.move(1)">›</button>
          <button type="button" class="btn ghost" :hidden="current" @click="store.move('now')">{{ t('billing.current') }}</button>
        </div>
      </div>
      <KpiCards :cards="cards" />
      <section class="chart-panel">
        <div class="panel-heading">
          <h2>{{ t('writes.history') }}</h2>
          <span class="tag">{{ unit }}</span>
        </div>
        <div class="series-legend">
          <span v-for="item in legend" :key="item.label"><i :style="{ background: item.color }"></i>{{ item.label }}</span>
        </div>
        <UsageChart v-if="chart" :model="chart" :readout="noReadout" @bin="choose" />
        <p v-else class="empty-state">{{ t(rows.length ? 'writes.empty_period' : 'writes.empty_device') }}</p>
        <p v-if="chart" class="footnote write-hint" aria-live="polite">{{ binHint }}</p>
      </section>
      <section v-if="rows.length" class="plan-panel">
        <h2>{{ t('writes.table') }}<template v-if="selected"> · {{ deviceName(host, selected) }}</template></h2>
        <div class="write-scroll" tabindex="0" role="region" :aria-label="t('writes.table')">
          <table class="write-table settings">
            <thead>
              <tr>
                <th scope="col">{{ t('writes.col_setting') }}</th>
                <th scope="col">{{ t('writes.col_today') }}</th>
                <th scope="col">{{ t('writes.col_week') }}</th>
                <th scope="col">{{ t('writes.col_month') }}</th>
                <th scope="col">{{ t('writes.col_peak') }}</th>
                <th scope="col">{{ t('writes.col_changed') }}</th>
                <th scope="col">{{ t('writes.col_year') }}</th>
                <th scope="col" class="write-life">{{ t('writes.col_durability') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.setting">
                <th scope="row">{{ row.name }}</th>
                <td class="num" :data-label="t('writes.col_today')">{{ number(row.today) }}</td>
                <td class="num" :data-label="t('writes.col_week')">{{ number(row.week) }}</td>
                <td class="num" :data-label="t('writes.col_month')">{{ number(row.month) }}</td>
                <td class="num" :data-label="t('writes.col_peak')">{{ number(row.peak_hour) }}</td>
                <td class="num" :data-label="t('writes.col_changed')">{{ number(row.changed) }}</td>
                <td class="num" :data-label="t('writes.col_year')">{{ row.year }}</td>
                <td class="write-life"><span v-for="line in row.life" :key="line">{{ line }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="footnote">{{ t('writes.note_projection') }}</p>
        <p v-if="indirect" class="footnote">{{ t('writes.note_indirect', { maker: indirect }) }}</p>
        <p v-for="source in sources" :key="source.url" class="footnote"><a :href="source.url" target="_blank" rel="noopener noreferrer">{{ source.label }}</a></p>
      </section>
      <details v-if="recent.length" class="plan-panel">
        <summary>{{ t('writes.recent') }}</summary>
        <div class="write-scroll" tabindex="0" role="region" :aria-label="t('writes.recent')">
          <table class="write-table commands">
            <thead>
              <tr>
                <th scope="col">{{ t('writes.col_time') }}</th>
                <th scope="col">{{ t('writes.device') }}</th>
                <th scope="col">{{ t('writes.col_setting') }}</th>
                <th scope="col">{{ t('writes.col_value') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(command, index) in recent" :key="index">
                <td>{{ command.time }}</td>
                <td>{{ command.device }}</td>
                <td>{{ command.setting }}</td>
                <td class="num">{{ command.value }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
    </template>
  </section>
</template>
