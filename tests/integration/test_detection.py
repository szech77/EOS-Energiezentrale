"""Devices Home Assistant already knows, found for the setup: storages, cars, wallboxes, appliances."""
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from homeassistant import loader
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.eos_energiezentrale.energy.control.devices import REGISTRIES
from custom_components.eos_energiezentrale.energy.control.drivers import WALLBOX_DRIVERS
import pytest

from custom_components.eos_energiezentrale.flow.detect import (
    APPLIANCE, HIGH, INTEGRATIONS, LOW, PACK, STORAGE, VEHICLE, WALLBOX, DeviceRecord, EntityRecord, detect, pair,
    records,
)
from custom_components.eos_energiezentrale.flow.subentry_flows import found_label
from helpers.found_devices import HOUSE, add_house
from helpers.homeassistant import HomeAssistantCase

PLUGINS = {'battery': REGISTRIES['battery'], 'wallbox': WALLBOX_DRIVERS}


def house():
    """A Huawei hybrid, a VW ID., a go-e Charger, a Home Connect dishwasher, a Shelly plug and decoys."""
    devices = [DeviceRecord('luna', 'LUNA2000', 'Huawei', 'LUNA2000'), DeviceRecord('sun', 'SUN2000', 'Huawei', 'SUN2000-10KTL'),
               DeviceRecord('id3', 'ID.3', 'Volkswagen', 'ID.3'), DeviceRecord('goe', 'go-eCharger', 'go-e', 'Gemini'),
               DeviceRecord('dish', 'Geschirrspüler', 'Bosch', 'SMV6ZCX42E'),
               DeviceRecord('plug', 'Steckdose Waschmaschine', 'Shelly', 'Plug S'),
               DeviceRecord('lamp', 'Stehlampe', 'Shelly', 'Plug S'), DeviceRecord('phone', 'Pixel', 'Google', 'Pixel 9')]
    entities = [
        EntityRecord('sensor.luna_soc', 'luna', 'huawei_solar', 'battery', '%', 'Batteries State of capacity'),
        EntityRecord('sensor.luna_power', 'luna', 'huawei_solar', 'power', 'W', 'Batteries Charge/Discharge power'),
        EntityRecord('sensor.sun_input_power', 'sun', 'huawei_solar', 'power', 'W', 'Input power'),
        EntityRecord('sensor.id3_battery_level', 'id3', 'volkswagen_we_connect_id', 'battery', '%', 'ID.3 Battery level'),
        EntityRecord('sensor.id3_range', 'id3', 'volkswagen_we_connect_id', 'distance', 'km', 'ID.3 Range'),
        EntityRecord('binary_sensor.id3_plug', 'id3', 'volkswagen_we_connect_id', 'plug', None, 'ID.3 Plug connected'),
        EntityRecord('sensor.goe_power', 'goe', 'goecharger_api2', 'power', 'W', 'go-e Power'),
        EntityRecord('switch.dish_power', 'dish', 'home_connect', None, None, 'Geschirrspüler Power'),
        EntityRecord('sensor.dish_program_progress', 'dish', 'home_connect', None, '%', 'Program progress'),
        EntityRecord('switch.plug_relay', 'plug', 'shelly', None, None, 'Steckdose Waschmaschine'),
        EntityRecord('sensor.plug_power', 'plug', 'shelly', 'power', 'W', 'Steckdose Waschmaschine Power'),
        EntityRecord('switch.lamp_relay', 'lamp', 'shelly', None, None, 'Stehlampe'),
        EntityRecord('sensor.lamp_power', 'lamp', 'shelly', 'power', 'W', 'Stehlampe Power'),
        # A phone reports a battery level too; without range or plug it is no car.
        EntityRecord('sensor.pixel_battery_level', 'phone', 'mobile_app', 'battery', '%', 'Pixel Battery level'),
    ]
    return devices, entities


def test_a_house_is_found_with_plugin_mapping_and_confidence():
    found = detect(*house(), registries=PLUGINS)
    (storage,) = found[STORAGE]
    assert (storage.name, storage.plugin, storage.confidence, storage.values) == (
        'Huawei LUNA2000 (Speicher)', 'huawei_modbus', HIGH, {})
    (car,) = found[VEHICLE]
    assert (car.name, car.confidence, car.values) == ('Volkswagen ID.3 (E-Auto)', HIGH, {
        'soc_entity': 'sensor.id3_battery_level', 'range_entity': 'sensor.id3_range',
        'connected_entity': 'binary_sensor.id3_plug'})
    (wallbox,) = found[WALLBOX]
    assert (wallbox.plugin, wallbox.confidence) == ('goe_http_v2', HIGH)
    assert pair(found[VEHICLE], found[WALLBOX]) == {car.key: wallbox}
    appliances = {row.title: (row.values, row.confidence) for row in found[APPLIANCE]}
    # The lamp's names say nothing about an appliance: it is not offered.
    assert appliances == {
        'Bosch SMV6ZCX42E': ({'kind': 'dishwasher', 'entity': 'switch.dish_power'}, HIGH),
        'Shelly Plug S': ({'kind': 'washer', 'power_entity': 'sensor.plug_power', 'entity': 'switch.plug_relay'}, HIGH),
    }


def test_a_storage_of_an_unknown_integration_is_mapped_to_the_generic_battery():
    devices = [DeviceRecord('akku', 'Akku', 'Eigenbau', 'Akku')]
    entities = [EntityRecord('sensor.akku_soc', 'akku', 'modbus', 'battery', '%', 'Akku Ladezustand'),
                EntityRecord('sensor.akku_ladeleistung', 'akku', 'modbus', 'power', 'W', 'Akku Ladeleistung'),
                EntityRecord('sensor.akku_entladeleistung', 'akku', 'modbus', 'power', 'W', 'Akku Entladeleistung'),
                EntityRecord('select.akku_modus', 'akku', 'modbus', None, None, 'Akku Modus'),
                EntityRecord('number.akku_ladegrenze', 'akku', 'modbus', None, 'W', 'Akku Ladegrenze'),
                EntityRecord('number.akku_entladegrenze', 'akku', 'modbus', None, 'W', 'Akku Entladegrenze')]
    (storage,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert (storage.plugin, storage.values) == ('generic', {
        'soc': 'sensor.akku_soc', 'charge_power': 'sensor.akku_ladeleistung',
        'discharge_power': 'sensor.akku_entladeleistung', 'mode': 'select.akku_modus',
        'charge_limit': 'number.akku_ladegrenze', 'discharge_limit': 'number.akku_entladegrenze'})
    # Not a known integration and not the dashboard battery: the user confirms.
    assert storage.confidence == LOW
    dashboard = detect(devices, entities, {'battery_soc': 'sensor.akku_soc'}, registries=PLUGINS)[STORAGE]
    assert dashboard[0].confidence == HIGH


def test_devices_already_in_the_setup_and_empty_houses_give_nothing():
    devices, entities = house()
    found = detect(devices, entities, taken={'sensor.luna_soc', 'sensor.id3_battery_level'}, registries=PLUGINS)
    assert (found[STORAGE], found[VEHICLE]) == ([], [])
    assert detect([], []) == {STORAGE: [], VEHICLE: [], WALLBOX: [], APPLIANCE: []}


def test_appliances_listed_in_the_energy_dashboard_are_offered():
    devices = [DeviceRecord('heat', 'Heizstab', 'Shelly', 'Pro 1PM')]
    entities = [EntityRecord('switch.heat', 'heat', 'shelly', None, None, 'Relais'),
                EntityRecord('sensor.heat_power', 'heat', 'shelly', 'power', 'W', 'Leistung')]
    (row,) = detect(devices, entities, {'device_consumption': ['sensor.heat_power']})[APPLIANCE]
    assert row.values['kind'] == 'water_heater'


def test_every_integration_names_a_kind_and_core_ones_exist_in_home_assistant():
    import homeassistant.components as components
    from pathlib import Path
    folder = Path(components.__path__[0])
    for domain, integration in INTEGRATIONS.items():
        assert integration.kind in (STORAGE, VEHICLE, WALLBOX, APPLIANCE, PACK)
        if integration.verified:
            assert (folder / domain).is_dir(), domain
        if integration.plugin and integration.kind in (STORAGE, WALLBOX):
            assert integration.plugin in PLUGINS['battery' if integration.kind == STORAGE else 'wallbox'], domain


def test_a_solaredge_battery_is_found_with_its_measurements_and_never_switched_to_control():
    """``solaredge_modbus`` of Home Assistant: the battery is a device of its own, the settings are on the inverter."""
    devices = [DeviceRecord('inverter', 'SolarEdge SE10K', 'SolarEdge', 'SE10K', 'se'),
               DeviceRecord('battery', 'Battery 1', 'SolarEdge', '', 'se')]
    entities = [
        EntityRecord('sensor.solaredge_se10k_power', 'inverter', 'solaredge_modbus', 'power', 'W', 'Power'),
        EntityRecord('select.solaredge_se10k_storage_control_mode', 'inverter', 'solaredge_modbus', None, None,
                     'Storage control mode'),
        EntityRecord('sensor.battery_1_state_of_energy', 'battery', 'solaredge_modbus', 'battery', '%', 'State of energy',
                     key='state_of_energy'),
        EntityRecord('sensor.battery_1_dc_power', 'battery', 'solaredge_modbus', 'power', 'W', 'DC power', key='dc_power')]
    (row,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert row.plugin == 'solaredge_ha' and row.confidence == HIGH
    assert row.values == {'soc': 'sensor.battery_1_state_of_energy', 'battery_power': 'sensor.battery_1_dc_power'}


def test_the_dc_power_of_a_solaredge_inverter_is_never_taken_for_the_battery():
    """Without a battery device ``solaredge_modbus`` may show the state of charge on the inverter, whose
    "DC power" is that of the PV."""
    entities = [
        EntityRecord('sensor.solaredge_se10k_dc_power', 'inverter', 'solaredge_modbus', 'power', 'W', 'DC power',
                     key='dc_power', category='diagnostic'),
        EntityRecord('sensor.solaredge_se10k_storage_state_of_charge', 'inverter', 'solaredge_modbus', 'battery', '%',
                     'Storage state of charge', key='storage_state_of_charge')]
    (row,) = detect([DeviceRecord('inverter', 'SolarEdge SE10K', 'SolarEdge', 'SE10K', 'se')], entities,
                    registries=PLUGINS)[STORAGE]
    assert row.values == {'soc': 'sensor.solaredge_se10k_storage_state_of_charge'} and row.confidence == LOW


# Registries rebuilt after a real installation (names, addresses and serial numbers replaced) ------------------

def victron_modbus_tcp():
    """Victron over Modbus TCP (HACS, domain ``victron``): the system, the battery monitor and the inverter are
    three devices of one config entry; numbers carry no unit, the ESS limit is a battery sensor in %."""
    devices = [DeviceRecord('gx_system', 'Anlage', 'victron', '100', 'gx'),
               DeviceRecord('gx_battery', 'battery', 'victron', '225', 'gx'),
               DeviceRecord('gx_vebus', 'vebus', 'victron', '229', 'gx')]
    entities = [
        EntityRecord('sensor.victron_anlage_ess_batterylife_soclimit', 'gx_system', 'victron', 'battery', '%',
                     'Anlage ess batterylife soclimit'),
        EntityRecord('sensor.victron_system_battery_soc', 'gx_system', 'victron', 'battery', '%', 'Anlage system battery soc'),
        EntityRecord('sensor.victron_system_battery_power', 'gx_system', 'victron', 'power', 'W', 'Anlage system battery power'),
        EntityRecord('sensor.victron_system_bus_charge_power', 'gx_system', 'victron', 'power', 'W',
                     'Anlage system bus charge power'),
        EntityRecord('sensor.victron_system_dc_pv_power', 'gx_system', 'victron', 'power', 'W', 'Anlage system dc pv power'),
        EntityRecord('sensor.victron_system_battery_voltage', 'gx_system', 'victron', 'voltage', 'V',
                     'Anlage system battery voltage'),
        EntityRecord('select.victron_settings_ess_mode', 'gx_system', 'victron', None, None, 'Anlage settings ess mode'),
        EntityRecord('select.victron_settings_ess_batterylife_state', 'gx_system', 'victron', None, None,
                     'Anlage settings ess batterylife state'),
        EntityRecord('number.victron_settings_ess_acpowersetpoint', 'gx_system', 'victron', None, None,
                     'Anlage settings ess acpowersetpoint'),
        EntityRecord('number.victron_settings_ess_maxchargecurrent', 'gx_system', 'victron', None, None,
                     'Anlage settings ess maxchargecurrent'),
        EntityRecord('number.victron_settings_ess_maxdischargepercentage', 'gx_system', 'victron', None, None,
                     'Anlage settings ess maxdischargepercentage'),
        EntityRecord('switch.victron_system_relay_0', 'gx_system', 'victron', None, None, 'Anlage system relay 0'),
        EntityRecord('sensor.victron_battery_soc', 'gx_battery', 'victron', 'battery', '%', 'battery soc'),
        EntityRecord('sensor.victron_battery_voltage', 'gx_battery', 'victron', 'voltage', 'V', 'battery voltage'),
        EntityRecord('number.victron_battery_power_225', 'gx_battery', 'victron', None, None, 'battery power'),
        EntityRecord('sensor.victron_vebus_out_l1_power_229', 'gx_vebus', 'victron', 'power', 'W', 'vebus out l1 power'),
        EntityRecord('select.victron_vebus_mode_229', 'gx_vebus', 'victron', None, None, 'vebus mode'),
    ]
    return devices, entities


def openevse(device='evse', mac='00005e005301'):
    """An OpenEVSE of the core integration (German entity ids, translation keys): it reports the car's state of
    charge and range; none of its switches releases charging; some entities are disabled."""
    start = 'openevse_192_0_2_80'
    rows = (('binary_sensor', 'fahrzeug_verbunden', 'plug', None, 'Fahrzeug verbunden', 'vehicle', None, False),
            ('number', 'ladegeschwindigkeit', 'current', 'A', 'Ladegeschwindigkeit', 'charge_rate', 'config', False),
            ('select', 'uberschreibung', None, None, 'Überschreibung', 'override_state', 'config', False),
            ('sensor', 'aktuelle_leistung', 'power', 'W', 'Aktuelle Leistung', 'current_power', None, False),
            ('sensor', 'ladeleistung', 'power', 'W', 'Ladeleistung', 'charging_power', None, False),
            ('sensor', 'ladezustand_des_fahrzeugs', 'battery', '%', 'Ladezustand des Fahrzeugs', 'vehicle_soc', None, False),
            ('sensor', 'reichweite_des_fahrzeugs', 'distance', 'km', 'Reichweite des Fahrzeugs', 'vehicle_range', None, False),
            ('sensor', 'ladestatus', 'enum', None, 'Ladestatus', 'status', None, False),
            ('sensor', 'stromstarke_begrenzung', 'current', 'A', 'Stromstärke-Begrenzung', 'max_current', 'diagnostic', False),
            ('sensor', 'shaper_momentanleistung', 'power', 'W', 'Shaper-Momentanleistung', 'shaper_live_power', None, True),
            ('switch', 'pv_uberschussladen', None, None, 'PV-Überschussladen', 'solar_pv_divert', None, False),
            ('switch', 'lastbegrenzer', None, None, 'Lastbegrenzer', 'current_shaper', None, False),
            ('switch', 'manuelle_ubersteuerung', None, None, 'Manuelle Übersteuerung', 'manual_override', None, False))
    return ([DeviceRecord(device, 'OpenEVSE 192.0.2.80', 'OpenEVSE', '', 'evse', (mac,))],
            [EntityRecord(f'{domain}.{start}_{name}', device, 'openevse', device_class, unit,
                          f'OpenEVSE 192.0.2.80 {label}', key, category, disabled)
             for domain, name, device_class, unit, label, key, category, disabled in rows])


def openevse_through_mqtt():
    """The same charger announced through MQTT (its identifier contains the same address), and as a client of
    the network that is called a wallbox."""
    rows = (('binary_sensor', 'fahrzeug_verbunden', 'plug', None, 'Fahrzeug verbunden'),
            ('number', 'ladestrom', 'current', 'A', 'Ladestrom'),
            ('sensor', 'ladeleistung', 'power', 'W', 'Ladeleistung'),
            ('sensor', 'fahrzeug_soc', 'battery', '%', 'Fahrzeug-SoC'),
            ('sensor', 'fahrzeug_reichweite', 'distance', 'km', 'Fahrzeug-Reichweite'),
            ('sensor', 'aktive_phasen', None, None, 'Aktive Phasen'),
            ('sensor', 'zustand', None, None, 'Zustand'),
            ('switch', 'laden_erlaubt', None, None, 'Laden erlaubt'),
            ('switch', 'ss14a_dimmung_fernsteuerung', None, None, '§14a Dimmung (Fernsteuerung)'))
    devices = [DeviceRecord('evse_mqtt', 'ladepunkt-5301', 'Beispiel Elektronik', 'OpenEVSE V5', 'mqtt',
                            ('ladepunkt00005e005301',)),
               DeviceRecord('client', 'Garage_Wallbox', 'Beispiel Funk', '', 'net', ('00005e005399',))]
    entities = [EntityRecord(f'{domain}.ladepunkt_5301_{name}', 'evse_mqtt', 'mqtt', device_class, unit,
                             f'ladepunkt-5301 {label}') for domain, name, device_class, unit, label in rows]
    entities.append(EntityRecord('device_tracker.garage_wallbox', 'client', 'unifi', None, None, 'Garage_Wallbox'))
    return devices, entities


def packs(platform='bms_ble', count=3):
    """Battery packs, one BMS each: a state of charge and a signed power per pack."""
    devices, entities = [], []
    for index in range(1, count + 1):
        name = f'000000000{index}'
        devices.append(DeviceRecord(f'pack{index}', name, 'Jikong', 'JK_PB2A16S20P', f'pack{index}'))
        entities += [
            EntityRecord(f'sensor.{name}_batterie', f'pack{index}', platform, 'battery', '%', f'{name} Batterie'),
            EntityRecord(f'sensor.{name}_leistung', f'pack{index}', platform, 'power', 'W', f'{name} Leistung'),
            EntityRecord(f'sensor.{name}_spannung', f'pack{index}', platform, 'voltage', 'V', f'{name} Spannung'),
            EntityRecord(f'sensor.{name}_delta_zellspannung', f'pack{index}', platform, 'voltage', 'V',
                         f'{name} Delta Zellspannung', 'delta_cell_voltage', 'diagnostic'),
            EntityRecord(f'binary_sensor.{name}_ladestatus', f'pack{index}', platform, 'battery_charging', None,
                         f'{name} Ladestatus')]
    return devices, entities


def energy_manager(model='HEMS'):
    """An energy manager announced through MQTT: values of the whole house, of the battery, the wallbox, the car
    and a heating rod on one device."""
    rows = (('sensor', 'batterie_soc', 'battery', '%', 'Batterie SoC'),
            ('sensor', 'batterie_min_soc', None, '%', 'Batterie Min-SoC'),
            ('sensor', 'batterieleistung', 'power', 'W', 'Batterieleistung'),
            ('sensor', 'heizstab_soll_leistung', 'power', 'W', 'Heizstab Soll-Leistung'),
            ('sensor', 'netzleistung', 'power', 'W', 'Netzleistung'),
            ('sensor', 'pv_gesamt', 'power', 'W', 'PV gesamt'),
            ('select', 'wallbox_modus', None, None, 'Wallbox-Modus'),
            ('number', 'ladestrom_setzen', None, 'A', 'Ladestrom setzen'),
            ('number', 'entladegrenze_setzen', None, 'W', 'Entladegrenze setzen'),
            ('number', 'e_auto_ziel_soc', None, '%', 'E-Auto Ziel-SoC'),
            ('binary_sensor', 'geschirrspuler_plan', None, None, 'Geschirrspüler (Plan)'),
            ('switch', 'e_auto_laden_stoppen', None, None, 'E-Auto Laden stoppen'),
            ('switch', 'ventilator', None, None, 'Ventilator'))
    return ([DeviceRecord('manager', 'Zentrale', 'Beispiel', model, 'mqtt')],
            [EntityRecord(f'{domain}.zentrale_{name}', 'manager', 'mqtt', device_class, unit, f'Zentrale {label}')
             for domain, name, device_class, unit, label in rows])


def together(*parts):
    return [row for devices, _ in parts for row in devices], [row for _, entities in parts for row in entities]


def test_victron_over_modbus_tcp_is_one_storage_read_by_the_modbus_plugin():
    (storage,) = detect(*victron_modbus_tcp(), registries=PLUGINS)[STORAGE]
    # No limit as the state of charge, no selection or number without the unit the plugins for entities need:
    # the plugin reads the GX itself and asks for its address. Offered, not preselected.
    assert (storage.name, storage.plugin, storage.values, storage.confidence, storage.device_id) == (
        'Victron GX (Speicher)', 'victron_modbus', {}, LOW, 'gx_system')
    # Nothing depends on a battery in the energy dashboard.
    assert detect(*victron_modbus_tcp(), {}, registries=PLUGINS)[STORAGE] == [storage]


def test_victron_entities_fill_state_of_charge_and_signed_power_never_a_limit():
    devices = [DeviceRecord('system', 'Victron', 'Victron Energy', 'Cerbo GX', 'gx')]
    entities = [
        EntityRecord('sensor.victron_battery_soc', 'system', 'victron_mqtt', 'battery', '%', 'Victron Battery SOC'),
        EntityRecord('sensor.victron_minimum_soc_limit', 'system', 'victron_mqtt', 'battery', '%', 'Victron Minimum SOC limit'),
        EntityRecord('sensor.victron_battery_power', 'system', 'victron_mqtt', 'power', 'W', 'Victron Battery power'),
        EntityRecord('sensor.victron_battery_charge_power', 'system', 'victron_mqtt', 'power', 'W',
                     'Victron Battery charge power'),
        EntityRecord('sensor.victron_grid_power', 'system', 'victron_mqtt', 'power', 'W', 'Victron Grid power'),
        EntityRecord('sensor.victron_pv_power', 'system', 'victron_mqtt', 'power', 'W', 'Victron PV power')]
    (storage,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert (storage.plugin, storage.confidence, storage.values) == ('victron_ha', HIGH, {
        'soc': 'sensor.victron_battery_soc', 'battery_power': 'sensor.victron_battery_power'})


def test_a_wallbox_reporting_the_cars_state_of_charge_is_a_wallbox_never_a_storage():
    found = detect(*openevse(), registries=PLUGINS)
    assert found[STORAGE] == []
    (wallbox,) = found[WALLBOX]
    # The charging power, not the momentary one; no switch releases charging, no phases: these stay empty.
    assert (wallbox.name, wallbox.plugin, wallbox.confidence, wallbox.values) == ('OpenEVSE (Wallbox)', 'generic', LOW, {
        'power': 'sensor.openevse_192_0_2_80_ladeleistung', 'current': 'number.openevse_192_0_2_80_ladegeschwindigkeit',
        'plugged': 'binary_sensor.openevse_192_0_2_80_fahrzeug_verbunden'})
    # Without a car integration the car the wallbox reports is offered, to be charged at this wallbox.
    (car,) = found[VEHICLE]
    assert (car.name, car.confidence, car.values) == ('OpenEVSE (E-Auto an der Wallbox)', LOW, {
        'soc_entity': 'sensor.openevse_192_0_2_80_ladezustand_des_fahrzeugs',
        'range_entity': 'sensor.openevse_192_0_2_80_reichweite_des_fahrzeugs'})
    assert pair([car], found[WALLBOX]) == {car.key: wallbox}


def test_one_charger_through_two_integrations_is_offered_once_and_its_network_client_never():
    found = detect(*together(openevse(), openevse_through_mqtt()), registries=PLUGINS)
    (wallbox,) = found[WALLBOX]
    # The one that fills more fields: here a switch releases charging.
    assert (wallbox.device_id, wallbox.confidence, wallbox.values) == ('evse_mqtt', LOW, {
        'power': 'sensor.ladepunkt_5301_ladeleistung', 'enable': 'switch.ladepunkt_5301_laden_erlaubt',
        'current': 'number.ladepunkt_5301_ladestrom', 'plugged': 'binary_sensor.ladepunkt_5301_fahrzeug_verbunden'})
    assert [row.wallbox for row in found[VEHICLE]] == [wallbox.key]
    assert found[STORAGE] == []
    # Two chargers stay two, each with its own car.
    second = openevse('evse2', '00005e005302')
    two = detect(*together(openevse_through_mqtt(), second), registries=PLUGINS)
    assert {row.device_id for row in two[WALLBOX]} == {'evse_mqtt', 'evse2'}
    assert pair(two[VEHICLE], two[WALLBOX]) == {f'{VEHICLE}:{row.device_id}': row for row in two[WALLBOX]}


@pytest.mark.parametrize('switch, released', [
    ('Wallbox Schalter Laden', True), ('Ladefreigabe', True), ('Charging enabled', True),
    ('Laden stoppen', False), ('PV-Überschussladen', False), ('Not-Halt', False), ('Charge pause', False),
    ('Phasenumschaltung', False), ('Tastensperre', False)])
def test_only_a_switch_that_releases_charging_is_the_enable_of_a_wallbox(switch, released):
    devices = [DeviceRecord('box', 'Wallbox Garage', 'Beispiel', 'Wallbox 11')]
    entities = [EntityRecord('sensor.wallbox_garage_leistung', 'box', 'modbus', 'power', 'W', 'Wallbox Garage Leistung'),
                EntityRecord('switch.wallbox_garage_schalter', 'box', 'modbus', None, None, f'Wallbox Garage {switch}')]
    (wallbox,) = detect(devices, entities, registries=PLUGINS)[WALLBOX]
    assert wallbox.confidence == LOW
    assert wallbox.values.get('enable') == ('switch.wallbox_garage_schalter' if released else None)


def test_a_car_integration_keeps_the_car_and_the_wallbox_reports_none():
    devices, entities = together(house(), openevse())
    found = detect(devices, entities, registries=PLUGINS)
    assert [row.name for row in found[VEHICLE]] == ['Volkswagen ID.3 (E-Auto)']


@pytest.mark.parametrize('platform', ['bms_ble', 'esphome'])
def test_battery_packs_are_left_out_next_to_a_storage_and_one_candidate_alone(platform):
    alone = detect(*packs(platform), registries=PLUGINS)
    (candidate,) = alone[STORAGE]
    # The power of a pack is signed: neither the charging nor the discharging power of the generic storage.
    assert (candidate.name, candidate.title, candidate.plugin, candidate.confidence, candidate.values) == (
        '3 Akkupacks (nur Messwerte)', 'Akkupack', 'generic', LOW, {'soc': 'sensor.0000000001_batterie'})
    assert [row.name for row in detect(*packs(platform, 1), registries=PLUGINS)[STORAGE]] == ['Akkupack (nur Messwerte)']
    behind = detect(*together(packs(platform), victron_modbus_tcp()), registries=PLUGINS)
    assert [row.name for row in behind[STORAGE]] == ['Victron GX (Speicher)']


def test_a_storage_that_reports_its_cells_and_can_be_controlled_stays_a_storage():
    devices = [DeviceRecord('akku', 'Akku', 'Eigenbau', 'Akku')]
    entities = [EntityRecord('sensor.akku_soc', 'akku', 'modbus', 'battery', '%', 'Akku SoC'),
                EntityRecord('sensor.akku_zellspannung_1', 'akku', 'modbus', 'voltage', 'V', 'Akku Zellspannung 1'),
                EntityRecord('sensor.akku_ladeleistung', 'akku', 'modbus', 'power', 'W', 'Akku Ladeleistung'),
                EntityRecord('number.akku_ladegrenze', 'akku', 'modbus', None, 'W', 'Akku Ladegrenze')]
    (storage,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert (storage.name, storage.values) == ('Eigenbau Akku (Speicher)', {
        'soc': 'sensor.akku_soc', 'charge_power': 'sensor.akku_ladeleistung', 'charge_limit': 'number.akku_ladegrenze'})


@pytest.mark.parametrize('model', ['HEMS', 'Steuerbox'])
def test_an_energy_manager_is_a_storage_through_home_assistant_with_its_state_of_charge_only(model):
    devices, entities = energy_manager(model)
    found = detect(devices, entities, {'battery_soc': 'sensor.zentrale_batterie_soc'}, registries=PLUGINS)
    (storage,) = found[STORAGE]
    # Not the target power of the heating rod, the mode of the wallbox or a charge current as fields of a storage.
    assert (storage.name, storage.plugin, storage.confidence, storage.values) == (
        f'Beispiel {model} (Speicher über Home Assistant)', 'generic', LOW, {'soc': 'sensor.zentrale_batterie_soc'})
    assert (found[WALLBOX], found[VEHICLE], found[APPLIANCE]) == ([], [], [])
    # Next to the storage it reports on, the storage comes first.
    both = detect(*together((devices, entities), victron_modbus_tcp()), registries=PLUGINS)[STORAGE]
    assert [row.plugin for row in both] == ['victron_modbus', 'generic']


def test_a_storage_field_stays_empty_rather_than_take_an_entity_of_another_role():
    devices = [DeviceRecord('akku', 'Akku', 'Eigenbau', 'Akku')]
    entities = [
        EntityRecord('sensor.akku_ladezustand', 'akku', 'modbus', 'battery', '%', 'Akku Ladezustand'),
        EntityRecord('sensor.akku_mindest_ladezustand', 'akku', 'modbus', 'battery', '%', 'Akku Mindest-Ladezustand'),
        # Signed: neither charging nor discharging. A target is no measurement, a disabled sensor has no state.
        EntityRecord('sensor.akku_leistung', 'akku', 'modbus', 'power', 'W', 'Akku Leistung'),
        EntityRecord('sensor.akku_ziel_entladeleistung', 'akku', 'modbus', 'power', 'W', 'Akku Ziel-Entladeleistung'),
        EntityRecord('sensor.akku_ladeleistung', 'akku', 'modbus', 'power', 'W', 'Akku Ladeleistung', disabled=True),
        EntityRecord('sensor.akku_ladeenergie', 'akku', 'modbus', 'energy', 'kWh', 'Akku Ladeenergie'),
        EntityRecord('select.akku_wallbox_modus', 'akku', 'modbus', None, None, 'Akku Wallbox-Modus'),
        EntityRecord('number.akku_ladestrom', 'akku', 'modbus', None, 'A', 'Akku Ladestrom'),
        EntityRecord('number.akku_entladegrenze', 'akku', 'modbus', None, 'W', 'Akku Entladegrenze')]
    (storage,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert (storage.confidence, storage.values) == (LOW, {
        'soc': 'sensor.akku_ladezustand', 'discharge_limit': 'number.akku_entladegrenze'})


def test_two_entities_that_fit_a_field_equally_leave_it_empty():
    devices = [DeviceRecord('akku', 'Akku', 'Eigenbau', 'Akku')]
    entities = [EntityRecord('sensor.akku_soc', 'akku', 'modbus', 'battery', '%', 'Akku SoC'),
                EntityRecord('sensor.akku_ladeleistung_a', 'akku', 'modbus', 'power', 'W', 'Akku Ladeleistung A'),
                EntityRecord('sensor.akku_ladeleistung_b', 'akku', 'modbus', 'power', 'W', 'Akku Ladeleistung B')]
    (storage,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert storage.values == {'soc': 'sensor.akku_soc'}


def test_entities_mirrored_from_another_home_assistant_are_not_offered_again():
    devices, entities = packs(count=1)
    # The mirror shows the entities of the other instance without their devices, or on the device of the instance.
    mirrored = [EntityRecord('sensor.0000000001_batterie_2', device, 'remote_homeassistant', 'battery', '%', '0000000001 Batterie')
                for device in (None, 'remote')]
    mirrored += [EntityRecord('sensor.0000000001_leistung_2', device, 'remote_homeassistant', 'power', 'W', '0000000001 Leistung')
                 for device in (None, 'remote')]
    found = detect([*devices, DeviceRecord('remote', 'Zweites Haus', 'Home Assistant', 'Home Assistant OS', 'remote')],
                   [*entities, *mirrored], registries=PLUGINS)
    assert [row.device_id for row in found[STORAGE]] == ['pack1']
    assert detect([DeviceRecord('remote', 'Zweites Haus', 'Home Assistant', 'Home Assistant OS', 'remote')], mirrored,
                  registries=PLUGINS)[STORAGE] == []


def test_a_plug_through_mqtt_is_an_appliance_by_its_name_with_its_own_switch():
    def plug(device, name):
        start = name.lower()
        return [DeviceRecord(device, name, 'Beispiel', 'Smart plug EU', 'mqtt')], [
            EntityRecord(f'switch.{start}', device, 'mqtt', None, None, name),
            EntityRecord(f'switch.{start}_power_outage_memory', device, 'mqtt', None, None, f'{name} Power outage memory',
                         category='config'),
            EntityRecord(f'sensor.{start}_power', device, 'mqtt', 'power', 'W', f'{name} Leistung'),
            EntityRecord(f'number.{start}_overload_protection', device, 'mqtt', None, 'W', f'{name} Overload protection',
                         category='config'),
            EntityRecord(f'binary_sensor.{start}_stecker', device, 'mqtt', 'plug', None, f'{name} Stecker',
                         category='diagnostic')]
    found = detect(*together(plug('washer', 'Waschmaschine'), plug('lamp', 'Stehlampe')), registries=PLUGINS)
    (row,) = found[APPLIANCE]
    assert (row.device_id, row.confidence, row.values) == ('washer', HIGH, {
        'kind': 'washer', 'power_entity': 'sensor.waschmaschine_power', 'entity': 'switch.waschmaschine'})
    assert (found[STORAGE], found[WALLBOX], found[VEHICLE]) == ([], [], [])


# --- Cars of TeslaMate (MQTT sensors): with a device (discovery, YAML with a device block) and without ----------------

def teslamate_package():
    """Andreas' package: one device ``teslamate_car_1`` (Tesla, "Model 3 (TeslaMate)") with German entity names."""
    devices = [DeviceRecord('tesla', 'Tesla', 'Tesla', 'Model 3 (TeslaMate)', 'mqtt-entry', ('teslamatecar1',))]
    rows = (('sensor', 'tesla_ladestand', 'battery', '%', 'Ladestand'), ('sensor', 'tesla_ladelimit', None, '%', 'Ladelimit'),
            ('sensor', 'tesla_ladezustand', None, None, 'Ladezustand'), ('sensor', 'tesla_ladeleistung', 'power', 'kW', 'Ladeleistung'),
            ('sensor', 'tesla_ladestrom', 'current', 'A', 'Ladestrom'), ('sensor', 'tesla_phasen', None, None, 'Phasen'),
            ('sensor', 'tesla_geladen_in_dieser_sitzung', 'energy', 'kWh', 'Geladen in dieser Sitzung'),
            ('sensor', 'tesla_zeit_bis_voll', 'duration', 'h', 'Zeit bis voll'), ('sensor', 'tesla_reichweite', 'distance', 'km', 'Reichweite'),
            ('sensor', 'tesla_zustand', None, None, 'Zustand'), ('binary_sensor', 'tesla_angesteckt', 'plug', None, 'Angesteckt'))
    return devices, [EntityRecord(f'{domain}.{name}', 'tesla', 'mqtt', device_class, unit, label)
                     for domain, name, device_class, unit, label in rows]


def teslamate_discovery():
    """TeslaMate with MQTT discovery as its documentation names the entities: ``tesla_1_…``, three ranges, two levels."""
    devices = [DeviceRecord('car1', 'Tesla 1', '', '', 'mqtt-entry', ('teslamatecar1',))]
    rows = (('sensor', 'tesla_1_battery', 'battery', '%', 'Battery Level'), ('sensor', 'tesla_1_usable_battery', 'battery', '%', 'Usable Battery Level'),
            ('sensor', 'tesla_1_range_estimated', 'distance', 'km', 'Range (Estimated)'),
            ('sensor', 'tesla_1_range_rated', 'distance', 'km', 'Range (Rated)'), ('sensor', 'tesla_1_range_ideal', 'distance', 'km', 'Range (Ideal)'),
            ('binary_sensor', 'tesla_1_plug', 'plug', None, 'Plugged In'), ('sensor', 'tesla_1_charger_power', 'power', 'kW', 'Charger Power'),
            ('sensor', 'tesla_1_charge_limit', None, '%', 'Charge Limit'), ('sensor', 'tesla_1_state', None, None, 'Car State'))
    return devices, [EntityRecord(f'{domain}.{name}', 'car1', 'mqtt', device_class, unit, label)
                     for domain, name, device_class, unit, label in rows]


def teslamate_without_device(*prefixes):
    """Sensors written by hand for one or more cars, with no device block: only their ids say Tesla."""
    rows = (('sensor', 'battery_level', 'battery', '%', 'Battery Level'), ('sensor', 'range', 'distance', 'km', 'Range'),
            ('binary_sensor', 'plugged_in', 'plug', None, 'Plugged In'), ('sensor', 'charger_power', 'power', 'kW', 'Charger Power'),
            ('sensor', 'charge_limit', None, '%', 'Charge Limit'))
    return [], [EntityRecord(f'{domain}.{prefix}_{name}', None, 'mqtt', device_class, unit, f'{prefix} {label}')
                for prefix in prefixes for domain, name, device_class, unit, label in rows]


def test_a_car_of_teslamate_is_a_vehicle_not_a_storage():
    """The charging power next to the state of charge made it a house battery."""
    found = detect(*teslamate_package(), registries=PLUGINS)
    assert found[STORAGE] == [] and found[WALLBOX] == []
    (car,) = found[VEHICLE]
    assert (car.name, car.confidence, car.plugin, car.device_id) == ('Tesla Model 3 (TeslaMate) (E-Auto)', HIGH, None, 'tesla')
    # The charge limit and the charging state are no state of charge, the plug sensor needs no mapping of states.
    assert car.values == {'soc_entity': 'sensor.tesla_ladestand', 'range_entity': 'sensor.tesla_reichweite',
                          'connected_entity': 'binary_sensor.tesla_angesteckt'}


def test_a_car_of_teslamate_discovery_takes_the_battery_level_and_the_estimated_range():
    found = detect(*teslamate_discovery(), registries=PLUGINS)
    assert found[STORAGE] == []
    (car,) = found[VEHICLE]
    # Its device says nothing but "teslamate_car_1" and "Tesla 1": still sure, the words say car.
    assert (car.name, car.confidence) == ('Tesla 1 (E-Auto)', HIGH)
    assert car.values == {'soc_entity': 'sensor.tesla_1_battery', 'range_entity': 'sensor.tesla_1_range_estimated',
                          'connected_entity': 'binary_sensor.tesla_1_plug'}


def test_the_usable_level_is_taken_when_a_car_reports_nothing_else():
    devices, entities = teslamate_discovery()
    only = [row for row in entities if row.entity_id != 'sensor.tesla_1_battery']
    (car,) = detect(devices, only, registries=PLUGINS)[VEHICLE]
    assert car.values['soc_entity'] == 'sensor.tesla_1_usable_battery'


def test_a_car_without_a_device_is_found_by_the_words_in_its_entity_ids():
    devices, entities = teslamate_without_device('tesla')
    found = detect(devices, entities, registries=PLUGINS)
    assert found[STORAGE] == [] and found[WALLBOX] == []
    (car,) = found[VEHICLE]
    # No maker, no device: the user confirms. No device either to look for the other entities on.
    assert (car.name, car.confidence, car.device_id, car.key) == ('Tesla (E-Auto)', LOW, None, 'vehicle:loose:tesla')
    assert car.values == {'soc_entity': 'sensor.tesla_battery_level', 'range_entity': 'sensor.tesla_range',
                          'connected_entity': 'binary_sensor.tesla_plugged_in'}


def test_two_cars_without_a_device_are_two_vehicles():
    cars = detect(*teslamate_without_device('tesla_1', 'teslamate_car_2'), registries=PLUGINS)[VEHICLE]
    assert {car.name: car.values['soc_entity'] for car in cars} == {
        'Tesla 1 (E-Auto)': 'sensor.tesla_1_battery_level', 'Teslamate Car 2 (E-Auto)': 'sensor.teslamate_car_2_battery_level'}


def test_a_tesla_that_is_a_house_battery_or_a_charger_is_no_car():
    devices = [DeviceRecord('wall', 'Powerwall', 'Tesla', 'Powerwall 2'), DeviceRecord('conn', 'Wall Connector', 'Tesla', 'Wall Connector Gen 3')]
    entities = [EntityRecord('sensor.wall_charge', 'wall', 'powerwall', 'battery', '%', 'Powerwall Charge'),
                EntityRecord('sensor.wall_power', 'wall', 'powerwall', 'power', 'W', 'Powerwall Power'),
                EntityRecord('sensor.conn_power', 'conn', 'tesla_wall_connector', 'power', 'W', 'Wall Connector Power'),
                EntityRecord('binary_sensor.conn_plug', 'conn', 'tesla_wall_connector', 'plug', None, 'Vehicle connected'),
                # Loose sensors of the Powerwall, a Tesla's power and a charge level without range or plug.
                EntityRecord('sensor.tesla_powerwall_percentage_charged', None, 'mqtt', 'battery', '%', 'Powerwall Charged'),
                EntityRecord('sensor.tesla_powerwall_range', None, 'mqtt', 'distance', 'km', 'Powerwall Range'),
                EntityRecord('sensor.tesla_wall_connector_power', None, 'mqtt', 'power', 'W', 'Wall Connector Power'),
                EntityRecord('sensor.tesla_battery_level', None, 'mqtt', 'battery', '%', 'Tesla Battery Level')]
    found = detect(devices, entities, registries=PLUGINS)
    assert found[VEHICLE] == []
    assert [row.name for row in found[STORAGE]] == ['Tesla Powerwall 2 (Speicher)']


def test_an_sma_storage_is_offered_with_its_plugin_but_not_as_a_sure_match():
    # Home Assistant reads the web interface of the inverter; the plugin needs Modbus TCP, which may be off.
    devices = [DeviceRecord('sma', 'Sunny Tripower', 'SMA', 'STP10.0-3SE-40')]
    entities = [EntityRecord('sensor.sma_battery_soc_total', 'sma', 'sma', 'battery', '%', 'Battery SOC Total'),
                EntityRecord('sensor.sma_battery_power_charge_total', 'sma', 'sma', 'power', 'W', 'Battery Power Charge Total')]
    (storage,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert (storage.plugin, storage.values) == ('sma_modbus', {}) and storage.confidence != HIGH
    # A PV inverter without battery is no storage.
    pv = [EntityRecord('sensor.sma_grid_power', 'sma', 'sma', 'power', 'W', 'Grid Power')]
    assert detect(devices, pv, registries=PLUGINS)[STORAGE] == []


def test_a_phone_and_a_wallbox_next_to_a_teslamate_car_stay_what_they_are():
    devices, entities = teslamate_package()
    other_devices, other_entities = house()
    found = detect([*devices, *other_devices], [*entities, *other_entities], registries=PLUGINS)
    assert sorted(row.name for row in found[VEHICLE]) == ['Tesla Model 3 (TeslaMate) (E-Auto)', 'Volkswagen ID.3 (E-Auto)']
    assert [row.name for row in found[STORAGE]] == ['Huawei LUNA2000 (Speicher)']
    assert [row.plugin for row in found[WALLBOX]] == ['goe_http_v2']


def test_entities_the_setup_uses_already_leave_the_car_out():
    devices, entities = teslamate_package()
    assert detect(devices, entities, taken={'sensor.tesla_ladestand'}, registries=PLUGINS)[VEHICLE] == []
    loose = teslamate_without_device('tesla')[1]
    assert detect([], loose, taken={'sensor.tesla_range'}, registries=PLUGINS)[VEHICLE][0].values.keys() == {'soc_entity', 'connected_entity'}


# --- The devices and entities of this integration are never offered ---------------------------------------------------

def own_devices():
    """What the integration registers itself, as seen live: the device of a vehicle ("Tesla") carries its state of charge,
    its range and its power, the model is the one of its wallbox; the hub carries the storage."""
    devices = [DeviceRecord('own-car', 'Tesla', '', 'go-e Charger – lokale HTTP-API v2', 'own-entry'),
               DeviceRecord('own-hub', 'EOS Energiezentrale', 'Akkudoktor', 'Energiezentrale', 'own-entry')]
    car = (('sensor', 'tesla_car', 'power', 'kW', 'Tesla Ladeleistung'), ('sensor', 'tesla_car_soc', 'battery', '%', 'Tesla Ladestand'),
           ('sensor', 'tesla_range', 'distance', 'km', 'Tesla Reichweite'), ('sensor', 'tesla_car_status', None, None, 'Tesla Status'))
    hub = (('sensor', 'battery_soc', 'battery', '%', 'Batterie Ladestand'), ('sensor', 'battery', 'power', 'kW', 'Batterie Leistung'),
           ('sensor', 'car_soc', 'battery', '%', 'Auto Ladestand'))
    return devices, [*(EntityRecord(f'{domain}.{name}', 'own-car', 'eos_energiezentrale', device_class, unit, label)
                       for domain, name, device_class, unit, label in car),
                     *(EntityRecord(f'{domain}.ez_{name}', 'own-hub', 'eos_energiezentrale', device_class, unit, label)
                       for domain, name, device_class, unit, label in hub)]


def test_the_devices_of_this_integration_are_offered_as_nothing():
    """The vehicle of the setup was offered again as "E-Auto an der Wallbox" (and as a wallbox): its model says go-e."""
    found = detect(*own_devices(), registries=PLUGINS)
    assert found == {STORAGE: [], VEHICLE: [], WALLBOX: [], APPLIANCE: []}


def test_the_entities_of_this_integration_are_left_out_of_a_device_that_has_others():
    """A device shared with another integration (same hardware) stays a candidate for what the other one reports."""
    devices, entities = teslamate_package()
    mixed = [*entities, EntityRecord('sensor.tesla_own_soc', 'tesla', 'eos_energiezentrale', 'battery', '%', 'Tesla Ladestand')]
    (car,) = detect(devices, mixed, registries=PLUGINS)[VEHICLE]
    assert car.values['soc_entity'] == 'sensor.tesla_ladestand'


def test_next_to_the_devices_of_this_integration_only_the_real_ones_are_found():
    own_devs, own_entities = own_devices()
    devices, entities = teslamate_package()
    found = detect([*own_devs, *devices], [*own_entities, *entities], registries=PLUGINS)
    assert [(row.device_id, row.name) for row in found[VEHICLE]] == [('tesla', 'Tesla Model 3 (TeslaMate) (E-Auto)')]
    assert found[STORAGE] == [] and found[WALLBOX] == []


# Program start (Home Connect) -----------------------------------------------------------------
PROGRAMS = ('dishcare_dishwasher_program_eco_50', 'dishcare_dishwasher_program_auto_1')


def home_connect(*, chosen='dishcare_dishwasher_program_eco_50', remote_start=True, state=True, program_select=True):
    """A German Home Connect dishwasher: entity ids and names in German, translation keys as in every language."""
    devices = [DeviceRecord('dish', 'Geschirrspüler', 'Example', 'DW-100')]
    entities = [
        EntityRecord('switch.geschirrspuler_power', 'dish', 'home_connect', None, None, 'Geschirrspüler Netzschalter', 'power'),
        EntityRecord('sensor.geschirrspuler_programmfortschritt', 'dish', 'home_connect', None, '%', 'Programmfortschritt', 'program_progress'),
        EntityRecord('select.geschirrspuler_ausgewahltes_programm', 'dish', 'home_connect', None, None,
                     'Ausgewähltes Programm', 'selected_program', None, False, (*PROGRAMS, 'dishcare_dishwasher_program_pre_rinse'), chosen)]
    if program_select:
        entities.append(EntityRecord('select.geschirrspuler_aktives_programm', 'dish', 'home_connect', None, None,
                                     'Aktives Programm', 'active_program', None, False, PROGRAMS, ''))
    if remote_start:
        entities.append(EntityRecord('binary_sensor.geschirrspuler_fernstart', 'dish', 'home_connect', None, None,
                                     'Fernstart', 'remote_start'))
    if state:
        entities.append(EntityRecord('sensor.geschirrspuler_betriebszustand', 'dish', 'home_connect', 'enum', None,
                                     'Betriebszustand', 'operation_state'))
    return devices, entities


def test_a_home_connect_dishwasher_is_started_by_its_program_and_its_power_switch_only_switches_it_on():
    (dishwasher,) = detect(*home_connect())[APPLIANCE]
    assert (dishwasher.confidence, dishwasher.values) == (HIGH, {
        'kind': 'dishwasher', 'entity': 'select.geschirrspuler_aktives_programm',
        'program': 'dishcare_dishwasher_program_eco_50',
        'release_entity': 'binary_sensor.geschirrspuler_fernstart',
        'state_entity': 'sensor.geschirrspuler_betriebszustand',
        'state_ready': ['ready'], 'state_running': ['run', 'delayedstart'],
        'power_switch': 'switch.geschirrspuler_power'})
    assert dishwasher.values['entity'] != dishwasher.values['power_switch']


@pytest.mark.parametrize('chosen', ['', 'dishcare_dishwasher_program_pre_rinse'])
def test_the_program_is_left_empty_when_nothing_startable_is_chosen_on_the_device(chosen):
    """Choosing it would be a guess; the pre-rinse program can be selected but not started from afar."""
    (dishwasher,) = detect(*home_connect(chosen=chosen))[APPLIANCE]
    assert dishwasher.values['program'] == '' and dishwasher.values['entity'].startswith('select.')


def test_a_home_connect_dishwasher_without_release_or_state_entity_gets_only_what_it_has():
    (dishwasher,) = detect(*home_connect(remote_start=False, state=False))[APPLIANCE]
    assert dishwasher.values == {'kind': 'dishwasher', 'entity': 'select.geschirrspuler_aktives_programm',
                                 'program': 'dishcare_dishwasher_program_eco_50',
                                 'power_switch': 'switch.geschirrspuler_power'}


def test_a_home_connect_appliance_without_program_selection_keeps_the_power_switch_as_before():
    (dishwasher,) = detect(*home_connect(program_select=False))[APPLIANCE]
    assert dishwasher.values == {'kind': 'dishwasher', 'entity': 'switch.geschirrspuler_power'}


def test_entities_are_recognized_by_their_translation_key_whatever_their_names_and_ids_say():
    devices, entities = home_connect()
    renamed = [replace(row, entity_id=f'{row.domain}.opaque_{index}', name=f'Entity {index}') for index, row in enumerate(entities)]
    keys = {row.entity_id: row.key for row in renamed}
    (dishwasher,) = detect(devices, renamed)[APPLIANCE]
    found = {keys[dishwasher.values[field]] for field in ('entity', 'release_entity', 'state_entity', 'power_switch')}
    assert found == {'active_program', 'remote_start', 'operation_state', 'power'}


# Numbers in the registries -----------------------------------------------------------------------------------
def numbers_allowed():
    """Home Assistant demands text from new devices; the registry of a running one can still hold numbers."""
    return patch.object(dr, '_validate_str', lambda name, value: value)


class NumbersInTheRegistries(HomeAssistantCase):
    """Some integrations keep numbers where Home Assistant expects text (a model ``16``, a unique id ``12345``):
    a device that has nothing to do with energy must not stop the detection."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Home Assistant reports a number as unique id to the integration, which needs the loader.
        loader.async_setup(self.hass)
        with numbers_allowed(), patch.object(self.hass.config_entries, 'async_setup', new=AsyncMock(return_value=True)):
            self.ids = await add_house(self.hass, {**HOUSE, 'meter': (0, 16, 'Meter', [
                ('sensor', 'demo', 'meter_value', None, None, 'Meter')])})
        er.async_get(self.hass).async_get_or_create('sensor', 'demo', 12345, suggested_object_id='meter_serial',
                                                    device_id=self.ids['meter'])
        # Last, as Home Assistant itself stumbles over a number as device name when it names new entities.
        self.name_a_device(self.ids['meter'], 7)

    def name_a_device(self, device_id, name):
        with numbers_allowed():
            dr.async_get(self.hass).async_update_device(device_id, name=name)

    async def test_the_detection_runs_and_still_finds_the_house(self):
        found = detect(*records(self.hass), registries=PLUGINS)
        assert [row.name for row in found[STORAGE]] == ['Huawei LUNA2000 (Speicher)']
        assert [row.name for row in found[VEHICLE]] == ['Volkswagen ID.3 (E-Auto)']

    async def test_numbers_are_read_as_text_and_a_zero_stays(self):
        devices, entities = records(self.hass)
        meter = next(row for row in devices if row.id == self.ids['meter'])
        assert (meter.name, meter.manufacturer, meter.model) == ('7', '0', '16')
        serial = next(row for row in entities if row.entity_id == 'sensor.meter_serial')
        assert serial.unique_id == '12345'

    async def test_a_found_device_with_a_number_as_its_name_gets_a_label(self):
        self.name_a_device(self.ids['luna'], 7)
        (storage,) = detect(*records(self.hass), registries=PLUGINS)[STORAGE]
        assert found_label(self.hass, storage, {}) == '7 (Huawei LUNA2000)'
