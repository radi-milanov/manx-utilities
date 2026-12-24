"""Today, yesterday, week and month sensors for comparing with the Manx Utilities app."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ManxUtilitiesCoordinator

SENSORS = (
    SensorEntityDescription(
        key="kwh_today",
        name="kWh today",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="cost_today",
        name="Cost today",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="kwh_yesterday",
        name="kWh yesterday",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="cost_yesterday",
        name="Cost yesterday",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="kwh_week",
        name="kWh this week",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="cost_week",
        name="Cost this week",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="kwh_month",
        name="kWh this month",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="cost_month",
        name="Cost this month",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="kwh_year",
        name="kWh this year",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="cost_year",
        name="Cost this year",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="kwh_last_year",
        name="kWh last year",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="cost_last_year",
        name="Cost last year",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="unit_rate",
        name="Unit rate",
        native_unit_of_measurement="GBP/kWh",
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="standing_charge",
        name="Standing charge",
        native_unit_of_measurement="GBP/day",
        suggested_display_precision=4,
    ),
    SensorEntityDescription(
        key="data_up_to",
        name="Data up to",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_poll",
        name="Last poll",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

# Only for prepayment accounts: added once the account shows a working balance
BALANCE_SENSORS = (
    SensorEntityDescription(
        key="credit_balance",
        name="Credit balance",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="GBP",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="credit_days_left",
        name="Days of credit left",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=1,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator: ManxUtilitiesCoordinator = entry.runtime_data
    async_add_entities(ManxSensor(coordinator, entry, d) for d in SENSORS)

    added = False

    @callback
    def add_balance_sensors() -> None:
        nonlocal added
        if added or not coordinator.has_balance:
            return
        added = True
        async_add_entities(ManxSensor(coordinator, entry, d) for d in BALANCE_SENSORS)

    add_balance_sensors()
    if not added:
        entry.async_on_unload(coordinator.async_add_listener(add_balance_sensors))


class ManxSensor(CoordinatorEntity[ManxUtilitiesCoordinator], SensorEntity):
    """One value from the latest poll."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ManxUtilitiesCoordinator,
        entry: ConfigEntry,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Manx Utilities",
            manufacturer="Manx Utilities",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> float | datetime | None:
        return self.coordinator.data.get(self.entity_description.key)
