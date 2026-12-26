"""Diagnostics without credentials, network locations or household history."""


from .bridge.configuration import entry_options
from .energy.control.drivers import PLUGIN_ERRORS
from .energy.control.shadow import ShadowState
from .bridge.write_monitor import WriteMonitorService
from .energy.sdk.issues import IssueLog
from .const import DOMAIN


def device_diagnostics(data):
    """Allow only device capabilities and read failures, without user labels/data."""
    group=data.get('battery_group') or {}
    result=[]
    for index,device in enumerate(group.get('devices',[]),1):
        details=device.get('read_diagnostics') or {}
        failure=details.get('failure')
        result.append({'device':index,'plugin':device.get('plugin',{}).get('identifier'),
            **({'telemetry_status':device['telemetry_status']} if 'telemetry_status' in device else {}),
            'available':device.get('available'),'read_error':device.get('read_error'),
            'configuration':{key:details[key] for key in ('phases','control_enabled','legacy_control_enabled','grid_meter_enabled',
                'read_consumption','dc_pv_enabled','ac_pv_input_enabled','ac_pv_output_enabled','voltage_source') if key in details},
            **({'firmware':{key:details['firmware'][key] for key in (
                'version','source','detected','configured','register_status','raw_words') if key in details['firmware']}}
                if isinstance(details.get('firmware'),dict) else {}),
            'failure':{key:failure[key] for key in ('type','stage','unit','address','count','exception_code')
                if key in failure} if isinstance(failure,dict) else None})
    return result


def shadow_diagnostics(coordinator):
    """Shadow mode per area and its recorded commands, with the domain of each entity but not its name:
    entity IDs are the user's own labels, the panel shows them in full."""
    view = getattr(coordinator.app, 'shadow_view', None)
    if not callable(view):
        return {}
    with coordinator.app.lock:
        areas = view(commands=True)
    if not isinstance(areas, dict):
        return {}
    shadow = getattr(coordinator.app, 'shadow', None)
    if isinstance(shadow, ShadowState) and (recorded := shadow.view('appliances'))['version']:
        # Starts of appliances in shadow mode are not a control area: recorded, but never switched.
        areas = {**areas, 'appliances': {**recorded, 'available': True, 'direct': False, 'active': True}}
    return {area: {**{key: value for key, value in state.items() if key not in ('commands', 'last')},
                   'commands': [{**{key: value for key, value in command.items() if key != 'writes'},
                                 'writes': [{'domain': entity.split('.', 1)[0], 'value': value}
                                            for entity, value in command['writes'].items()]}
                                for command in state.get('commands', ())]}
            for area, state in areas.items()}


def wallbox_diagnostics(coordinator):
    """Each charger's own last reported charging decision (plugins exposing ``charger_status``)."""
    apps = coordinator.vehicle_controllers() or (coordinator.app,)
    result = []
    for index, app in enumerate(apps, 1):
        status = getattr(getattr(app.config, 'wallbox', None), 'charger_status', None)
        if isinstance(status, dict):
            result.append({'vehicle': index, **status})
    return result


async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = getattr(entry, 'runtime_data', None)
    configuration_issues = hass.data.get(DOMAIN, {}).get('configuration_issues')
    if coordinator is None:
        # The setup failed: what is known without a running controller helps to find out why.
        options = entry_options(entry)
        return {"loaded": False, "version": entry.version, "plugin_errors": dict(PLUGIN_ERRORS),
                "configuration_issues": configuration_issues.diagnostics() if isinstance(configuration_issues, IssueLog) else {},
                "battery_type": options.get("battery_type"), "wallbox_type": options.get("wallbox_type")}
    monitor = getattr(coordinator, 'write_monitor', None)
    writes = (await hass.async_add_executor_job(monitor.diagnostics)
              if isinstance(monitor, WriteMonitorService) else {})
    data = coordinator.data or {}
    return {"plugin_errors":dict(PLUGIN_ERRORS),"plugins":data.get("plugins",{}),"devices":device_diagnostics(data),
            "version": entry.version, "armed": bool(data.get("armed")), "control": data.get("control", {}),
            "control_waiting": bool(data.get("control_waiting")),
            "release_pending": bool(data.get("release_pending")),
            "issues": coordinator.issue_log.diagnostics() if isinstance(getattr(coordinator, 'issue_log', None), IssueLog) else {},
            "configuration_issues": configuration_issues.diagnostics() if isinstance(configuration_issues, IssueLog) else {},
            "plugin_read_issues": data.get('plugin_read_issues', {}),
            "eos_cache": data.get("eos_cache", {}),
            "eos_measurements": data.get("eos_measurements", {}),
            "eos_planning": data.get("eos_planning"),
            "errors": data.get("errors", {}), "last_failure": data.get("last_failure"), "plan_available": bool(data.get("plan_end")),
            "wallbox_status": wallbox_diagnostics(coordinator),
            # Waits for the controller lock, which a running cycle may hold: never in the event loop.
            "shadow": await hass.async_add_executor_job(shadow_diagnostics, coordinator),
            "write_monitor": writes,
            "power_supply": data.get("power_supply"),
            "battery_type": coordinator.app.config.options["battery_type"],
            "wallbox_type": coordinator.app.config.options["wallbox_type"]}
