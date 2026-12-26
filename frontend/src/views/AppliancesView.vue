<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import DeviceIcon from '@/components/overview/DeviceIcon.vue'
import { useHost } from '@/composables/useHost'
import type { Appliance, DeviceSnapshot } from '@/types/device'
import { RequestError } from '@/utils/bridge'
import { createFormat, isNumber } from '@/utils/format'

/**
 * Household appliances: create them, assign the Home Assistant entity that starts them and let EOS
 * plan their runs. The backend validates everything, decides about starts and describes the state.
 */
const props = defineProps<{ snapshot: DeviceSnapshot; toast: (message: string) => void }>()
const host = useHost()
const { t } = host
const format = createFormat(host, () => props.snapshot.zone)

const KINDS = ['dishwasher', 'washer', 'dryer', 'water_heater', 'pump', 'other'] as const
interface Choice { readonly entity: string; readonly name: string }
interface Choices {
  readonly control: readonly Choice[]
  readonly power: readonly Choice[]
  readonly release?: readonly Choice[]
  readonly state?: readonly Choice[]
  readonly switch?: readonly Choice[]
  /** The options of every selection that may start a program, and the program each appliance shows as chosen. */
  readonly programs?: Readonly<Record<string, readonly string[]>>
  readonly chosen?: Readonly<Record<string, string>>
  /** The names Home Assistant shows for the options of a selection; options without a name are not listed. */
  readonly labels?: Readonly<Record<string, Readonly<Record<string, string>>>>
}
interface Answer { readonly appliances: readonly Appliance[]; readonly choices: Choices }
type Operation = 'save' | 'remove' | 'schedule' | 'cancel' | 'start' | 'finish'

const appliances = computed(() => props.snapshot.appliances ?? [])
const unreadable = computed(() => props.snapshot.appliances_status === 'unreadable')
const busy = ref(false)
const choices = ref<Choices | null>(null)

// Requests ------------------------------------------------------------------------------------
const errors = reactive<Record<string, string>>({})
const message = ref('')
function explain(error: unknown) {
  const failure = error instanceof RequestError ? error : null
  const text = (failure?.reason && host.lookup(`appliances.error_${failure.reason}`)) || (error instanceof Error ? error.message : String(error))
  for (const field of failure?.fields ?? []) errors[field] = text
  return text
}
async function send(operation: Operation, value: unknown): Promise<boolean> {
  busy.value = true
  message.value = ''
  for (const field of Object.keys(errors)) delete errors[field]
  try {
    await host.request<Answer>('appliances', { [operation]: value })
    await host.refresh()
    return true
  } catch (error) {
    message.value = explain(error)
    if (!draft.value) props.toast(message.value)
    return false
  } finally {
    busy.value = false
  }
}
async function remove(item: Appliance) {
  if (globalThis.confirm(t('appliances.remove_confirm', { name: item.name }))) await send('remove', item.id)
}

// Form ----------------------------------------------------------------------------------------
interface Draft { id: string | null; name: string; kind: string; entity: string; power_entity: string; kwh: number | ''; hours: number | ''; window_start: string; window_end: string; repeat: string; auto: boolean; shadow: boolean; program: string; release_entity: string; state_entity: string; state_ready: string; state_running: string; power_switch: string }
const draft = ref<Draft | null>(null)
const form = ref<HTMLElement | null>(null)

async function edit(item?: Appliance) {
  for (const field of Object.keys(errors)) delete errors[field]
  message.value = ''
  draft.value = item
    ? { id: item.id, name: item.name, kind: item.kind, entity: item.entity, power_entity: item.power_entity, kwh: item.energy_wh / 1000, hours: item.duration_min / 60, window_start: item.window_start, window_end: item.window_end, repeat: item.repeat, auto: item.auto, shadow: item.shadow,
        program: item.program, release_entity: item.release_entity, state_entity: item.state_entity, state_ready: item.state_ready.join(', '), state_running: item.state_running.join(', '), power_switch: item.power_switch }
    : { id: null, name: '', kind: 'dishwasher', entity: '', power_entity: '', kwh: 1, hours: 3, window_start: '00:00', window_end: '00:00', repeat: 'request', auto: false, shadow: false,
        program: '', release_entity: '', state_entity: '', state_ready: '', state_running: '', power_switch: '' }
  await nextTick()
  form.value?.scrollIntoView?.({ block: 'nearest' })
  form.value?.querySelector<HTMLInputElement>('[name="name"]')?.focus()
  try {
    choices.value = (await host.request<Answer>('appliances', {})).choices
  } catch (error) {
    // The entity id can still be typed; the backend checks it.
    message.value = explain(error)
  }
}
const entityName = (entity: string, kind: 'control' | 'power' | 'release' | 'state' | 'switch') => choices.value?.[kind]?.find(item => item.entity === entity)?.name ?? ''
// The cards name the programs as Home Assistant does; the names come with the choices, which are read once for them.
watch(() => appliances.value.some(item => item.program), async wanted => {
  if (!wanted || choices.value) return
  try {
    choices.value = (await host.request<Answer>('appliances', {})).choices
  } catch {
    // Only the names are missing: the card shows the option as it is.
  }
}, { immediate: true })
// A selection starts a program: which one, what releases the start and what the state of the device says.
const isProgram = computed(() => draft.value?.entity.trim().startsWith('select.') ?? false)
const programs = computed(() => choices.value?.programs?.[draft.value?.entity.trim() ?? ''] ?? [])
// Only the display is translated: what is stored and sent stays the option itself, and one without a name is shown as it is.
const programName = (entity: string, option: string) => choices.value?.labels?.[entity.trim()]?.[option.trim()] ?? ''
// The program chosen on the appliance is the preset as long as none is entered.
function presetProgram() {
  const value = draft.value
  if (value && isProgram.value && !value.program.trim()) value.program = choices.value?.chosen?.[value.entity.trim()] ?? ''
}
const states = (text: string) => text.split(',').map(item => item.trim()).filter(Boolean)
const wholeDay = computed(() => draft.value !== null && draft.value.window_start === draft.value.window_end)

async function save() {
  const value = draft.value
  if (!value) return
  const saved = await send('save', {
    ...(value.id ? { id: value.id } : {}),
    name: value.name, kind: value.kind, entity: value.entity.trim(), power_entity: value.power_entity.trim(),
    // An empty or unreadable number is sent as 0, which the backend refuses with its field.
    energy_wh: isNumber(value.kwh) ? Math.round(value.kwh * 1000) : 0,
    duration_min: isNumber(value.hours) ? Math.round(value.hours * 60) : 0,
    window_start: value.window_start, window_end: value.window_end, repeat: value.repeat,
    auto: value.auto && value.entity.trim() !== '',
    shadow: value.shadow && value.entity.trim() !== '',
    // Only a selection has these; for a switch or a button they are not sent at all.
    ...(isProgram.value ? { program: value.program.trim(), release_entity: value.release_entity.trim(), state_entity: value.state_entity.trim(),
      state_ready: states(value.state_ready), state_running: states(value.state_running), power_switch: value.power_switch.trim() } : {}),
  })
  if (saved) {
    draft.value = null
    props.toast(t('appliances.saved'))
  } else {
    await nextTick()
    form.value?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus()
  }
}

// State ---------------------------------------------------------------------------------------
const stateText = (item: Appliance) => t(`appliances.state_${item.state}`, {
  start: format.whenDated(item.start), end: format.whenDated(item.end),
  earliest: format.whenDated(item.earliest), deadline: format.whenDated(item.deadline),
})
const summary = (item: Appliance) => [
  `${host.decimal(item.energy_wh / 1000, 2)} kWh`,
  t('appliances.hours', { hours: host.decimal(item.duration_min / 60, 2) }),
  item.window_start === item.window_end ? t('appliances.any_time') : `${item.window_start}–${item.window_end}`,
  t(`appliances.repeat_${item.repeat}`),
].join(' · ')
const controlText = (item: Appliance) => (item.entity ? t(item.auto ? 'appliances.auto_on' : 'appliances.auto_off', { entity: item.entity }) : t('appliances.no_entity'))
// Trial run: the start the appliance would have got, recorded instead of sent.
const shadowText = (item: Appliance) => (item.shadow_start
  ? t(item.shadow_start.program ? 'appliances.shadow_start_program' : 'appliances.shadow_start', {
    time: format.when(item.shadow_start.at), program: programName(item.entity, item.shadow_start.program) || item.shadow_start.program })
  : '')
const running = (item: Appliance) => item.state === 'starting' || item.state === 'running' || item.state === 'stopping'
// A start button cannot stop the appliance; its run can only be reported as finished.
const switched = (item: Appliance) => /^(switch|input_boolean)\./.test(item.entity)
const open = (item: Appliance) => item.state !== 'off' && item.state !== 'missed'
</script>

<template>
  <div class="page-top">
    <div><p class="eyebrow">{{ t('appliances.eyebrow') }}</p><h1>{{ t('nav.appliances') }}</h1></div>
    <button v-if="!draft && !unreadable" type="button" class="btn primary" data-appliance-action="add" @click="edit()">+ {{ t('appliances.add') }}</button>
  </div>
  <p class="footnote">{{ t('appliances.intro') }}</p>
  <a class="plan-link" href="#writes">{{ t('writes.link') }}</a>
  <p v-if="snapshot.appliances_status" class="appliance-alert" role="status">{{ t(`appliances.status_${snapshot.appliances_status}`) }}</p>

  <form v-if="draft" id="appliance-form" ref="form" class="appliance-form" novalidate @submit.prevent="save">
    <h2>{{ draft.id ? t('appliances.edit_title') : t('appliances.add') }}</h2>
    <div class="fields">
      <label>{{ t('appliances.name') }}<input v-model="draft.name" name="name" type="text" maxlength="40" required :aria-invalid="Boolean(errors.name)"><small v-if="errors.name" class="field-error">{{ errors.name }}</small></label>
      <label>{{ t('appliances.kind') }}
        <select v-model="draft.kind" name="kind"><option v-for="kind in KINDS" :key="kind" :value="kind">{{ t(`appliances.kind_${kind}`) }}</option></select>
      </label>
      <label>{{ t('appliances.energy') }}<input v-model="draft.kwh" name="energy_wh" type="number" min="0.001" max="50" step="any" required :aria-invalid="Boolean(errors.energy_wh)"><small v-if="errors.energy_wh" class="field-error">{{ errors.energy_wh }}</small></label>
      <label>{{ t('appliances.duration') }}<input v-model="draft.hours" name="duration_min" type="number" min="0.25" max="23" step="0.25" required :aria-invalid="Boolean(errors.duration_min)"><small v-if="errors.duration_min" class="field-error">{{ errors.duration_min }}</small></label>
      <label>{{ t('appliances.window_start') }}<input v-model="draft.window_start" name="window_start" type="time" required :aria-invalid="Boolean(errors.window_start)"><small v-if="errors.window_start" class="field-error">{{ errors.window_start }}</small></label>
      <label>{{ t('appliances.window_end') }}<input v-model="draft.window_end" name="window_end" type="time" required :aria-invalid="Boolean(errors.window_end)"><small v-if="errors.window_end" class="field-error">{{ errors.window_end }}</small><small v-else-if="wholeDay">{{ t('appliances.any_time') }}</small></label>
      <label>{{ t('appliances.repeat') }}
        <select v-model="draft.repeat" name="repeat"><option value="request">{{ t('appliances.repeat_request') }}</option><option value="daily">{{ t('appliances.repeat_daily') }}</option></select>
      </label>
    </div>
    <h3>{{ t('appliances.assignment') }}</h3>
    <div class="fields">
      <label>{{ t('appliances.entity') }}
        <input v-model="draft.entity" name="entity" type="text" list="appliance-control" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="switch.…" :aria-invalid="Boolean(errors.entity)">
        <small v-if="errors.entity" class="field-error">{{ errors.entity }}</small><small v-else>{{ entityName(draft.entity, 'control') || t('appliances.entity_info') }}</small>
      </label>
      <template v-if="isProgram">
        <label>{{ t('appliances.program') }}
          <input v-model="draft.program" name="program" type="text" list="appliance-programs" autocomplete="off" autocapitalize="none" spellcheck="false" :aria-invalid="Boolean(errors.program)" @focus="presetProgram">
          <small v-if="errors.program" class="field-error">{{ errors.program }}</small><small v-else>{{ programName(draft.entity, draft.program) || t('appliances.program_info') }}</small>
        </label>
        <label>{{ t('appliances.release_entity') }}
          <input v-model="draft.release_entity" name="release_entity" type="text" list="appliance-release" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="binary_sensor.…" :aria-invalid="Boolean(errors.release_entity)">
          <small v-if="errors.release_entity" class="field-error">{{ errors.release_entity }}</small><small v-else>{{ entityName(draft.release_entity, 'release') || t('appliances.release_info') }}</small>
        </label>
        <label>{{ t('appliances.program_state_entity') }}
          <input v-model="draft.state_entity" name="state_entity" type="text" list="appliance-state" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="sensor.…" :aria-invalid="Boolean(errors.state_entity)">
          <small v-if="errors.state_entity" class="field-error">{{ errors.state_entity }}</small><small v-else>{{ entityName(draft.state_entity, 'state') || t('appliances.program_state_info') }}</small>
        </label>
        <label>{{ t('appliances.power_switch') }}
          <input v-model="draft.power_switch" name="power_switch" type="text" list="appliance-switch" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="switch.…" :aria-invalid="Boolean(errors.power_switch)">
          <small v-if="errors.power_switch" class="field-error">{{ errors.power_switch }}</small><small v-else>{{ entityName(draft.power_switch, 'switch') || t('appliances.power_switch_info') }}</small>
        </label>
        <label>{{ t('appliances.program_states_ready') }}
          <input v-model="draft.state_ready" name="state_ready" type="text" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="ready" :aria-invalid="Boolean(errors.state_ready)">
          <small v-if="errors.state_ready" class="field-error">{{ errors.state_ready }}</small><small v-else>{{ t('appliances.states_info') }}</small>
        </label>
        <label>{{ t('appliances.program_states_running') }}
          <input v-model="draft.state_running" name="state_running" type="text" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="run, delayedstart" :aria-invalid="Boolean(errors.state_running)">
          <small v-if="errors.state_running" class="field-error">{{ errors.state_running }}</small>
        </label>
      </template>
      <label>{{ t('appliances.power_entity') }}
        <input v-model="draft.power_entity" name="power_entity" type="text" list="appliance-power" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="sensor.…" :aria-invalid="Boolean(errors.power_entity)">
        <small v-if="errors.power_entity" class="field-error">{{ errors.power_entity }}</small><small v-else>{{ entityName(draft.power_entity, 'power') || t('appliances.power_info') }}</small>
      </label>
    </div>
    <datalist id="appliance-control"><option v-for="item in choices?.control" :key="item.entity" :value="item.entity">{{ item.name }}</option></datalist>
    <datalist id="appliance-programs"><option v-for="item in programs" :key="item" :value="item">{{ programName(draft.entity, item) }}</option></datalist>
    <datalist id="appliance-release"><option v-for="item in choices?.release" :key="item.entity" :value="item.entity">{{ item.name }}</option></datalist>
    <datalist id="appliance-switch"><option v-for="item in choices?.switch" :key="item.entity" :value="item.entity">{{ item.name }}</option></datalist>
    <datalist id="appliance-state"><option v-for="item in choices?.state" :key="item.entity" :value="item.entity">{{ item.name }}</option></datalist>
    <datalist id="appliance-power"><option v-for="item in choices?.power" :key="item.entity" :value="item.entity">{{ item.name }}</option></datalist>
    <label class="check"><input v-model="draft.auto" name="auto" type="checkbox" :disabled="!draft.entity.trim()">{{ t('appliances.auto') }}</label>
    <p class="footnote">{{ t('appliances.auto_info') }}</p>
    <label class="check"><input v-model="draft.shadow" name="shadow" type="checkbox" :disabled="!draft.entity.trim() || draft.auto">{{ t('appliances.shadow') }}</label>
    <p class="footnote">{{ t('appliances.shadow_info') }}</p>
    <p v-if="message" class="field-error" role="alert">{{ message }}</p>
    <div class="status-actions">
      <button type="submit" class="btn primary" :disabled="busy">{{ t('settings.save') }}</button>
      <button type="button" class="btn ghost" data-appliance-action="close" :disabled="busy" @click="draft = null">{{ t('control.cancel') }}</button>
    </div>
  </form>

  <p v-if="!appliances.length && !draft && !unreadable" class="appliance-empty">{{ t('appliances.empty') }}</p>
  <div class="appliance-list">
    <article v-for="item in appliances" :key="item.id" class="appliance-card" :data-appliance="item.id" :data-state="item.state">
      <DeviceIcon :kind="item.kind" />
      <div class="appliance-text">
        <h2>{{ item.name }}</h2>
        <p class="appliance-state" role="status">{{ stateText(item) }}</p>
        <p v-if="item.error" class="field-error">{{ t('appliances.command_failed') }}</p>
        <p v-if="item.hint" class="appliance-alert" role="status" :data-hint="item.hint">{{ t(`appliances.hint_${item.hint}`) }}</p>
        <p v-if="item.advice" class="footnote" :data-advice="item.advice">{{ t(`appliances.advice_${item.advice}`) }}</p>
        <small>{{ summary(item) }}</small>
        <small v-if="item.program" data-program>{{ t('appliances.program_shown', { program: programName(item.entity, item.program) || item.program }) }}</small>
        <small>{{ controlText(item) }}</small>
        <small v-if="item.shadow_start" data-shadow-start>{{ shadowText(item) }}</small>
      </div>
      <div class="appliance-actions">
        <button v-if="!open(item)" type="button" class="btn primary" data-appliance-action="schedule" :disabled="busy" @click="send('schedule', item.id)">{{ t('appliances.schedule') }}</button>
        <button v-if="!running(item)" type="button" class="btn" :class="{ primary: item.state === 'due' }" data-appliance-action="start" :disabled="busy" @click="send('start', item.id)">{{ t(item.entity ? 'appliances.start' : 'appliances.report_start') }}</button>
        <button v-if="running(item)" type="button" class="btn" data-appliance-action="finish" :disabled="busy" @click="send('finish', item.id)">{{ t(switched(item) ? 'appliances.finish' : 'appliances.report_finish') }}</button>
        <template v-else>
          <button v-if="open(item)" type="button" class="btn ghost" data-appliance-action="cancel" :disabled="busy" @click="send('cancel', item.id)">{{ t('appliances.cancel') }}</button>
          <button type="button" class="btn ghost" data-appliance-action="edit" :disabled="busy" @click="edit(item)">{{ t('appliances.edit') }}</button>
        </template>
        <button v-if="item.state !== 'starting' && item.state !== 'running'" type="button" class="btn ghost" data-appliance-action="remove" :disabled="busy" @click="remove(item)">{{ t('appliances.remove') }}</button>
      </div>
    </article>
  </div>
</template>
