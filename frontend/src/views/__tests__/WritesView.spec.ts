import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { backend } from '@/test/backend'
import { flush, languagePack, testContext } from '@/test/host'
import { mountWrites } from '@/test/mount'
import type { BackendRequest, PanelSnapshot } from '@/types/host'
import type { WritesReport } from '@/types/writes'
import { OTHER_COLOR, seriesColors, settingName } from '@/utils/writes'

const NOW = Date.parse('2026-11-18T12:00:00Z')
const MOUNT_ID = 'writes-root'
const DEYE = { cycles: 1_000_000, maker: 'Deye', source_url: 'https://akkudoktor.net/t/43283', volatile: ['remote_power'] }
let root: HTMLElement

beforeEach(() => {
  root = document.createElement('div')
  root.id = MOUNT_ID
  document.body.append(root)
})
afterEach(() => root.remove())

/** A storage watched for four days, with the same commands on each complete day, and a wallbox. */
function site() {
  const commands = [3, 2, 1].flatMap(day => [10, 20, 20].map(value => ({ device: 'battery:primary', setting: 'max_charge_current', value, hours_ago: day * 24 })))
  return {
    devices: [
      { key: 'battery:primary', name: null, days_ago: 4, durability: DEYE },
      { key: 'wallbox', name: 'Kombi', days_ago: 4 },
    ],
    commands: [
      ...commands,
      { device: 'battery:primary', setting: 'capacity_point_3', value: 80, hours_ago: 2 },
      { device: 'wallbox', setting: 'enable', value: true, hours_ago: 1 },
      { device: 'battery:primary', setting: 'remote_power', value: '-20 %' },
    ],
  }
}
type Site = 'full' | 'young' | 'empty'
// Every request the page sends in these tests, answered by the real backend in one call.
const SITES = {
  full: {
    ...site(),
    requests: [
      { period: 'day' }, { period: 'day', device: 'wallbox' }, { period: 'day', date: '2026-11-17' }, { period: 'month' },
      { period: 'year', date: '2026-11-17' }, { period: 'year', date: '2025-01-01' },
    ],
  },
  young: {
    devices: [{ key: 'battery:primary', durability: DEYE }],
    commands: [{ device: 'battery:primary', setting: 'work_mode', value: 'Selling first' }],
    requests: [{ period: 'day' }],
  },
  empty: { requests: [{ period: 'day' }] },
}
const REPORTS = new Map(backend<[Site, Record<string, string>, WritesReport][]>('writes', SITES, { now: NOW })
  .map(([name, values, report]) => [`${name} ${JSON.stringify(values)}`, report]))

async function open(name: Site = 'full', code: 'de' | 'en' | 'es' = 'de', answer?: (report: WritesReport) => WritesReport) {
  const request = vi.fn(async (_action: string, values: Record<string, unknown> = {}) => {
    const report = REPORTS.get(`${name} ${JSON.stringify(values)}`)
    if (!report) throw new Error(`No report for ${JSON.stringify(values)}`)
    return answer ? answer(report) : report
  }) as unknown as BackendRequest
  const context = testContext({ code, snapshot: { zone: 'Europe/Berlin' } as PanelSnapshot, request, now: NOW })
  const page = mountWrites(context, MOUNT_ID)
  await flush()
  const $ = <T extends Element = HTMLElement>(selector: string) => root.querySelector<T>(selector)
  const text = (selector: string) => $(selector)?.textContent?.replace(/\s+/g, ' ').trim() ?? ''
  const rows = (selector: string) => [...root.querySelectorAll(selector)].map(row => [...row.children].map(cell => cell.textContent?.replace(/\s+/g, ' ').trim() ?? ''))
  const click = async (selector: string) => {
    $(selector)?.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await flush()
  }
  return { request: vi.mocked(request), context, page, $, text, rows, click }
}

describe('write monitor page', () => {
  it('shows the busiest device with key figures, chart, table, durability and latest commands', async () => {
    const page = await open()
    expect(page.request).toHaveBeenCalledWith('writes', { period: 'day' })
    expect(page.$<HTMLSelectElement>('select')?.value).toBe('battery:primary')
    expect([...root.querySelectorAll('option')].map(option => option.textContent)).toEqual(['Speicher', 'Wallbox – Kombi'])
    const cards = page.rows('.kpis > div')
    expect(cards[0]).toEqual(['Heute', '2', 'davon 2 mit geändertem Wert'])
    expect(cards[1]).toEqual(['Durchschnitt pro Tag', '3', 'Volle Tage: 3'])
    expect(cards[2]?.slice(0, 2)).toEqual(['Stärkster Tag', '3'])
    expect(cards[3]?.slice(0, 2)).toEqual(['Stärkste Stunde', '3'])
    expect(root.querySelectorAll('.billing-chart rect, .chart-panel rect').length).toBeGreaterThan(0)
    expect(page.text('.series-legend')).toContain('Zielladestand Zeitfenster 3')
    const table = page.rows('.plan-panel tbody tr')
    const current = table.find(row => row[0] === 'Maximaler Ladestrom')
    expect(current?.slice(1, 7)).toEqual(['0', '9', '9', '3', '6', '1.095'])
    expect(current?.[7]).toContain('1.000.000 Änderungen je Einstellung laut Deye')
    expect(current?.[7]).toContain('Reicht bei diesem Tempo mehr als 100 Jahre.')
    expect(table.find(row => row[0] === 'Fernsteuerung: Leistung')?.[7]).toBe('Nicht dauerhaft gespeichert, kein Verschleiß (laut Deye)')
    // Deye writes to its own inverter here, so there is no note about other inverters.
    expect(page.text('.plan-panel')).not.toContain('anderer Wechselrichter')
    const link = page.$<HTMLAnchorElement>('.plan-panel a')
    expect([link?.href, link?.rel]).toEqual(['https://akkudoktor.net/t/43283', 'noopener noreferrer'])
    expect(page.rows('details tbody tr').slice(0, 2).map(row => row.slice(1))).toEqual([['Speicher', 'Fernsteuerung: Leistung', '-20 %'], ['Wallbox – Kombi', 'Laden ein und aus', 'Ein']])
  })

  it('switches the device and says when a maker gives no figure or data is too short', async () => {
    const page = await open()
    const select = page.$<HTMLSelectElement>('select')!
    select.value = 'wallbox'
    select.dispatchEvent(new Event('change'))
    await flush()
    expect(page.request).toHaveBeenLastCalledWith('writes', { period: 'day', device: 'wallbox' })
    expect(page.rows('.plan-panel tbody tr')[0]).toEqual(['Laden ein und aus', '1', '1', '1', '1', '1', '0', 'Hersteller nennt keine Zahl'])

    root.replaceChildren()
    const young = await open('young')
    expect(young.rows('.kpis > div')[1]).toEqual(['Durchschnitt pro Tag', '—', 'noch zu wenig Daten'])
    const row = young.rows('.plan-panel tbody tr')[0]
    expect(row?.[6]).toBe('noch zu wenig Daten')
    expect(row?.[7]).toContain('noch zu wenig Daten')
  })

  it('pages through days, months and years and opens a bar as its period', async () => {
    const page = await open()
    await page.click('.pbtn')
    expect(page.request).toHaveBeenLastCalledWith('writes', { period: 'day', date: '2026-11-17' })
    expect(page.$<HTMLButtonElement>('.pnav .btn')?.hidden).toBe(false)
    await page.click('.pnav .btn')
    expect(page.request).toHaveBeenLastCalledWith('writes', { period: 'day' })
    await page.click('.segctl button:nth-child(2)')
    expect(page.request).toHaveBeenLastCalledWith('writes', { period: 'month' })
    expect(page.text('.pnav b')).toBe('November 2026')
    page.page.store.drill('2026-11-17')
    await flush()
    expect(page.request).toHaveBeenLastCalledWith('writes', { period: 'day', date: '2026-11-17' })
    await page.click('.segctl button:nth-child(3)')
    await page.click('.pbtn')
    expect(page.request).toHaveBeenLastCalledWith('writes', { period: 'year', date: '2025-01-01' })
    expect(page.text('.chart-panel')).toContain('In diesem Zeitraum wurde nichts geschrieben.')
  })

  it('says once below the table that a figure through a bridge is the named maker’s', async () => {
    const through = (report: WritesReport): WritesReport => ({ ...report, rows: report.rows.map(row => (
      row.durability.kind === 'cycles' ? { ...row, durability: { ...row.durability, indirect: true } } : row)) })
    const page = await open('full', 'de', through)
    const current = page.rows('.plan-panel tbody tr').find(row => row[0] === 'Maximaler Ladestrom')
    expect(current?.[7]).toContain('1.000.000 Änderungen je Einstellung, Angabe von Deye')
    expect(page.text('.plan-panel').split('anderer Wechselrichter')).toHaveLength(2)
  })

  it.each(['de', 'en', 'es'] as const)('explains itself before the first command (%s)', async code => {
    const page = await open('empty', code)
    const texts = languagePack(code).messages
    expect(page.text('#writes h1')).toBe(texts['writes.title'])
    expect(page.text('.empty-state')).toBe(texts['writes.empty'])
    expect(page.$('select')).toBeNull()
    expect(page.$('.period')).toBeNull()
  })

  it.each(['locked', 'unreadable'] as const)('says when the counter file is %s', async status => {
    const page = await open('full', 'de', report => ({ ...report, status }))
    expect(page.text('.write-alert')).toBe(languagePack('de').messages[`writes.status_${status}`])
    // A locked file still shows what was counted; a damaged one shows only the warning.
    expect(page.$('.period') === null).toBe(status === 'unreadable')
    expect(page.$('.empty-state')).toBeNull()
  })

  it('says when the report cannot be loaded and loads again only after a minute', async () => {
    const request = vi.fn(async () => Promise.reject(new Error('private'))) as unknown as BackendRequest
    const context = testContext({ code: 'de', snapshot: { zone: 'Europe/Berlin' } as PanelSnapshot, request, now: NOW })
    mountWrites(context, MOUNT_ID)
    await flush()
    expect(root.textContent).toContain('Die Schreibbefehle konnten nicht geladen werden.')
    expect(root.textContent).not.toContain('private')

    root.replaceChildren()
    const page = await open()
    await page.page.store.load()
    expect(page.request).toHaveBeenCalledTimes(1)
    await page.page.store.load(true)
    expect(page.request).toHaveBeenCalledTimes(2)
  })
})

describe('write monitor names and colours', () => {
  const host = {
    t: (key: string, values: Record<string, unknown> = {}) => (languagePack('de').messages[key] ?? key).replace('{n}', String(values.n)).replace('{number}', String(values.number)),
    lookup: (key: string) => languagePack('de').messages[key],
    decimal: (value: number) => String(value),
  }

  it('names numbered settings and keeps unknown names as they are', () => {
    expect(settingName(host, 'grid_charge_point_6')).toBe('Netzladen Zeitfenster 6')
    expect(settingName(host, 'register_47999')).toBe('Register 47999')
    expect(settingName(host, 'something_new')).toBe('something_new')
    expect(settingName(host, 'other')).toBe('Übrige')
  })

  it('gives every series its own colour and a setting the same one everywhere', () => {
    const series = ['max_charge_current', 'max_grid_charge_current', 'work_mode', 'capacity_point_1', 'capacity_point_2', 'capacity_point_3', 'grid_charge', 'other']
    const colors = seriesColors(series)
    expect(new Set(Object.values(colors)).size).toBe(series.length)
    expect(colors.other).toBe(OTHER_COLOR)
    expect(seriesColors(['work_mode', 'max_charge_current']).work_mode).toBe(seriesColors(['work_mode']).work_mode)
  })
})
