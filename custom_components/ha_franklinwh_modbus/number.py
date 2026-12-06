# Copyright (C) 2026 Harry Xue
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Number entities for the FranklinWH Modbus integration.

Four Number entities:

1. FranklinReserveNumber (self-consumption, TOU) - each tracks a
   "dirty" flag and a "hw_baseline" value to manage register
   15508/15509, which mirror each other's value on the aGate (writing
   one changes what the other reads back).

   Behavior when this Number's mode IS the currently active hardware
   mode:
     - Setting the value pushes it to hardware immediately.
       - On success, the displayed value is the new value, dirty
         clears.
       - On failure, the displayed value is reset back to what it was
         before the change, dirty clears (the hardware value is
         unchanged, so this keeps HA and hardware in agreement).
     - On every coordinator poll, the displayed value is set from the
       hardware register (this register is reliable while its mode is
       active, so external changes made via the FranklinWH app or
       cloud are picked up automatically).

   Behavior when this Number's mode is NOT the currently active mode:
     - Setting the value only updates the display; nothing is written
       to hardware. Dirty is set.
     - On every coordinator poll, the displayed value is left
       unchanged (this register mirrors the other mode's register
       while inactive, so its readback is not meaningful here).

   select.py's mode-switch handler resolves this Number once its mode
   becomes active: if dirty, its value is pushed to hardware; if not
   dirty, its displayed value is set from hardware.

   The value and dirty flag persist across HA restarts via
   RestoreEntity.

2. FranklinBatteryPowerNumber (charge, discharge) - a power setpoint
   read by the corresponding battery charge/discharge switch in
   switch.py when the switch is turned on. While that direction's
   command is ACTIVE, setting the value also rewrites the aGate's
   WSetPct in place (the API's live power-adjustment fast path); see
   the class docstring.

3. FranklinBatteryDurationNumber (charge, discharge) - the auto-release
   duration in minutes per direction. 0 means "not set" - the
   watchdog_hours option is used instead.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from franklinwh_local_api import OperatingMode
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EntityCategory, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    BATTERY_DURATION_MAX_MIN,
    BATTERY_DURATION_MIN_MIN,
    BATTERY_DURATION_STEP_MIN,
    BATTERY_POWER_MIN_W,
    BATTERY_POWER_STEP_W,
    DEFAULT_BATTERY_DURATION_MIN,
    DEFAULT_BATTERY_POWER_W,
    DOMAIN,
    FALLBACK_BATTERY_POWER_MAX_W,
    RESERVE_PCT_MAX,
    RESERVE_PCT_MIN,
    RESERVE_PCT_STEP,
)
from .coordinator import FranklinWHCoordinator
from .direct_connect import DirectConnectClient, DirectConnectError
from .entity import FranklinWHBaseEntity

_LOGGER = logging.getLogger(__name__)


class FranklinReserveNumber(FranklinWHBaseEntity, RestoreEntity, NumberEntity):
    """Reserve % Number for one operating mode (self-consumption or
    TOU). See module docstring for the dirty-flag behavior."""

    _attr_native_min_value = RESERVE_PCT_MIN
    _attr_native_max_value = RESERVE_PCT_MAX
    _attr_native_step = RESERVE_PCT_STEP
    _attr_mode = NumberMode.SLIDER
    _attr_native_unit_of_measurement = "%"
    _attr_icon = "mdi:percent-box"

    def __init__(
        self,
        coordinator: FranklinWHCoordinator,
        mode: OperatingMode,
    ) -> None:
        super().__init__(coordinator)
        self._mode = mode
        self._is_dirty: bool = False
        self._attr_native_value: float | None = None

        if mode == OperatingMode.SELF_CONSUMPTION:
            self._attr_translation_key = "self_consumption_reserve"
            self._attr_unique_id = f"{coordinator.entry.entry_id}_self_consumption_reserve"
            self._hw_field = "self_reserve_pct"
        else:
            self._attr_translation_key = "tou_reserve"
            self._attr_unique_id = f"{coordinator.entry.entry_id}_tou_reserve"
            self._hw_field = "tou_reserve_pct"

    async def _async_setter(self, pct: int) -> None:
        if self._mode == OperatingMode.SELF_CONSUMPTION:
            await self.coordinator.client.async_set_self_reserve_pct(pct)
        else:
            await self.coordinator.client.async_set_tou_reserve_pct(pct)

    @property
    def is_dirty(self) -> bool:
        return self._is_dirty

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"is_dirty": self._is_dirty}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (
            None, "unknown", "unavailable"
        ):
            self._attr_native_value = float(last_state.state)
            self._is_dirty = bool(last_state.attributes.get("is_dirty", False))
        elif self.coordinator.data is not None:
            self._attr_native_value = float(
                getattr(self.coordinator.data, self._hw_field)
            )
            self._is_dirty = False

    async def async_set_native_value(self, value: float) -> None:
        if self.coordinator.cloud_client is not None:
            # Cloud Control path: the Cloud API's workMode parameter
            # addresses each mode's reserve independently, so this
            # value can always be pushed immediately regardless of
            # which mode is currently active - the dirty-flag/mode-
            # matching logic below exists only to work around the
            # local Modbus hardware limitation where registers
            # 15508/15509 mirror each other. See LIMITATIONS.md.
            previous_value = self._attr_native_value
            self._attr_native_value = value
            try:
                await self.coordinator.cloud_client.async_update_soc_cloud(
                    self._mode, int(value)
                )
            except Exception:
                _LOGGER.warning(
                    "Failed to push %s reserve via Cloud Control - reverting "
                    "to previous value", self._mode.value, exc_info=True,
                )
                self._attr_native_value = previous_value
            self._is_dirty = False
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
            return

        current_mode = (
            self.coordinator.data.operating_mode
            if self.coordinator.data is not None
            else None
        )

        if current_mode == self._mode:
            previous_value = self._attr_native_value
            self._attr_native_value = value
            try:
                await self._async_setter(int(value))
            except Exception:
                _LOGGER.warning(
                    "Failed to push %s reserve to hardware - reverting to "
                    "previous value", self._mode.value, exc_info=True,
                )
                self._attr_native_value = previous_value
            self._is_dirty = False
        else:
            self._attr_native_value = value
            self._is_dirty = True

        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        if self.coordinator.data is not None:
            current_mode = self.coordinator.data.operating_mode
            if current_mode == self._mode:
                # This Number's register is only meaningful while its
                # mode is active - track it. External changes (cloud,
                # official app) are picked up here automatically.
                hw_value = getattr(self.coordinator.data, self._hw_field)
                self._attr_native_value = float(hw_value)
                self._is_dirty = False
            # else: a different mode is active, so this register just
            # mirrors that mode's value - leave the displayed value
            # and dirty flag untouched.

        super()._handle_coordinator_update()

    @callback
    def sync_from_hardware(self, hw_value: int) -> None:
        """Set the displayed value from a hardware read without
        writing to hardware."""
        self._attr_native_value = float(hw_value)
        self._is_dirty = False
        self.async_write_ha_state()

    async def async_push_to_hardware(self) -> None:
        """Write the current displayed value to hardware and clear
        dirty."""
        if self._attr_native_value is None:
            return
        await self._async_setter(int(self._attr_native_value))
        self._is_dirty = False
        self.async_write_ha_state()


class FranklinBatteryPowerNumber(FranklinWHBaseEntity, RestoreEntity, NumberEntity):
    """Power setpoint (W) for one battery command direction.

    Read by the corresponding switch in switch.py when the command is
    turned on. While that direction's command is ACTIVE, setting the
    value also rewrites the aGate's WSetPct in place (the API's live
    power-adjustment fast path - no disable/enable cycle); the
    auto-release deadline is left untouched. While no command is active
    (or the opposite direction is active) the value is saved locally
    only - the aGate is not touched at all, and in particular changing
    the charge value while a discharge is active must NOT release the
    discharge.

    The max value is the battery's M702 nameplate rating, read once at
    setup time; the step is 1W (BOX input, so there is no
    slider-coarseness penalty).
    """

    _attr_native_min_value = BATTERY_POWER_MIN_W
    _attr_native_max_value = FALLBACK_BATTERY_POWER_MAX_W
    _attr_native_step = BATTERY_POWER_STEP_W
    _attr_native_unit_of_measurement = "W"
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: FranklinWHCoordinator,
        key: str,
        direction: str,
    ) -> None:
        super().__init__(coordinator)
        self._direction = direction
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        # charge = arrow up, discharge = arrow down (mirror pair, same
        # family as the battery command power sensors).
        self._attr_icon = (
            "mdi:battery-arrow-up" if direction == "charge" else "mdi:battery-arrow-down"
        )
        # Instance-level override of the class attribute: the real
        # nameplate max from the M702 init read (or the fallback).
        self._attr_native_max_value = coordinator.max_power_for(direction)
        self._attr_native_value: float = min(
            float(DEFAULT_BATTERY_POWER_W), self._attr_native_max_value
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (
            None, "unknown", "unavailable"
        ):
            # Clamp in case the stored value is outside the real
            # nameplate range (e.g. set back when the max was the
            # hardcoded 5000W).
            self._attr_native_value = min(
                max(float(last_state.state), self._attr_native_min_value),
                self._attr_native_max_value,
            )

    async def async_set_native_value(self, value: float) -> None:
        previous_value = self._attr_native_value
        self._attr_native_value = value

        data = self.coordinator.data
        if data is not None:
            if self._direction == "charge":
                active = data.battery_command_charge_w > 0
            else:
                active = data.battery_command_discharge_w > 0
            if active:
                # Live rewrite: the API's fast path rewrites WSetPct in
                # place (single register write + read-back verify) and
                # does not touch the auto-release watchdog, so the
                # original stop time is preserved.
                try:
                    if self._direction == "charge":
                        await self.coordinator.client.async_start_battery_charge(
                            power_w=value
                        )
                    else:
                        await self.coordinator.client.async_start_battery_discharge(
                            power_w=value
                        )
                except Exception:
                    _LOGGER.warning(
                        "Failed to rewrite the active battery %s setpoint to "
                        "%.0fW on the aGate - reverting to %.0fW",
                        self._direction,
                        value,
                        previous_value,
                        exc_info=True
                    )
                    self._attr_native_value = previous_value

        # Not active (or the opposite direction is active): the value is
        # saved locally only and takes effect the next time this
        # direction's switch is turned on.
        self.async_write_ha_state()


class FranklinBatteryDurationNumber(
    FranklinWHBaseEntity, RestoreEntity, NumberEntity
):
    """Auto-release duration (minutes) for one battery command direction.

    0 means "not set" - the watchdog_hours option is used instead.
    Read by the corresponding switch in switch.py when the command is
    turned on; persisted across restarts via RestoreEntity.
    """

    _attr_native_min_value = BATTERY_DURATION_MIN_MIN
    _attr_native_max_value = BATTERY_DURATION_MAX_MIN
    _attr_native_step = BATTERY_DURATION_STEP_MIN
    _attr_native_unit_of_measurement = "min"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: FranklinWHCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self._attr_native_value: float = float(DEFAULT_BATTERY_DURATION_MIN)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (
            None, "unknown", "unavailable"
        ):
            self._attr_native_value = float(last_state.state)

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()


# --- Export cap (Direct Connect, not Modbus) --------------------------------
MAX_EXPORT_UNCAPPED_W = -1
MAX_EXPORT_MAX_W = 30000
MAX_EXPORT_POLL = timedelta(minutes=5)


class FranklinMaxExportNumber(FranklinWHBaseEntity, NumberEntity):
    """The aGate's grid export cap in watts; -1 means no cap.

    SunSpec Modbus has no register for this, so it is read and written over
    the aGate's Direct Connect socket (TCP 9000, command 1903, field
    maxExportPower) on the same host as the Modbus connection. It is read
    every 5 minutes on its own schedule, not on the Modbus poll. A write is a
    full-block read-modify-write that is confirmed by reading it back; if the
    read-back does not match, the change is refused and the old value stays.
    """

    _attr_translation_key = "max_export_power"
    _attr_native_min_value = MAX_EXPORT_UNCAPPED_W
    _attr_native_max_value = MAX_EXPORT_MAX_W
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:transmission-tower-export"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: FranklinWHCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_max_export_power"
        self._client = DirectConnectClient(coordinator.entry.data[CONF_HOST])
        self._attr_native_value: float | None = None
        self._last_error: str | None = None
        self._read_ok = False

    @property
    def available(self) -> bool:
        return self._read_ok

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "uncapped": self._attr_native_value == MAX_EXPORT_UNCAPPED_W,
            "source": "Direct Connect cmd 1903 maxExportPower",
            "last_error": self._last_error,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        # Modbus polls do not carry this value; keep our own state.
        return

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_poll, MAX_EXPORT_POLL)
        )
        self.hass.async_create_task(self._async_poll())

    async def _async_poll(self, _now: Any = None) -> None:
        try:
            watts = await self._client.async_get_max_export_w()
        except (DirectConnectError, ValueError, TypeError) as err:
            self._last_error = str(err)
            if self._read_ok:
                _LOGGER.warning("Could not read export cap from %s: %s", self._client.host, err)
            self._read_ok = False
        else:
            self._attr_native_value = float(watts)
            self._last_error = None
            self._read_ok = True
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Let homeassistant.update_entity force a fresh read."""
        await self._async_poll()

    async def async_set_native_value(self, value: float) -> None:
        watts = int(round(value))
        if watts < 0 and watts != MAX_EXPORT_UNCAPPED_W:
            raise HomeAssistantError("Export cap must be -1 (no cap) or 0 W and up")
        try:
            got, others = await self._client.async_set_max_export_w(watts)
        except DirectConnectError as err:
            self._last_error = str(err)
            await self._async_poll()
            raise HomeAssistantError(f"Export cap not changed: {err}") from err
        if others:
            _LOGGER.warning(
                "Export cap set to %s W on %s; these other 1903 fields also read "
                "differently afterwards (possibly live values): %s",
                got, self._client.host, ", ".join(others),
            )
        _LOGGER.info("Export cap on %s set to %s W (confirmed by read-back)", self._client.host, got)
        self._attr_native_value = float(got)
        self._last_error = None
        self._read_ok = True
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: FranklinWHCoordinator = hass.data[DOMAIN][entry.entry_id]

    self_reserve_number = FranklinReserveNumber(coordinator, OperatingMode.SELF_CONSUMPTION)
    tou_reserve_number = FranklinReserveNumber(coordinator, OperatingMode.TOU)
    charge_power_number = FranklinBatteryPowerNumber(
        coordinator, "battery_charge_power", "charge"
    )
    discharge_power_number = FranklinBatteryPowerNumber(
        coordinator, "battery_discharge_power", "discharge"
    )
    charge_duration_number = FranklinBatteryDurationNumber(
        coordinator, "battery_charge_duration"
    )
    discharge_duration_number = FranklinBatteryDurationNumber(
        coordinator, "battery_discharge_duration"
    )

    coordinator.self_reserve_number = self_reserve_number
    coordinator.tou_reserve_number = tou_reserve_number
    coordinator.charge_power_number = charge_power_number
    coordinator.discharge_power_number = discharge_power_number
    coordinator.charge_duration_number = charge_duration_number
    coordinator.discharge_duration_number = discharge_duration_number
    max_export_number = FranklinMaxExportNumber(coordinator)

    async_add_entities(
        [
            self_reserve_number,
            tou_reserve_number,
            charge_power_number,
            discharge_power_number,
            charge_duration_number,
            discharge_duration_number,
            max_export_number,
        ]
    )
