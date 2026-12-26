"""Generic wallbox: HA entities/helpers drive HA automations or hardware entities.

Only the charging power and a status or plug sensor are needed. Without the entities for the
release, the current and the phases the wallbox is measured and planned by EOS but never
controlled (``features.control`` is off): no command is sent and no control entity is missed.
"""
import logging
from dataclasses import replace
from time import monotonic

from ..sdk import (
    EntityWallbox, Measurement, PluginField, PluginInfo, PluginParameterError, UnsupportedFeature, WallboxFeatures,
    confirmed_state, entity_reading, instant, number, parameters, plugin_operation,
)

_LOGGER = logging.getLogger(__name__)

CONTROLS = ("enable","current","phases")
# Reported status -> normalized status. The ``charger_`` states are those of the Shelly EV charger
# ("Top AC Portable") in the Home Assistant integration ``shelly``.
STATUS_MAP = {
    **{status:status for status in ("connected","charging","disconnected","wakeup","error")},
    "charger_free":"disconnected","charger_insert":"connected","charger_wait":"connected",
    "charger_pause":"connected","charger_complete":"connected","charger_end":"connected",
    "charger_charging":"charging","charger_fault":"error","charger_free_fault":"error","charger_error":"error",
}
# Released and waiting for the vehicle, whatever the switch says: the Shelly EV charger turns its
# switch off after about ten seconds, but still starts by itself as soon as the vehicle is ready.
WAITING = frozenset({"charger_wait"})
# Least time between two attempts to end the waiting: each one releases the charge for a moment, and
# the reported status may follow late.
END_WAITING_GAP_S = 30


class GenericWallbox(EntityWallbox):
    # When the waiting of a charger was last ended (monotonic).
    waiting_ended_at = None
    # Attempts to end the current waiting, for the log.
    waiting_attempts = 0
    info = PluginInfo("generic","Generic Home Assistant wallbox","wallbox")
    configuration = (
        PluginField("power","Charging power",domains=("sensor",)),
        PluginField("status","Wallbox status",required=False,default="",domains=("sensor","input_select")),
        PluginField("plugged","Plug connected",required=False,default="",domains=("binary_sensor","input_boolean")),
        PluginField("enable","Charge enable",required=False,default="",domains=("switch","input_boolean")),
        PluginField("current","Charging current (A)",required=False,default="",domains=("number","input_number")),
        PluginField("phases","Phase count",required=False,default="",domains=("number","input_number","select","input_select","sensor")),
        PluginField("phase_feedback","Actual phase count (required with phase helpers)",required=False,default="",domains=("sensor","number","select")),
        PluginField("phase_switching","Supports phase switching","boolean",default=True),
        PluginField("status_map","Status mapping","json",default=STATUS_MAP),
        # Some wallboxes report the SoC of any connected vehicle, guests included.
        PluginField("soc","Vehicle SoC reported by the wallbox (%)",required=False,default="",domains=("sensor",)),
    )

    def __init__(self,ha,params):
        values = parameters(self.configuration,params)
        if not values["status"] and not values["plugged"]:
            raise PluginParameterError("A status or plug sensor is required",'status')
        given = [key for key in CONTROLS if values[key]]
        # All three or none: a wallbox that is released without a known current cannot be planned.
        if given and len(given)<len(CONTROLS):
            raise PluginParameterError("Release, current and phases belong together",next(key for key in CONTROLS if not values[key]))
        self.controlled = bool(given)
        switching = self.controlled and values["phase_switching"]
        if switching and values["phases"].startswith('sensor.'):
            raise PluginParameterError("Phase switching requires a writable phase entity",'phases')
        if switching and values["phases"].split('.')[0] in {"input_number","input_select"} and not values["phase_feedback"]:
            raise PluginParameterError("Phase helpers require an actual hardware phase feedback entity",'phase_feedback')
        self.ha = ha
        self.ids = {key:values[key] or "" for key in ("power","status","plugged","enable","current","phases","phase_feedback")}
        self.features = WallboxFeatures(phase_switching=switching,control=self.controlled)
        self.status_map = {str(key).strip().lower():value for key,value in values["status_map"].items()}
        if any(value not in {"connected","charging","wakeup","disconnected","unknown","unavailable","error"} for value in self.status_map.values()):
            raise PluginParameterError("Invalid normalized wallbox status",'status_map')
        self.zero_sample = self.zero_after = self.phase_requested = None
        self.soc_entity = values["soc"]
        if self.soc_entity:
            self.measurement_keys = ("car","car_soc")

    def _read(self,states,now):
        self._source_problems={}
        self._control_problems=[]
        entity_reading(self,states,now,'power','power',120,('car',))
        for key in ('enable','current','status','plugged','phases','phase_feedback'):
            entity=self.ids[key]
            if not entity: continue
            row=states.get(entity,{})
            value=row.get('state')
            reason=('entity_missing' if entity not in states else 'state_unavailable' if value in (None,'unknown','unavailable') else None)
            if reason is None:
                if key in {'enable','plugged'} and value not in {'on','off'}: reason='invalid_value'
                elif key=='status' and self.status_map.get(str(value).strip().lower(),'unknown')=='unknown': reason='status_unmapped'
                elif key=='current' and row.get('attributes',{}).get('unit_of_measurement')!='A': reason='unit_invalid'
                elif key=='current' and number(value) is None: reason='invalid_value'
                elif key in {'phases','phase_feedback'} and number(value) not in (1,3): reason='invalid_value'
            if reason: self._control_problems.append({'parameter':key,'reason':reason})
        state = super()._read(states,now)
        if state.status not in WAITING and self.status_map.get(state.status,"unknown") not in {"unknown","unavailable"}:
            self.waiting_attempts = 0
        if not self.controlled:
            # Measured only: the status or plug sensor says whether a vehicle is connected.
            raw = states.get(self.ids["status"],{}).get("state","") if self.ids["status"] else ""
            state = replace(state,status=str(raw).strip().lower(),enabled=False)
        elif states.get(self.ids["enable"],{}).get("state") not in {"on","off"}:
            return replace(state,status="unknown")
        elif state.status in WAITING:
            state = replace(state,enabled=True)
        if states.get(self.ids["current"],{}).get("attributes",{}).get("unit_of_measurement") != "A":
            state = replace(state,amps=None)
        if self.ids["phase_feedback"]:
            actual = number(states.get(self.ids["phase_feedback"],{}).get("state"))
            state = replace(state,phases=int(actual) if actual in (1,3) else None)
        status = self.status_map.get(state.status,"unknown")
        if self.ids["plugged"]:
            plug = states.get(self.ids["plugged"],{}).get("state")
            if plug == "off": status = "disconnected"
            elif plug != "on": status = "unknown"
            elif not self.ids["status"]: status = "charging" if (state.enabled or not self.controlled) and (state.watts or 0)>500 else "connected"
        if self.soc_entity:
            row = states.get(self.soc_entity,{})
            value = number(row.get("state")) if row.get("attributes",{}).get("unit_of_measurement") == "%" else None
            stamp = instant(row.get("last_reported") or row.get("last_updated"))
            # Only while a vehicle is plugged in does the value belong to it.
            plugged = status in {"connected","charging","wakeup"}
            state = replace(state,measurements={"car_soc":Measurement(value if plugged else None,stamp if plugged else None)})
        return replace(state,status=status)

    @plugin_operation('pause')
    def _pause(self,state):
        # Nothing was released by a wallbox that is only measured.
        if not self.controlled: return
        if self._ignores_off(): self._end_waiting()
        super()._pause(state)

    def _ignores_off(self):
        """Whether the charger waits with its switch already off: it ignores another "off" then."""
        return (bool(self.ids["status"])
                and str(self.ha.state(self.ids["status"]).get("state","")).strip().lower() in WAITING
                and self.ha.state(self.ids["enable"]).get("state") == "off"
                and (self.waiting_ended_at is None or monotonic()-self.waiting_ended_at >= END_WAITING_GAP_S))

    def _end_waiting(self):
        """Switch a waiting charger on and off again, which ends the waiting.

        The "on" may release the charge, so the "off" follows in any case, also when the "on" fails
        or is not confirmed: it may still arrive. ``PendingStart.stop`` confirms the "off".
        """
        enable = self.ids["enable"]
        self.waiting_ended_at = monotonic()
        self._log_end_waiting()
        self._operation_context={'stage':'stop_request','parameter':'enable'}
        self.pending_start.begin()
        try:
            self.ha.set(enable,True)
            confirmed_state(self.ha,enable,lambda row:row.get("state") == "on")
        except Exception as error:  # Also errors of the integration (HomeAssistantError).
            _LOGGER.debug('Start before a stop not confirmed: %s',type(error).__name__)
        self._operation_context={'stage':'stop_confirmation','parameter':'enable'}
        self.pending_start.stop(self.ha,enable)

    def _log_end_waiting(self):
        """Log the first attempt, and once that it did not help; further ones stay silent."""
        if self._shadowed(): return  # Nothing is switched.
        self.waiting_attempts += 1
        if self.waiting_attempts == 1:
            _LOGGER.info('Waiting charger is switched on and off to stop it: it ignores "off" while its switch is off')
        elif self.waiting_attempts == 2:
            _LOGGER.warning('Charger still waits for the vehicle after being switched on and off to stop it; '
                            'the vehicle may start to charge. Further attempts are not logged')

    @plugin_operation('charge')
    def _charge(self,amps,state):
        # A new start may wait again: ending it must not wait for the end of the gap.
        self.waiting_ended_at = None
        self.waiting_attempts = 0
        if not self.controlled: raise UnsupportedFeature("wallbox control")
        return super()._charge(amps,state)

    @plugin_operation('phase')
    def _phase(self,phases,state):
        if not self.controlled: return state.phases==phases
        return super()._phase(phases,state)

PLUGINS = (GenericWallbox,)
