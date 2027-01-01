"""Regression tests for thermal entity reads and isolated data point writes."""

from unittest.mock import AsyncMock, Mock, call

import pytest
from homeassistant.components.climate import ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.components.water_heater import WaterHeaterEntityFeature
from homeassistant.const import UnitOfTemperature

from custom_components.tuya_local.climate import TuyaLocalClimate
from custom_components.tuya_local.helpers.device_config import TuyaEntityConfig
from custom_components.tuya_local.water_heater import TuyaLocalWaterHeater


def thermal(kind, *points):
    """Use real mapping logic with synthetic raw data and no device transport."""
    raw, dps = {}, []
    types = {str: "string", bool: "boolean", int: "integer"}
    for index, (name, value, options) in enumerate(points, 1):
        raw[str(index)] = value
        dps.append({"id": index, "type": types[type(value)], "name": name, **options})
    device = Mock(async_set_properties=AsyncMock(), async_set_property=AsyncMock())
    device.get_property.side_effect = raw.get
    platform = "climate" if kind is TuyaLocalClimate else "water_heater"
    config = TuyaEntityConfig(Mock(), {"entity": platform, "dps": dps})
    return kind(device, config), device


@pytest.mark.parametrize("kind", [TuyaLocalClimate, TuyaLocalWaterHeater])
async def test_scaled_target_and_monitoring(kind):
    """A target command scales the setpoint without writing the temperature sensor."""
    unit, device = thermal(
        kind,
        (
            "temperature",
            210,
            {
                "range": {"min": 100, "max": 400},
                "mapping": [{"scale": 10, "step": 5}],
                "unit": "C",
            },
        ),
        ("current_temperature", 197, {"readonly": True, "mapping": [{"scale": 10}]}),
        ("temperature_unit", "invalid", {}),
    )
    assert unit.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert (unit.min_temp, unit.max_temp) == (10, 40)
    assert unit.native_current_temperature == 19.7
    assert unit.native_target_temperature == 21
    assert unit.precision == 0.1
    assert unit.target_temperature_step == 0.5
    await unit.async_set_temperature(temperature=22.5)
    device.async_set_properties.assert_awaited_once_with({"1": 225})
    device.async_set_property.assert_not_called()


@pytest.mark.parametrize("kind", [TuyaLocalClimate, TuyaLocalWaterHeater])
def test_device_limits_take_precedence(kind):
    """Honor device-reported units and limits over the generic profile."""
    unit, _ = thermal(
        kind,
        ("temperature", 70, {"unit": "C", "range": {"min": 5, "max": 90}}),
        ("temperature_unit", "F", {}),
        ("min_temperature", 60, {}),
        ("max_temperature", 85, {}),
    )
    assert unit.native_temperature_unit == UnitOfTemperature.FAHRENHEIT
    assert (unit.min_temp, unit.max_temp) == (60, 85)
    assert unit.precision == 1


@pytest.mark.parametrize(
    ("kind", "mode", "active", "features"),
    [
        (
            TuyaLocalClimate,
            "hvac_mode",
            "heat",
            ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF,
        ),
        (
            TuyaLocalWaterHeater,
            "operation_mode",
            "electric",
            WaterHeaterEntityFeature.ON_OFF,
        ),
    ],
)
async def test_power_switch_preserves_target(kind, mode, active, features):
    """Power cycling a boolean mode must not replace the target or operating settings."""
    unit, device = thermal(
        kind,
        (
            mode,
            False,
            {
                "mapping": [
                    {"dps_val": False, "value": "off"},
                    {"dps_val": True, "value": active},
                ]
            },
        ),
        ("temperature", 24, {}),
        ("hvac_action", "heating", {}),
    )
    assert unit.supported_features & features == features
    if kind is TuyaLocalClimate:
        assert unit.hvac_mode is HVACMode.OFF
        assert unit.hvac_action is HVACAction.OFF
    else:
        assert unit.current_operation == "off"
        assert not unit.is_away_mode_on
    await unit.async_turn_on()
    await unit.async_turn_off()
    assert device.async_set_property.await_args_list == [
        call("1", True),
        call("1", False),
    ]
    device.async_set_properties.assert_not_called()


@pytest.mark.parametrize(
    ("targets", "expected"),
    [
        ({"target_temp_low": 17}, {"1": 17}),
        ({"target_temp_high": 24}, {"2": 24}),
        ({"target_temp_low": 17, "target_temp_high": 24}, {"1": 17, "2": 24}),
    ],
)
async def test_range_writes_are_atomic(targets, expected):
    """Single-sided changes leave the other bound alone. A full range uses one write."""
    unit, device = thermal(
        TuyaLocalClimate,
        ("target_temp_low", 18, {"range": {"min": 5, "max": 25}}),
        ("target_temp_high", 26, {"unit": "C", "range": {"min": 15, "max": 35}}),
    )
    assert unit.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    assert not unit.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert (
        unit.native_target_temperature_low,
        unit.native_target_temperature_high,
    ) == (18, 26)
    assert (unit.min_temp, unit.max_temp) == (5, 35)
    assert unit.target_temperature_step == 1
    assert unit.native_temperature_unit == UnitOfTemperature.CELSIUS
    await unit.async_set_temperature(**targets)
    device.async_set_properties.assert_awaited_once_with(expected)
    device.async_set_property.assert_not_called()


@pytest.mark.parametrize(
    ("name", "current", "target", "feature"),
    [
        ("fan_mode", "low", "high", ClimateEntityFeature.FAN_MODE),
        ("swing_mode", "off", "vertical", ClimateEntityFeature.SWING_MODE),
        (
            "swing_horizontal_mode",
            "off",
            "left",
            ClimateEntityFeature.SWING_HORIZONTAL_MODE,
        ),
        ("preset_mode", "eco", "comfort", ClimateEntityFeature.PRESET_MODE),
    ],
)
async def test_optional_mode_controls(name, current, target, feature):
    """Translate only the selected control, leaving heating and temperature unchanged."""
    options = {
        "mapping": [
            {"dps_val": "A", "value": current},
            {"dps_val": "B", "value": target},
        ]
    }
    unit, device = thermal(
        TuyaLocalClimate,
        ("temperature", 20, {}),
        (name, "A", options),
        ("hvac_mode", "heat", {}),
        ("hvac_action", "heating", {}),
    )
    assert unit.supported_features & feature
    assert unit.hvac_mode is HVACMode.HEAT
    assert unit.hvac_action is HVACAction.HEATING
    assert getattr(unit, name) == current
    assert getattr(unit, name + "s") == [current, target]
    await getattr(unit, "async_set_" + name)(target)
    device.async_set_properties.assert_awaited_once_with({"2": "B"})
    device.async_set_property.assert_not_called()


async def test_climate_humidity_and_preset():
    """Changing humidity must not implicitly alter the preset or temperature."""
    unit, device = thermal(
        TuyaLocalClimate,
        ("humidity", 50, {"range": {"min": 30, "max": 75}}),
        ("current_humidity", 60, {}),
        ("preset_mode", "normal", {}),
        ("temperature", 21, {}),
        ("hvac_mode", "heat", {}),
    )
    assert unit.supported_features & ClimateEntityFeature.TARGET_HUMIDITY
    assert (unit.min_humidity, unit.max_humidity) == (30, 75)
    assert (unit.target_humidity, unit.current_humidity) == (50, 60)
    await unit.async_set_humidity(45)
    device.async_set_properties.assert_awaited_once_with({"1": 45})
    await unit.async_set_temperature(preset_mode="eco", temperature=18)
    await unit.async_set_hvac_mode(HVACMode.OFF)
    assert device.async_set_properties.await_args_list == [
        call({"1": 45}),
        call({"3": "eco"}),
        call({"4": 18}),
        call({"5": "off"}),
    ]
    device.async_set_property.assert_not_called()


async def test_climate_without_controls():
    """Unsupported controls must fail without writing data."""
    unit, device = thermal(
        TuyaLocalClimate,
        (
            "current_temperature",
            2164,
            {"mapping": [{"scale": 100}], "precision": 1, "unit": "C"},
        ),
    )
    assert unit.native_current_temperature == 21.6
    assert unit.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert unit.hvac_modes == [HVACMode.AUTO]
    assert unit.hvac_mode is HVACMode.AUTO
    assert unit.hvac_action is None
    assert unit.current_humidity is unit.min_humidity is unit.max_humidity is None
    assert unit.min_temp is unit.max_temp is None
    assert unit.target_temperature_step == 1
    for name in ("fan_mode", "swing_mode", "swing_horizontal_mode", "preset_mode"):
        assert getattr(unit, name + "s") is None
        with pytest.raises(NotImplementedError):
            getattr(unit, name)
        with pytest.raises(NotImplementedError):
            await getattr(unit, "async_set_" + name)("off")
    for attr in (
        "native_target_temperature",
        "native_target_temperature_high",
        "native_target_temperature_low",
        "target_humidity",
    ):
        with pytest.raises(NotImplementedError):
            getattr(unit, attr)
    with pytest.raises(NotImplementedError):
        await unit.async_set_hvac_mode(HVACMode.OFF)
    with pytest.raises(NotImplementedError):
        await unit.async_set_humidity(40)
    with pytest.raises(NotImplementedError):
        await unit.async_set_temperature(temperature=22)
    device.async_set_property.assert_not_called()
    device.async_set_properties.assert_not_called()


async def test_water_heater_away_restores_default_mode():
    """An embedded away mode is exposed separately and returns to the configured default."""
    unit, device = thermal(
        TuyaLocalWaterHeater,
        (
            "operation_mode",
            "holiday",
            {
                "mapping": [
                    {"dps_val": "holiday", "value": "away"},
                    {"dps_val": "normal", "value": "electric", "default": True},
                    {"dps_val": "save", "value": "eco"},
                ]
            },
        ),
        ("temperature", 50, {}),
    )
    assert unit.supported_features & WaterHeaterEntityFeature.AWAY_MODE
    assert not unit.supported_features & WaterHeaterEntityFeature.ON_OFF
    assert unit.is_away_mode_on
    assert unit.current_operation == "eco"
    assert unit.operation_list == ["electric", "eco"]
    await unit.async_turn_away_mode_off()
    await unit.async_set_temperature(operation_mode="eco", temperature=45)
    await unit.async_turn_away_mode_on()
    assert device.async_set_properties.await_args_list == [
        call({"1": "normal"}),
        call({"1": "save"}),
        call({"2": 45}),
        call({"1": "holiday"}),
    ]
    device.async_set_property.assert_not_called()


async def test_separate_away_switch_and_read_only_target():
    """A dedicated away switch preserves the selected operation and read-only setpoint."""
    unit, device = thermal(
        TuyaLocalWaterHeater,
        ("operation_mode", "electric", {}),
        ("away_mode", False, {}),
        ("temperature", 50, {"readonly": True}),
    )
    assert unit.supported_features == (
        WaterHeaterEntityFeature.AWAY_MODE | WaterHeaterEntityFeature.OPERATION_MODE
    )
    assert not unit.is_away_mode_on
    await unit.async_turn_away_mode_on()
    await unit.async_turn_away_mode_off()
    with pytest.raises(TypeError, match="read only"):
        await unit.async_set_temperature(temperature=55)
    assert device.async_set_properties.await_args_list == [
        call({"2": True}),
        call({"2": False}),
    ]
    device.async_set_property.assert_not_called()


async def test_monitor_only_water_heater():
    """A temperature-only entity advertises no control options."""
    unit, device = thermal(
        TuyaLocalWaterHeater, ("current_temperature", 115, {"unit": "F"})
    )
    assert not unit.supported_features
    assert unit.native_current_temperature == 115
    assert unit.native_temperature_unit == UnitOfTemperature.FAHRENHEIT
    assert unit.native_target_temperature is unit.precision is None
    assert unit.min_temp is unit.max_temp is None
    assert unit.target_temperature_step == 1
    assert unit.operation_list == []
    assert unit.current_operation is unit.is_away_mode_on is None
    for action in (unit.async_turn_away_mode_on, unit.async_turn_away_mode_off):
        with pytest.raises(NotImplementedError):
            await action()
    for request in ({"operation_mode": "eco"}, {"temperature": 45}):
        with pytest.raises(NotImplementedError):
            await unit.async_set_temperature(**request)
    device.async_set_properties.assert_not_called()
    device.async_set_property.assert_not_called()
