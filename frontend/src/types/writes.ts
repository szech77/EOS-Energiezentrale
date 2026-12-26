/** Report of the write monitor as the backend sends it (`request('writes')`). */

export type WritesPeriod = 'day' | 'month' | 'year'

export interface WritesDevice {
  readonly key: string
  readonly kind: 'battery' | 'wallbox' | 'appliance'
  readonly name: string | null
  /** Running number among the devices of the same kind. */
  readonly number: number
  /** False for a device that is no longer set up; its counts are kept. */
  readonly present: boolean
}

export interface Durability {
  readonly kind: 'ram' | 'cycles' | 'unknown'
  readonly cycles?: number
  readonly maker?: string
  readonly source_url?: string
  /** The plugin writes through a bridge that may serve other inverters too. */
  readonly indirect?: boolean
  readonly years?: number | null
}

export interface WritesRow {
  readonly setting: string
  readonly today: number
  readonly week: number
  readonly month: number
  readonly peak_hour: number
  readonly changed: number
  readonly per_year: number | null
  readonly complete_days: number
  readonly durability: Durability
}

export interface WritesCommand {
  readonly time: string
  readonly device: string
  readonly setting: string
  readonly value: boolean | number | string
}

export interface WritesReport {
  readonly status: 'ok' | 'locked' | 'unreadable'
  readonly period: WritesPeriod
  /** Selected date (YYYY-MM-DD, installation time zone). */
  readonly date: string
  readonly today: string
  readonly zone: string
  readonly devices: readonly WritesDevice[]
  readonly device: string | null
  /** Settings of the stacked bars, `other` for the rest. */
  readonly series: readonly string[]
  readonly bins: readonly { readonly start: string; readonly values: readonly number[] }[]
  readonly kpis: {
    readonly today: number
    readonly today_changed: number
    readonly average: number | null
    readonly average_days: number
    readonly best_day: { readonly date: string; readonly count: number } | null
    readonly best_hour: { readonly start: string; readonly count: number } | null
  }
  readonly rows: readonly WritesRow[]
  readonly recent: readonly WritesCommand[]
  readonly since: string | null
}
