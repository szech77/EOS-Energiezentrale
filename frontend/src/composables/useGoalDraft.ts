import { computed, inject, ref, watch, type ComputedRef, type InjectionKey } from 'vue'
import type { Host } from '@/types/host'
import { RequestError } from '@/utils/bridge'
import type { ChargeGoal, GoalSchedule, VehicleData } from '@/types/car'

/** Editable copy of a goal; `open` only controls the editor and is never sent. */
export interface GoalDraft {
  id: string
  active: boolean
  schedule: GoalSchedule
  target_soc: number | ''
  departure_local: string
  departure_time: string
  weekdays: number[]
  holidays: boolean
  late: boolean
  open: boolean
}

/** The backend accepts at most this many goals per vehicle. */
export const MAX_GOALS = 32

const draftOf = (goal: ChargeGoal, open = false): GoalDraft => ({
  id: goal.id,
  active: goal.active,
  schedule: goal.schedule,
  target_soc: goal.target_soc,
  departure_local: goal.departure_local ?? '',
  departure_time: goal.departure_time ?? '07:30',
  weekdays: [...(goal.weekdays ?? [])],
  holidays: Boolean(goal.holidays),
  late: Boolean(goal.late),
  open,
})

/** Values the backend validates and saves (without UI state). */
export const goalValues = (draft: GoalDraft) => ({
  id: draft.id,
  active: draft.active,
  schedule: draft.schedule,
  target_soc: Number(draft.target_soc),
  departure_local: draft.departure_local,
  departure_time: draft.departure_time,
  holidays: draft.holidays,
  late: draft.late,
  weekdays: [...draft.weekdays].sort((a, b) => a - b),
})

const key = (rows: readonly GoalDraft[]) => JSON.stringify(rows.map(goalValues))

/**
 * Charging goals edited together and saved with one button.
 *
 * Without unsaved changes the list follows the backend (e.g. after a save or a change in the
 * settings); with changes a refresh keeps the user's edits. Another vehicle starts fresh.
 */
export function useGoalDraft(host: Host, vehicle: ComputedRef<VehicleData | null>) {
  const rows = ref<GoalDraft[]>([])
  const status = ref('')
  let counter = 0
  // The saved goals this draft was made from: the backend refuses to replace newer ones with it.
  const basis = ref<string | null>(null)
  const saved = computed(() => (vehicle.value?.charge_plan_view ?? []).map(goal => draftOf(goal)))
  const dirty = computed(() => key(rows.value) !== key(saved.value))
  const identity = computed(() => vehicle.value?.id ?? '')

  function reset() {
    basis.value = vehicle.value?.charge_plans_revision ?? null
    const open = new Set(rows.value.filter(row => row.open).map(row => row.id))
    // Copies: an edit must never change the saved state it is compared with.
    rows.value = saved.value.map(row => ({ ...row, weekdays: [...row.weekdays], open: open.has(row.id) }))
  }
  // The page mounts a new editor per vehicle; start with that vehicle's saved goals.
  reset()
  // Unsaved edits win over a refresh; an unedited list takes the new backend state.
  watch(saved, (_, previous) => {
    if (previous && key(rows.value) === key(previous)) reset()
  })
  const conflict = computed(() => dirty.value && basis.value !== null && basis.value !== (vehicle.value?.charge_plans_revision ?? null))

  return {
    rows,
    status,
    dirty,
    /** The goals were changed elsewhere since this draft was started. */
    conflict,
    /** Drop the draft and show the saved goals. */
    reload() {
      reset()
      status.value = ''
    },
    full: computed(() => rows.value.length >= MAX_GOALS),
    /** Saved backend state of a goal, for the summary (next departure, selection). */
    savedGoal: (id: string) => vehicle.value?.charge_plan_view?.find(goal => goal.id === id),
    changed(row: GoalDraft): boolean {
      const original = saved.value.find(item => item.id === row.id)
      return !original || key([row]) !== key([original])
    },
    add() {
      if (rows.value.length >= MAX_GOALS) return
      rows.value.push({
        id: `plan_${host.now()}_${++counter}`,
        active: true,
        schedule: 'weekly',
        target_soc: 80,
        departure_local: '',
        departure_time: '07:30',
        weekdays: [0, 1, 2, 3, 4],
        holidays: false,
        late: false,
        open: true,
      })
    },
    remove(id: string) {
      rows.value = rows.value.filter(row => row.id !== id)
    },
    async save() {
      const values: Record<string, unknown> = { charge_plans: rows.value.map(goalValues) }
      if (identity.value) values.vehicle_id = identity.value
      if (basis.value !== null) values.charge_plans_revision = basis.value
      const sent = key(rows.value)
      try {
        await host.request('settings', values)
        if (key(rows.value) === sent) rows.value = rows.value.map(row => ({ ...row, open: false }))
        await host.refresh()
        // After saving the backend state is authoritative again (normalised values, next departures);
        // what was edited meanwhile stays and starts from it.
        if (key(rows.value) === sent) reset()
        else basis.value = vehicle.value?.charge_plans_revision ?? null
        status.value = host.t('settings.saved')
      } catch (error) {
        status.value = error instanceof RequestError && error.reason === 'goals_conflict' ? host.t('plans.conflict')
          : error instanceof Error ? error.message : String(error)
      }
    },
  }
}

export type GoalDraftStore = ReturnType<typeof useGoalDraft>

/** The goal list of the editor; goal items edit their entry in this store. */
export const GOAL_DRAFT: InjectionKey<GoalDraftStore> = Symbol('eos-goal-draft')

export function useGoalDraftStore(): GoalDraftStore {
  const store = inject(GOAL_DRAFT)
  if (!store) throw new Error('Goal draft is not provided')
  return store
}
