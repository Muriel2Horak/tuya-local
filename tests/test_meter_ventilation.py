"""Regressions for ventilation controls sharing a device with passive reports."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.humidifier import (
    HumidifierAction,
    HumidifierDeviceClass,
    HumidifierEntityFeature,
)

from custom_components.tuya_local.fan import TuyaLocalFan
from custom_components.tuya_local.helpers.device_config import TuyaDeviceConfig
from custom_components.tuya_local.humidifier import TuyaLocalHumidifier


def appliance(profile, state):
    """Use real mapping rules and a shared in-memory device without transport."""
    device = SimpleNamespace(
        has_returned_state=True,
        get_property=state.get,
        async_set_properties=AsyncMock(),
    )
    config = TuyaDeviceConfig(f"{profile}.yaml")
    entities = {}
    for entry in config.all_entities():
        if entry.entity == "fan":
            entities[entry.name or "fan"] = TuyaLocalFan(device, entry)
        elif entry.entity == "humidifier":
            entities["humidifier"] = TuyaLocalHumidifier(device, entry)
    return device, entities


async def test_ceiling_fan_batches_start_and_preserves_independent_controls():
    state = {"60": False, "61": "nature", "62": 50, "63": "forward", "106": False}
    device, entities = appliance("keyun_rgb_ceilingfan", state)
    fan = entities["fan"]
    assert fan.supported_features == (
        FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
        | FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
        | FanEntityFeature.DIRECTION
        | FanEntityFeature.OSCILLATE
    )
    assert fan.preset_modes == ["fresh", "nature"]
    assert fan.preset_mode == "nature"
    assert fan.current_direction == "forward"
    assert fan.oscillating is False
    assert fan.is_on is False
    await fan.async_turn_on(percentage=70, preset_mode="fresh")
    device.async_set_properties.assert_awaited_once_with(
        {"60": True, "61": "fresh", "62": 70}
    )
    state.update({"60": True, "61": "fresh", "62": 70})
    await fan.async_set_direction("reverse")
    await fan.async_oscillate(True)
    await fan.async_set_preset_mode("nature")
    await fan.async_set_percentage(0)
    assert device.async_set_properties.await_args_list[1:] == [
        call({"63": "reverse"}),
        call({"106": True}),
        call({"61": "nature"}),
        call({"60": False}),
    ]


async def test_shared_fan_and_humidifier_ignore_meter_updates():
    state = {"1": True, "13": 55, "14": 42, "23": "level_2", "24": "auto", "101": False}
    device, entities = appliance("breville_smartmisttop_humidifier", state)
    fan, humidifier = entities["fan"], entities["humidifier"]
    assert fan.speed_count == 5
    assert fan.percentage_step == 20
    assert humidifier.supported_features == HumidifierEntityFeature.MODES
    assert humidifier.device_class == HumidifierDeviceClass.HUMIDIFIER
    assert (humidifier.min_humidity, humidifier.max_humidity) == (30, 95)
    assert humidifier.target_humidity_step == 5
    assert "Auto humidity" in humidifier.available_modes
    for power in (0, 270, 0):
        report = {"18": 130, "19": power, "20": 2300}
        state.update(report)
        for entity in (fan, humidifier):
            entity.on_receive(report, full_poll=False)
            assert entity.is_on is True
        assert fan.percentage == 40
        assert humidifier.mode == "auto"
        assert humidifier.current_humidity == 42
        assert humidifier.target_humidity == 55
        assert humidifier.action == HumidifierAction.HUMIDIFYING
    device.async_set_properties.assert_not_awaited()
    state["101"] = True
    assert humidifier.action == HumidifierAction.IDLE
    await humidifier.async_set_mode("Auto humidity")
    await humidifier.async_set_humidity(60)
    await fan.async_set_percentage(56)
    await humidifier.async_turn_off()
    state["1"] = False
    assert fan.is_on is False
    assert humidifier.action == HumidifierAction.OFF
    await humidifier.async_turn_on()
    assert device.async_set_properties.await_args_list == [
        call({"24": "adjust_humi"}),
        call({"13": 60}),
        call({"23": "level_3"}),
        call({"1": False}),
        call({"1": True}),
    ]


async def test_discrete_humidity_and_mode_share_a_single_dp():
    state = {"1": False, "3": "50", "4": "Sleep", "6": 55}
    device, entities = appliance("aerium_dh12w_dehumidifier", state)
    unit = entities["humidifier"]
    assert unit.device_class == HumidifierDeviceClass.DEHUMIDIFIER
    assert (unit.min_humidity, unit.max_humidity, unit.target_humidity_step) == (
        40,
        60,
        10,
    )
    assert unit.target_humidity == 50
    assert unit.mode == "normal"
    await unit.async_set_mode("continuous")
    state["3"] = "0"
    assert unit.mode == "continuous"
    assert unit.target_humidity is None
    await unit.async_set_humidity(40)
    await entities["fan"].async_set_percentage(65)
    assert device.async_set_properties.await_args_list == [
        call({"3": "0"}),
        call({"3": "40"}),
        call({"4": "Low", "1": True}),
    ]


async def test_spray_level_can_stop_without_switching_off_the_device():
    device, entities = appliance("advwin_humidifier", {"1": True, "23": 3})
    fan = entities["Spray level"]
    assert (
        fan.supported_features == FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_OFF
    )
    assert fan.percentage == 50
    assert fan.speed_count == 6
    assert fan.percentage_step == pytest.approx(100 / 6)
    assert fan.preset_modes == []
    assert fan.preset_mode is fan.current_direction is fan.oscillating is None
    with pytest.raises(NotImplementedError):
        await fan.async_set_preset_mode("sleep")
    with pytest.raises(NotImplementedError):
        await fan.async_set_direction("reverse")
    with pytest.raises(NotImplementedError):
        await fan.async_oscillate(True)
    await fan.async_turn_on(percentage=100)
    await fan.async_set_percentage(50)
    await fan.async_turn_off()
    assert device.async_set_properties.await_args_list == [
        call({"23": 6}),
        call({"23": 3}),
        call({"23": 0}),
    ]


async def test_ventilation_controls_without_independent_switches():
    device, entities = appliance("holtop_cfa500t_erv", {"103": 3, "8": 60, "106": 55})
    fan, humidifier = entities["Exhaust"], entities["humidifier"]
    assert fan.is_on and humidifier.is_on
    assert fan.percentage == 60
    assert fan.supported_features == FanEntityFeature.SET_SPEED
    assert not humidifier.supported_features
    assert humidifier.available_modes is None
    assert humidifier.action is None
    with pytest.raises(NotImplementedError):
        await fan.async_turn_off()
    with pytest.raises(NotImplementedError):
        await humidifier.async_set_mode("auto")
    with pytest.raises(NotImplementedError):
        _ = humidifier.mode
    device.has_returned_state = False
    assert not fan.is_on and not humidifier.is_on
    device.async_set_properties.assert_not_awaited()


async def test_preset_only_diffuser_cannot_set_speed():
    device, entities = appliance(
        "cadence_aroma_diffuser", {"2": True, "103": "continued"}
    )
    fan = entities["fan"]
    assert fan.percentage is None
    assert fan.percentage_step is None
    assert fan.speed_count == 0
    assert fan.preset_mode == "continuous"
    await fan.async_set_percentage(50)
    device.async_set_properties.assert_not_awaited()
    await fan.async_set_preset_mode("intermittent")
    device.async_set_properties.assert_awaited_once_with({"103": "indirect"})
