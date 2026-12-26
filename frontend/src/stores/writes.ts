/** The write monitor page: selected device, period and date, and the loaded report. */
import { inject, shallowRef, type InjectionKey, type ShallowRef } from 'vue'
import type { Host } from '@/types/host'
import type { WritesPeriod, WritesReport } from '@/types/writes'

/** A shown report is reloaded at most this often while the page follows the panel refreshes. */
export const WRITES_MAX_AGE_MS = 60_000

export interface WritesStore {
  readonly host: Host
  readonly period: ShallowRef<WritesPeriod>
  /** Selected date (YYYY-MM-DD); null is today of the installation. */
  readonly date: ShallowRef<string | null>
  /** Selected device; null lets the backend pick the busiest one. */
  readonly device: ShallowRef<string | null>
  readonly report: ShallowRef<WritesReport | null>
  readonly loading: ShallowRef<boolean>
  readonly error: ShallowRef<boolean>
  selectPeriod(value: WritesPeriod): void
  selectDevice(key: string): void
  /** Step one period back or forward, or return to the current one. */
  move(step: -1 | 1 | 'now'): void
  /** Open a bar of a month or year chart as its day or month. */
  drill(date: string): void
  /** Load the selection; without force a report younger than WRITES_MAX_AGE_MS is kept. */
  load(force?: boolean): Promise<void>
}

export const WRITES_STORE: InjectionKey<WritesStore> = Symbol('eos-writes')

export function createWritesStore(host: Host): WritesStore {
  const period = shallowRef<WritesPeriod>('day')
  const date = shallowRef<string | null>(null)
  const device = shallowRef<string | null>(null)
  const report = shallowRef<WritesReport | null>(null)
  const loading = shallowRef(false)
  const error = shallowRef(false)
  let loadedKey: string | null = null
  let loadedAt = 0

  const selection = () => JSON.stringify([period.value, date.value, device.value])

  async function load(force = false): Promise<void> {
    const key = selection()
    if (loading.value || (!force && loadedKey === key && Date.now() - loadedAt < WRITES_MAX_AGE_MS)) return
    loading.value = true
    error.value = false
    try {
      const values = { period: period.value, ...(date.value ? { date: date.value } : {}), ...(device.value ? { device: device.value } : {}) }
      const result = await host.request<WritesReport>('writes', values)
      if (selection() === key) {
        report.value = result
        loadedKey = key
        loadedAt = Date.now()
      }
    } catch {
      // The panel bridge already reported the request; the page only says that it failed.
      if (selection() === key) {
        error.value = true
        if (loadedKey !== key) {
          report.value = null
          loadedKey = null
        }
      }
    } finally {
      loading.value = false
    }
    // The selection changed while loading: load what is shown now.
    if (selection() !== key) await load(true)
  }

  return {
    host,
    period,
    date,
    device,
    report,
    loading,
    error,
    selectPeriod(value) {
      if (period.value === value) return
      period.value = value
      void load(true)
    },
    selectDevice(key) {
      device.value = key
      void load(true)
    },
    move(step) {
      if (step === 'now') date.value = null
      else {
        const from = date.value ?? report.value?.today
        if (!from) return
        const cursor = new Date(`${from}T12:00:00Z`)
        if (period.value === 'day') cursor.setUTCDate(cursor.getUTCDate() + step)
        else if (period.value === 'month') cursor.setUTCMonth(cursor.getUTCMonth() + step, 1)
        else cursor.setUTCFullYear(cursor.getUTCFullYear() + step, 0, 1)
        date.value = cursor.toISOString().slice(0, 10)
      }
      void load(true)
    },
    drill(day) {
      if (period.value === 'day') return
      date.value = day
      period.value = period.value === 'year' ? 'month' : 'day'
      void load(true)
    },
    load,
  }
}

export function useWritesStore(): WritesStore {
  const store = inject(WRITES_STORE)
  if (!store) throw new Error('Writes store is not provided')
  return store
}
