/** Editing next to other windows, Home Assistant and a request on its way: nothing saved or typed gets lost. */
import { computed, shallowRef } from 'vue'
import { describe, expect, it } from 'vitest'
import { useGoalDraft } from '@/composables/useGoalDraft'
import { createAppStore } from '@/stores/app'
import { createSettingsStore, type SettingsSnapshot } from '@/stores/settings'
import { flush, testContext } from '@/test/host'
import { goal, vehicle } from '@/test/fixtures/car'
import type { VehicleData } from '@/types/car'
import type { Host, PanelSnapshot } from '@/types/host'
import { RequestError, type BridgeWindow } from '@/utils/bridge'

type Values = Record<string, unknown>
const daily = { schedule: 'off', battery_min_soc: 10, battery_max_soc: 90, reserve_w: 100 }
const costs = { pv_price_source: 'manual', pv_price_ct: 7, charge_efficiency: 0.95, discharge_efficiency: 0.95, capacity_wh: 10000, base_price_eur_month: 12,
  efficiency_source: 'eos', initial_price_ct: null, co2_factor_g: 380, base_price_history: [{ valid_from: '', period: 'month', amount_eur: 12 }] }

function settingsStore(request: (action: string, values: Values) => Promise<unknown>) {
  const snapshot = shallowRef({ settings: daily } as unknown as SettingsSnapshot)
  const context = testContext({ code: 'de', snapshot: { settings: daily } as unknown as PanelSnapshot, request: request as never, now: 0 })
  const store = createSettingsStore({ ...context, locale: context.getLocale } as unknown as Host, snapshot, { toast() {}, costsChanged() {} })
  store.sync()
  return { store, snapshot }
}
const answered = () => {
  let done: (value: unknown) => void = () => undefined
  return { promise: new Promise<unknown>(resolve => { done = resolve }), done: () => done({}) }
}

describe('settings', () => {
  it('send only the edited cost fields, so a change from another window stays', async () => {
    const sent: unknown[] = []
    const { store } = settingsStore(async (_, values) => { if (values['settings']) sent.push(values['settings']); return { settings: costs, pv_price_ct: 8.2 } })
    await store.ensureCost()
    store.cost['co2_factor_g'] = 350
    await store.save(() => true)
    expect(sent).toEqual([{ co2_factor_g: 350 }])
  })

  it('never store the shown EOS price as the manual price', async () => {
    for (const price of [8.2, null]) {
      const sent: unknown[] = []
      const { store } = settingsStore(async (_, values) => { if (values['settings']) sent.push(values['settings']); return { settings: { ...costs, pv_price_source: 'eos' }, pv_price_ct: price } })
      await store.ensureCost()
      store.cost['co2_factor_g'] = 350
      await store.save(() => true)
      expect(sent).toEqual([{ co2_factor_g: 350 }])
    }
  })

  it('keep what is typed while a save is on its way', async () => {
    const answer = answered()
    const { store, snapshot } = settingsStore(() => answer.promise)
    store.daily['battery_min_soc'] = 20
    const saving = store.save(() => true)
    store.daily['reserve_w'] = 300
    answer.done()
    await saving
    expect(store.dirty.value).toEqual([{ group: 'daily', key: 'reserve_w' }])
    snapshot.value = { settings: { ...daily, battery_min_soc: 20 } } as unknown as SettingsSnapshot
    store.sync()
    expect(store.daily['reserve_w']).toBe(300)
  })

  it('keep a cost field typed while a save is on its way', async () => {
    const answer = answered()
    const { store } = settingsStore((_, values) => (values['settings'] ? answer.promise : Promise.resolve({ settings: costs, pv_price_ct: null })))
    await store.ensureCost()
    store.cost['co2_factor_g'] = 350
    const saving = store.save(() => true)
    store.cost['pv_price_ct'] = 9
    answer.done()
    await saving
    expect(store.cost['pv_price_ct']).toBe(9)
    expect(store.dirty.value).toEqual([{ group: 'cost', key: 'pv_price_ct' }])
  })
})

describe('charging goals', () => {
  const car = (values: Partial<VehicleData> = {}) => vehicle('a', 'A', { charge_plan: null, charge_plan_view: [goal], charge_plans_revision: 'first', ...values })
  function goals(request: (values: Values) => Promise<unknown>, after: VehicleData = car()) {
    const shown = shallowRef(car())
    const host = { request: (_: string, values: Values) => request(values), t: (key: string) => key, now: () => 0, refresh: async () => { shown.value = after } } as unknown as Host
    return { draft: useGoalDraft(host, computed(() => shown.value)), shown }
  }

  it('keep an edit made while they are saved', async () => {
    const answer = answered()
    const { draft } = goals(() => answer.promise, car({ charge_plan_view: [{ ...goal, target_soc: 90 }], charge_plans_revision: 'second' }))
    draft.rows.value[0]!.target_soc = 90
    const saving = draft.save()
    draft.rows.value[0]!.departure_time = '09:15'
    answer.done()
    await saving
    expect(draft.rows.value[0]).toMatchObject({ target_soc: 90, departure_time: '09:15' })
    expect(draft.dirty.value).toBe(true)
    expect(draft.conflict.value).toBe(false)
  })

  it('name goals changed elsewhere and send which goals the draft was made from', async () => {
    const sent: Values[] = []
    const { draft, shown } = goals(async values => { sent.push(values); throw new RequestError('invalid', 'invalid_settings', 'settings', { reason: 'goals_conflict', fields: ['charge_plans'] }) })
    draft.rows.value[0]!.target_soc = 90
    expect(draft.conflict.value).toBe(false)
    shown.value = car({ charge_plan_view: [goal, { ...goal, id: 'other' }], charge_plans_revision: 'second' })
    await flush()
    expect(draft.conflict.value).toBe(true)
    await draft.save()
    expect(sent[0]?.['charge_plans_revision']).toBe('first')
    expect(draft.status.value).toBe('plans.conflict')
    draft.reload()
    expect(draft.rows.value.map(row => row.id)).toEqual(['morning', 'other'])
    expect(draft.conflict.value).toBe(false)
  })
})

describe('panel state', () => {
  it('is read again when a save asks for it during an earlier request', async () => {
    const origin = 'https://ha.example'
    const asked: { id: number; client: string }[] = []
    let listener: (event: MessageEvent) => void = () => undefined
    const parent = { postMessage: (message: unknown) => { asked.push(message as { id: number; client: string }) } }
    const view = { parent, location: { origin, href: `${origin}/?lang=de` }, addEventListener: (_: string, handler: typeof listener) => { listener = handler } }
    const app = createAppStore({ view: view as unknown as BridgeWindow & Window, clientId: 'c' })
    const answer = async (state: string) => {
      const message = asked.shift()!
      listener({ source: parent, origin, data: { channel: 'eos-energy-response', id: message.id, client: message.client, result: { live: {}, state } } } as unknown as MessageEvent)
      await flush()
    }
    const polled = app.host.refresh()
    let done = false
    const saved = Promise.all([app.host.refresh(), app.host.refresh()]).then(() => { done = true })
    expect(asked).toHaveLength(1)
    await answer('before the save')
    await polled
    expect(done).toBe(false)
    expect(asked).toHaveLength(1)
    await answer('after the save')
    await saved
    expect(app.snapshot.value).toMatchObject({ state: 'after the save' })
    expect(asked).toHaveLength(0)
  })
})
