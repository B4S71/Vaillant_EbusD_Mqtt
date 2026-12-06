"""Combined heating/cooling climate entity over the coordinator state."""
from __future__ import annotations

from datetime import datetime, timedelta

import voluptuous as vol
from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .const import (
    COOLING_MAX_TEMP,
    DAYS,
    DEVICE_HEATING,
    DOMAIN,
    HEATING_MIN_TEMP,
    T_HC1_FLOW_TEMP,
    T_HC1_PUMP_STATUS,
    T_HEATING_TIMER,
    T_OUTSIDE_TEMP,
    T_ROOM_HUMIDITY,
    T_Z1_COOLING_TEMP,
    T_Z1_DAY_TEMP,
    T_Z1_NIGHT_TEMP,
    T_Z1_OPMODE,
    T_Z1_OPMODE_COOLING,
    T_Z1_ROOM_TEMP,
    TEMP_STEP,
    WEEKDAY_TO_DAY,
)
from .coordinator import VaillantCoordinator, VaillantEntity
from .timeprog import (
    is_in_day_window,
    next_window_boundary,
    payload_from_slots,
    slots_from_day,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: VaillantCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities([VaillantHeatingClimate(coordinator)])

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "set_heating_time_program",
        {
            vol.Required("day"): vol.In(DAYS),
            vol.Required("slots"): vol.All(
                cv.ensure_list,
                [vol.Schema({vol.Required("from"): str, vol.Required("to"): str})],
            ),
        },
        "async_set_time_program",
    )


class VaillantHeatingClimate(VaillantEntity, ClimateEntity):
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT, HVACMode.COOL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        | ClimateEntityFeature.PRESET_MODE
    )
    _attr_preset_modes = ["none", "comfort", "sleep"]
    _attr_min_temp = HEATING_MIN_TEMP
    _attr_max_temp = COOLING_MAX_TEMP
    _attr_target_temperature_step = TEMP_STEP

    def __init__(self, coordinator: VaillantCoordinator) -> None:
        super().__init__(coordinator, DEVICE_HEATING)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_heating"
        self._boundary_unsub: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.coordinator.signal, self._handle_coordinator_update
            )
        )
        self.async_on_remove(self._cancel_boundary_timer)
        self._schedule_next_boundary()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_next_boundary()
        self.async_write_ha_state()

    @callback
    def _handle_schedule_boundary(self, _now: datetime) -> None:
        self._boundary_unsub = None
        self._schedule_next_boundary()
        self.async_write_ha_state()

    @callback
    def _cancel_boundary_timer(self) -> None:
        if self._boundary_unsub is not None:
            self._boundary_unsub()
            self._boundary_unsub = None

    @callback
    def _schedule_next_boundary(self) -> None:
        self._cancel_boundary_timer()
        now = dt_util.now()
        day = WEEKDAY_TO_DAY[now.weekday()]
        day_data = self.coordinator.get_timer_day(T_HEATING_TIMER, day)
        boundary = next_window_boundary(now, day_data) + timedelta(seconds=1)
        self._boundary_unsub = async_track_point_in_time(
            self.hass, self._handle_schedule_boundary, boundary
        )

    def _is_night_period(self, now: datetime | None = None) -> bool:
        """Return True when heating is currently in its night/setback period."""
        mode = self.coordinator.get_str(T_Z1_OPMODE)
        if mode == "night":
            return True
        if mode == "day":
            return False
        now = now or dt_util.now()
        day = WEEKDAY_TO_DAY[now.weekday()]
        in_day = is_in_day_window(
            now, self.coordinator.get_timer_day(T_HEATING_TIMER, day)
        )
        if in_day is None:
            return False
        return not in_day

    def _active_heating_temp_topic(self) -> str:
        return T_Z1_NIGHT_TEMP if self._is_night_period() else T_Z1_DAY_TEMP

    @property
    def hvac_mode(self) -> HVACMode:
        heat = self.coordinator.get_str(T_Z1_OPMODE)
        cool = self.coordinator.get_str(T_Z1_OPMODE_COOLING)
        heat_off = heat in (None, "off")
        cool_off = cool in (None, "off")
        if heat_off and cool_off:
            return HVACMode.OFF
        if cool_off:
            return HVACMode.HEAT
        if heat_off:
            return HVACMode.COOL
        return HVACMode.AUTO

    @property
    def hvac_action(self) -> HVACAction:
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        # hmu/State's enum mixes case: "ready"/"error"/"heating_water" are
        # lowercase but "Heating"/"Cooling" are capitalized.
        state = (self.coordinator.hmu_state or "").lower()
        if state == "heating":
            return HVACAction.HEATING
        if state == "cooling":
            return HVACAction.COOLING
        if state in ("ready", "heating_water", "error"):
            return HVACAction.IDLE
        return self._hvac_action_fallback()

    def _hvac_action_fallback(self) -> HVACAction:
        """Heuristic used while hmu/State hasn't reported a usable value yet.

        Mirrors a hand-built HA automation the user already relied on: pump
        duty decides idle-vs-running, the active op mode decides heat-vs-cool
        when only one circuit is on, and flow-vs-room temperature breaks the
        tie when both (or neither) op mode is conclusive.
        """
        pump = self.coordinator.get_float(T_HC1_PUMP_STATUS)
        if not pump:
            return HVACAction.IDLE
        heat = self.coordinator.get_str(T_Z1_OPMODE)
        cool = self.coordinator.get_str(T_Z1_OPMODE_COOLING)
        if cool not in (None, "off") and heat in (None, "off"):
            return HVACAction.COOLING
        if heat not in (None, "off") and cool in (None, "off"):
            return HVACAction.HEATING
        flow = self.coordinator.get_float(T_HC1_FLOW_TEMP)
        room = self.coordinator.get_float(T_Z1_ROOM_TEMP)
        if flow is not None and room is not None:
            if flow < room - 0.5:
                return HVACAction.COOLING
            if flow > room + 0.5:
                return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def native_current_temperature(self) -> float | None:
        return self.coordinator.get_float(T_Z1_ROOM_TEMP)

    @property
    def native_target_temperature_high(self) -> float | None:
        return self.coordinator.get_float(T_Z1_COOLING_TEMP)

    @property
    def native_target_temperature_low(self) -> float | None:
        return self.coordinator.get_float(self._active_heating_temp_topic())

    @property
    def preset_mode(self) -> str:
        if self.hvac_mode == HVACMode.COOL:
            return "comfort" if self.coordinator.get_str(T_Z1_OPMODE_COOLING) == "day" else "none"
        mode = self.coordinator.get_str(T_Z1_OPMODE)
        if mode == "day":
            return "comfort"
        if mode == "night":
            return "sleep"
        return "none"

    @property
    def extra_state_attributes(self) -> dict:
        attrs: dict = {
            "heating_period": "night" if self._is_night_period() else "day",
        }
        humidity = self.coordinator.get_float(T_ROOM_HUMIDITY)
        if humidity is not None:
            attrs["current_humidity"] = humidity
        outside = self.coordinator.get_float(T_OUTSIDE_TEMP)
        if outside is not None:
            attrs["outside_temperature"] = outside
        attrs["time_program"] = {
            day: [
                {"from": s[0], "to": s[1]}
                for s in slots_from_day(
                    self.coordinator.get_timer_day(T_HEATING_TIMER, day)
                )
            ]
            for day in DAYS
        }
        return attrs

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        heat_val, cool_val = {
            HVACMode.OFF: ("off", "off"),
            HVACMode.HEAT: ("auto", "off"),
            HVACMode.COOL: ("off", "auto"),
            HVACMode.AUTO: ("auto", "auto"),
        }.get(hvac_mode, ("auto", "auto"))
        await self.coordinator.async_publish_scalar(T_Z1_OPMODE, heat_val)
        await self.coordinator.async_publish_scalar(T_Z1_OPMODE_COOLING, cool_val)

    async def async_set_temperature(self, **kwargs) -> None:
        high = kwargs.get("target_temp_high")
        low = kwargs.get("target_temp_low")
        heating_topic = self._active_heating_temp_topic()

        if high is not None and low is not None:
            high_val = float(high)
            low_val = float(low)
            high_changed = self.coordinator.get_float(T_Z1_COOLING_TEMP) != high_val
            low_changed = self.coordinator.get_float(heating_topic) != low_val
            if high_changed or not low_changed:
                await self.coordinator.async_publish_scalar(T_Z1_COOLING_TEMP, high_val)
            if low_changed or not high_changed:
                await self.coordinator.async_publish_scalar(heating_topic, low_val)
            return

        if high is not None:
            await self.coordinator.async_publish_scalar(T_Z1_COOLING_TEMP, float(high))
        if low is not None:
            await self.coordinator.async_publish_scalar(heating_topic, float(low))

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if self.hvac_mode == HVACMode.COOL:
            val = "day" if preset_mode == "comfort" else "auto"
            await self.coordinator.async_publish_scalar(T_Z1_OPMODE_COOLING, val)
            return
        val = {"comfort": "day", "sleep": "night"}.get(preset_mode, "auto")
        await self.coordinator.async_publish_scalar(T_Z1_OPMODE, val)

    async def async_set_time_program(self, day: str, slots: list[dict]) -> None:
        payload = payload_from_slots([(s["from"], s["to"]) for s in slots])
        await self.coordinator.async_publish_timer(T_HEATING_TIMER, day, payload)
