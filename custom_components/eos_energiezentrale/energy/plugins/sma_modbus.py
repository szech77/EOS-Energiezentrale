"""SMA inverters and storages over Modbus TCP.

Register addresses follow the "SMA Modbus profile" (unit ID 3 is the device itself). Every
value is a 32-bit number, high word first; a value the device does not have is reported as
"not a number" (NaN). Hybrid inverters (Sunny Tripower/Sunny Boy Smart Energy), battery
inverters (Sunny Boy Storage, Sunny Island) and PV inverters share this register map, so one
plugin serves the storage and the PV variant. The device class (30051) tells them apart.

Control (off by default) limits the inverter's own self-consumption: it caps charging and
discharging. The settings are write-only and expire on their own, so they are renewed all the time,
and whether they work is judged by the measured battery power. Charging from the grid (off by
default as well) uses the active power setpoint instead, never both at the same time.
"""
import ipaddress
from math import floor
from time import monotonic

from ._transport.modbus_tcp import ModbusTCP, ModbusError, checked_host, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, InverterDriver,
    InverterReading, Measurement, PluginField, PluginInfo, PluginParameterError, bounded, house_consumption,
    parameters, partial_read_failure, plugin_operation,
)

TIMEOUT_S = 5
# A reconnect after a dropped request is very likely the same device; its class and the
# registers it lacks are checked again only after this time.
IDENTITY_RECHECK_S = 900
# The power limits of the battery only change with the installation.
LIMITS_MAX_AGE_S = 600
ILLEGAL_ADDRESS = 2
# Settings are renewed this often. A Sunny Boy Storage drops them after about 60 s, a Tripower Smart
# Energy after up to 300 s; then the inverter regulates on its own again, also when Home Assistant fails.
RENEW_S = 15
# A Tripower Smart Energy ignores limits sent right after the end of a grid charge, and the battery
# would supply the house until the next renewal. They are repeated in every cycle for this long.
SETTLE_S = 10
# A battery power beyond a limit for this long without a break means that the limit has no effect.
# Shorter is normal: the inverter regulates with a delay, and a Sunny Boy Storage exceeds a limit
# briefly about once per minute.
EFFECT_S = 60
EFFECT_MARGIN_W = 300
# A grid charge ends early when the battery discharges instead: sources disagree about the sign.
WRONG_WAY_S = 20
# Until the battery has followed the setpoint once it may go on supplying the house for a while:
# a setpoint sent right after limits may count only with its next renewal.
FIRST_CHARGE_S = 60
# A grid charge without effect is tried again after a pause, but only this often in a row: on a device
# with the opposite sign each attempt discharges the battery.
RETRY_S = 900
ATTEMPTS = 3
# The battery may need some minutes to start charging from standby.
START_S = 180
IDLE_W = 100
FULL_SOC = 95
# Smaller changes of a setpoint or limit wait for the next renewal; to and from 0 W counts at once.
SETPOINT_STEP_W = 100

# Device classes (30051)
PV_INVERTER, BATTERY_INVERTER, HYBRID_INVERTER = 8001, 8007, 8009
STORAGE_CLASSES = (BATTERY_INVERTER, HYBRID_INVERTER)
PV_CLASSES = (PV_INVERTER, HYBRID_INVERTER)
# Condition of the device (30201) and of the battery (31391)
FAULT, OFF = 35, 303

# Battery management: operating mode, minimum and maximum charge and discharge power, grid setpoint.
MODE, MIN_CHARGE, MAX_CHARGE, MIN_DISCHARGE, MAX_DISCHARGE, GRID_SETPOINT = 40236, 40793, 40795, 40797, 40799, 40801
# Operating modes in which the limits apply: "automatic" on a hybrid, "default" on a battery inverter.
AUTOMATIC, DEFAULT = 1438, 2424
# Power setpoint in W (negative: charge) and its switch. Measured on a Tripower Smart Energy, it is the
# power of the battery, not of the AC side: PV does not add to it.
SETPOINT, SETPOINT_ACTIVE = 40149, 40151
ACTIVE, INACTIVE = 802, 803
# Names of the settings in the write monitor.
SETTINGS = {MODE:'operating_mode',MIN_CHARGE:'min_charge_power',MAX_CHARGE:'max_charge_power',
            MIN_DISCHARGE:'min_discharge_power',MAX_DISCHARGE:'max_discharge_power',GRID_SETPOINT:'grid_setpoint',
            SETPOINT:'power_setpoint',SETPOINT_ACTIVE:'power_setpoint_active'}

NAN_SIGNED, NAN_UNSIGNED = 0x80000000, 0xFFFFFFFF
# Status values use the lower 24 bits only.
NAN_STATUS = 0xFFFFFD

CONNECTION = (
    PluginField('host','Inverter host / IP','text'),
    PluginField('port','Modbus TCP port','number',default=502),
    PluginField('unit_id','Inverter Modbus address','number',default=3),
    PluginField('grid_meter_enabled','Provide common grid meter','boolean',default=True),
)


def u32(words,offset=0):
    """An unsigned value of a register block, None for NaN."""
    value=words[offset]<<16 | words[offset+1]
    return None if value==NAN_UNSIGNED else value


def i32(words,offset=0):
    """A signed value of a register block, None for NaN."""
    value=words[offset]<<16 | words[offset+1]
    return None if value==NAN_SIGNED else value-4294967296 if value>NAN_SIGNED else value


def status(words,offset=0):
    """A number code of a register block, None for NaN."""
    value=(words[offset]<<16 | words[offset+1]) & 0xFFFFFF
    return None if value in (NAN_STATUS,0xFFFFFF) else value


class SmaConnection:
    def __init__(self,values,classes):
        try: host=checked_host(values['host'])
        except ValueError as error: raise PluginParameterError('Invalid Modbus host','host') from error
        for key,maximum in (('port',65535),('unit_id',247)):
            if values[key]!=int(values[key]) or not 1<=values[key]<=maximum:
                raise PluginParameterError('Invalid Modbus endpoint',key)
        self.client=ModbusTCP(host,int(values['port']),int(values['unit_id']),timeout=TIMEOUT_S)
        self.classes=classes
        self.grid=values['grid_meter_enabled']
        self.owner=None
        self.diagnostics={'failure':None}
        self.problems={}
        self.device_class=None
        self.identified=None
        self.identified_at=None
        self.power_limits=None
        # Blocks this device rejected as unknown; they are not requested in every cycle.
        self.absent=set()

    @property
    def device_key(self):
        host=self.client.host.lower()
        try: host=ipaddress.ip_address(host).compressed
        except ValueError: pass
        return f'modbus:{host}:{self.client.port}:{self.client.unit}'

    def registers(self,address,count,stage):
        context={'stage':stage,'unit':self.client.unit,'address':address,'count':count}
        if self.owner is not None: self.owner._operation_context=context
        try: return self.client.read(address,count)
        except (OSError,ValueError) as error:
            context['exception_code']=getattr(error,'exception_code',None)
            self.diagnostics['failure']={**context,'type':type(error).__name__}
            raise

    def send(self,address,value,stage):
        """Write one 32-bit setting; the device never reports it back."""
        context={'stage':stage,'unit':self.client.unit,'address':address,'count':2}
        if self.owner is not None: self.owner._operation_context=context
        try: self.client.send(address,[value>>16,value & 0xFFFF])
        except (OSError,ValueError) as error:
            context['exception_code']=getattr(error,'exception_code',None)
            self.diagnostics['failure']={**context,'type':type(error).__name__,'reason':getattr(error,'reason',None)}
            raise

    def fail(self,stage,address,message,reason):
        context={'stage':stage,'unit':self.client.unit,'address':address,'count':2}
        if self.owner is not None: self.owner._operation_context=context
        self.diagnostics['failure']={**context,'type':'ModbusError','reason':reason}
        raise ModbusError(message,reason=reason)

    def optional(self,address,count,stage):
        """A block that not every SMA device has; None when this one rejects its address."""
        if address in self.absent: return None
        try: return self.registers(address,count,stage)
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            self.absent.add(address)
            self.diagnostics['failure']=None
            return None

    def identity(self):
        """Verify the device class once per connection; a new one may be another device.

        A reconnect within IDENTITY_RECHECK_S of the last check keeps the verified identity.
        """
        if self.identified is not None and (self.identified==self.client.opened and self.client.connected
                                            or monotonic()-self.identified_at<IDENTITY_RECHECK_S):
            # The connection in use, or the one the next request opens, counts as checked.
            self.identified=self.client.opened+(0 if self.client.connected else 1)
            return
        self.identified=self.device_class=self.power_limits=None
        self.absent.clear()
        found=status(self.registers(30051,2,'identity'))
        if found not in self.classes:
            self.diagnostics['failure']={'stage':'identity','unit':self.client.unit,'address':30051,'count':2,
                                         'type':'ModbusError','reason':'device_identity'}
            raise ModbusError('Unexpected SMA device class',reason='device_identity')
        self.device_class=found
        self.identified=self.client.opened
        self.identified_at=monotonic()

    def problem(self,key,address,count,max_age=120,reason='not_reported'):
        # Retain rejected field locations, never register contents or values.
        self.problems[key]={'reason':reason,'max_age_s':max_age,'stage':key,
                            'unit':self.client.unit,'address':address,'count':count}

    def generation(self):
        """PV power of all strings and the signed AC power."""
        data=self.registers(30773,4,'inverter')
        strings,ac=[i32(data)],i32(data,2)
        if self.device_class!=BATTERY_INVERTER:
            # Inputs B and C; a device with fewer inputs reports NaN or rejects the block.
            more=self.optional(30961,8,'pv_strings')
            if more is not None: strings+=[i32(more),i32(more,6)]
        known=[max(0,value) for value in strings if value is not None]
        # A battery inverter has no PV input.
        solar=0 if self.device_class==BATTERY_INVERTER else sum(known) if known else None
        if (solar is None or ac is None) and status(self.registers(30201,2,'condition'))==OFF:
            # A PV inverter that is off at night reports NaN instead of 0 W.
            solar,ac=solar or 0,ac or 0
        return bounded(solar,0,1000000),bounded(ac,-1000000,1000000)

    def meter(self):
        """Grid power of the SMA energy meter: import positive, export negative."""
        data=self.optional(30865,4,'grid')
        drawn,fed=(None,None) if data is None else (i32(data),i32(data,2))
        return None if drawn is None or fed is None else bounded(drawn-fed,-1000000,1000000)

    def storage(self,ac):
        """State of charge and signed battery power (charging positive)."""
        battery=self.registers(30843,10,'battery_soc')
        power=self.optional(31391,6,'battery_power')
        if power is not None and status(power)==FAULT:
            return None,None
        soc=u32(battery,2)
        charge,discharge=(None,None) if power is None else (u32(power,2),u32(power,4))
        if charge is not None and discharge is not None:
            watts=charge-discharge
        elif self.device_class==BATTERY_INVERTER:
            # Without PV, the AC power is the battery power (feeding in means discharging).
            watts=-ac if ac is not None else None
        else:
            # Battery current in mA (positive while discharging) and voltage in 0.01 V.
            current,voltage=i32(battery),u32(battery,8)
            watts=round(-current*voltage/100000) if current is not None and voltage is not None else None
        return bounded(soc,0,100),bounded(watts,-1000000,1000000)

    def read(self,now,battery):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        solar,ac=self.generation()
        values={'solar':solar,'inverter_ac':ac}
        if solar is None: self.problem('solar',30773,2,45)
        if ac is None: self.problem('inverter_ac',30775,2)
        if self.grid:
            try: grid=self.meter()
            except (OSError,ValueError) as error:
                # A missing energy meter must not hide healthy inverter and battery data.
                if self.owner is not None: partial_read_failure(self.owner,error,'grid')
                grid=None
            if grid is None: self.problem('grid',30865,4,45)
            missing=ac is None or grid is None
            house=house_consumption(ac,grid)
            if house is None:
                self.problem('house_total',30775,2,reason='not_reported' if missing else 'out_of_range')
            values.update(grid=grid,house_total=house)
        soc=watts=None
        if battery:
            soc,watts=self.storage(ac)
            if soc is None: self.problem('battery_soc',30845,2)
            if watts is None:
                for key in ('battery_charge','battery_discharge'): self.problem(key,31391,6)
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def limits(self):
        """Maximum charge and discharge power the battery reports, or None."""
        self.identity()
        if self.power_limits is None or monotonic()-self.power_limits[1]>=LIMITS_MAX_AGE_S:
            data=self.optional(40189,4,'power_limits')
            values=(None,None) if data is None else (u32(data),u32(data,2))
            self.power_limits=(values if all(value is not None and 0<value<=1000000 for value in values) else None,
                               monotonic())
        return self.power_limits[0]


class SmaModbus(BatteryDriver):
    info=PluginInfo('sma_modbus','SMA storage / Modbus TCP','battery')
    configuration=CONNECTION+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SmaConnection(values,STORAGE_CLASSES)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        # Limits in effect (charge W, discharge W), None while the inverter regulates on its own.
        self.limited=None
        self.renewed_at=None
        # Until when limits are repeated in every cycle, after the end of a grid charge.
        self.settle_until=None
        # How and since when the battery power does not follow the command, without a break.
        self.deviation=None
        # Battery power and state of charge last read, to judge a changed limit.
        self.seen=(None,None)
        # Maximum powers last known; a release still works when the battery no longer reports them.
        self.maximum=None
        self.grid_charge=self.enabled and values['grid_charge_supported']
        # Battery power of a grid charge in effect and the setpoint last sent.
        self.charging=self.setpoint=None
        # Whether the battery followed the setpoint since the start of the charge, failed attempts in a
        # row and until when no new one is made.
        self.followed=False
        self.failures=0
        self.retry_at=None
        # A charge from before a restart of Home Assistant may still be running, also when grid charging
        # was switched off since.
        self.leftover=self.enabled
        self.controllable=False

    def _written_register(self,address,words):
        self.written(SETTINGS.get(address,f'register_{address}'),register_value(words))

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _read(self,states,now):
        soc,watts,measurements=self.connection.read(now,True)
        self.seen=(watts,soc)
        self._watch(watts,soc)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements)

    def nameplate(self):
        """Size and maximum powers of the battery, the kind of inverter and whether it measures the grid."""
        try:
            self.connection.identity()
            data=self.connection.optional(40187,6,'nameplate')
            values=[None]*3 if data is None else [u32(data,offset) for offset in (0,2,4)]
            values=[value if value and value<=1000000 else None for value in values]
            try: grid=self.connection.meter()
            except (OSError,ValueError): grid=None  # What the battery said still counts.
            # Exactly 0 W both ways may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(*values,hybrid=self.connection.device_class==HYBRID_INVERTER,
                                    grid_meter=True if grid else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        return self.connection.limits()

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.charging is not None:
            # Charging from PV before the setpoint counts is no proof, unless it is the same power.
            if watts>=IDLE_W and abs(watts-self.charging)<=EFFECT_MARGIN_W:
                self.followed=True
                self.failures=0
            if watts<-EFFECT_MARGIN_W: kind='discharging'
            elif watts>self.charging+EFFECT_MARGIN_W: kind='excess'
            # A nearly full battery takes little power; that is no failure.
            elif watts<IDLE_W and self.charging>EFFECT_MARGIN_W and soc is not None and soc<FULL_SOC: kind='idle'
        elif watts is not None and self.limited is not None:
            charge,discharge=self.limited
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _without_effect(self):
        """True when the battery power has not followed the command for too long."""
        if self.deviation is None: return False
        kind,since=self.deviation
        wrong_way=WRONG_WAY_S if self.followed else FIRST_CHARGE_S
        return monotonic()-since>={'discharging':wrong_way,'idle':START_S}.get(kind,EFFECT_S)

    def _maximum(self):
        limits=self.connection.limits()
        if limits is None:
            self.connection.fail('power_limits',40189,'The battery reports no power limits','power_limits_invalid')
        self.maximum=limits
        return limits

    def _send(self,mode,charge,discharge):
        # Always the complete set: single settings are not taken over.
        for address,value,stage in ((MODE,mode,'operating_mode'),(MIN_CHARGE,0,'minimum_charge_power'),
                                    (MAX_CHARGE,charge,'maximum_charge_power'),
                                    (MIN_DISCHARGE,0,'minimum_discharge_power'),
                                    (MAX_DISCHARGE,discharge,'maximum_discharge_power'),
                                    (GRID_SETPOINT,0,'grid_setpoint')):
            self.connection.send(address,value,stage)

    def _start_charging(self,charge,maximum):
        """Charge the battery with ``charge`` W, from PV and the grid."""
        connection=self.connection
        if self.charging is not None and self._without_effect():
            # Control holds the charge instead until the next attempt.
            if not self.followed: self.failures+=1
            self._stop_charging()
            self.retry_at=monotonic()+RETRY_S
            if self.failures>=ATTEMPTS: self.grid_charge=False  # Until the integration is reloaded.
            connection.diagnostics['failure']={'stage':'grid_charge','unit':self.client.unit,'address':31391,'count':6,
                                               'type':'ModbusError','reason':'readback_mismatch'}
            raise GridChargeUnavailable('The battery does not follow the charging setpoint')
        if self.limited is not None:
            # One way of control at a time: which one the device prefers is not documented.
            self._send(DEFAULT,*maximum)
            self.limited=self.renewed_at=self.deviation=None
        self.settle_until=None
        now=monotonic()
        if (self.renewed_at is None or now-self.renewed_at>=RENEW_S or self.setpoint is None
                or abs(charge-self.setpoint)>=SETPOINT_STEP_W):
            self.renewed_at=None
            try: connection.send(SETPOINT,-charge & 0xFFFFFFFF,'charge_setpoint')
            except ModbusError as error:
                if self.charging is not None or error.exception_code!=ILLEGAL_ADDRESS: raise
                self.grid_charge=self.leftover=False
                raise GridChargeUnavailable('The device has no active power setpoint') from error
            # From here on the device may charge, even if its answer gets lost.
            if self.charging is None: self.followed=False
            self.charging=charge
            try: connection.send(SETPOINT_ACTIVE,ACTIVE,'charge_start')
            except ModbusError as error:
                if self.setpoint is not None or error.exception_code!=ILLEGAL_ADDRESS: raise
                # Without its switch the setpoint never took effect.
                self.charging=None
                self.grid_charge=self.leftover=False
                raise GridChargeUnavailable('The device has no switch for the active power setpoint') from error
            self.setpoint,self.renewed_at=charge,now
        self.charging=charge

    def _stop_charging(self):
        """End a charge of this plugin, or once after a start one from before a restart."""
        if self.charging is None and not self.leftover: return
        try:
            self.connection.send(SETPOINT_ACTIVE,INACTIVE,'charge_stop')
            # Also for a charge from before a restart: whether one was running is not known.
            self.settle_until=monotonic()+SETTLE_S
            self.connection.send(SETPOINT,0,'charge_setpoint')
        except ModbusError as error:
            # A device without the setpoint cannot be charging by it. Where grid charging is not allowed,
            # any refusal of this precaution must not keep the limits from working.
            if self.charging is not None or error.exception_code is None or (
                    self.grid_charge and error.exception_code!=ILLEGAL_ADDRESS): raise
            self.connection.diagnostics['failure']=None
        self.charging=self.setpoint=self.renewed_at=self.deviation=None
        self.leftover=False

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        maximum=self._maximum()
        charge=floor(min(maximum[0],command.charge_w))
        if command.mode=='grid_charge' and charge>=SETPOINT_STEP_W:
            return self._start_charging(charge,maximum)
        self._stop_charging()
        limits=(charge,0 if command.mode in ('block_discharge','grid_charge') else floor(min(maximum[1],command.discharge_w)))
        if not self.controllable:
            # A device without these settings rejects the first one, before anything is changed.
            connection.send(MIN_CHARGE,0,'minimum_charge_power')
            self.controllable=True
        now=monotonic()
        if (self.renewed_at is None or now-self.renewed_at>=RENEW_S or self.limited is None
                or self.settle_until is not None
                or any(new!=old and (not new or not old or abs(new-old)>=SETPOINT_STEP_W)
                       for new,old in zip(limits,self.limited))):
            self.limited,self.renewed_at=limits,None
            # An excess goes on counting only if the battery power is beyond the new limits as well.
            self._watch(*self.seen)
            self._send(AUTOMATIC if connection.device_class==HYBRID_INVERTER else DEFAULT,*limits)
            self.renewed_at=now
            if self.settle_until is not None and now>=self.settle_until: self.settle_until=None
        if self._without_effect():
            connection.fail('power_limits',31393,'The battery power stays beyond the limits','readback_mismatch')

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written.

        Limits from before a restart of Home Assistant have expired or soon will. A charge from
        before may go on, so it is ended once when control is switched on."""
        if not self.enabled or self.limited is None and self.charging is None and not self.leftover: return
        self.connection.identity()
        self._stop_charging()
        if self.limited is None: return
        self.renewed_at=None
        self._send(DEFAULT,*(self.connection.limits() or self.maximum))
        self.limited=self.deviation=None


class SmaInverter(InverterDriver):
    info=PluginInfo('sma_modbus','SMA inverter / read-only Modbus TCP','inverter')
    configuration=CONNECTION

    def __init__(self,ha,params):
        self.connection=SmaConnection(parameters(self.configuration,params),PV_CLASSES)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.ids={}
        self.measurement_keys=('solar','inverter_ac')+(('grid','house_total') if self.connection.grid else ())

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def has_storage(self):
        try:
            self.connection.identity()
            if self.connection.device_class!=HYBRID_INVERTER: return False
            data=self.connection.optional(30843,10,'battery_soc')
            # State of charge and battery voltage; without a battery the device has neither.
            return data is not None and u32(data,2) is not None and bool(u32(data,8))
        finally: self.client.close()

    def _read(self,states,now):
        return InverterReading(self.connection.read(now,False)[2])


PLUGINS=(SmaModbus,SmaInverter)
