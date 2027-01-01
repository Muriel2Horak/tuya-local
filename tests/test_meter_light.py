"""Offline light regressions for shared meter devices and alternate light controls."""

from types import SimpleNamespace
from unittest.mock import call

import pytest
from homeassistant.components.light import EFFECT_OFF, ColorMode, LightEntityFeature

from custom_components.tuya_local.const import DOMAIN
from custom_components.tuya_local.device import TuyaLocalDevice
from custom_components.tuya_local.helpers.device_config import (
    TuyaDeviceConfig,
    TuyaEntityConfig,
)
from custom_components.tuya_local.light import TuyaLocalLight


@pytest.fixture
def device(mocker):
    """Use the real DP cache with a disconnected transport and recorded writes."""
    mocker.patch("tinytuya.Device").return_value.parent = None
    hass = SimpleNamespace(data={DOMAIN: {}})
    dev = TuyaLocalDevice("Test", "test", "example.invalid", "", "auto", None, hass)
    mocker.patch.object(dev, "async_set_properties")
    return dev


def light_for(device, profile, dps):
    config = TuyaDeviceConfig(profile + ".yaml")
    (light,) = (c for c in config.all_entities() if c.entity == "light")
    for key, value in dps.items():
        device.anticipate_property_value(key, value)
    return TuyaLocalLight(device, light)


async def test_socket_meter_frames_preserve_nightlight(device, mocker):
    """Power-only updates must keep the light state, including packed colour."""
    light = light_for(device, "moes_rgb_socket", {})
    snapshots = []

    async def frames():
        yield {"1": True, "2": "colour", "3": 255, "5": "0080000078ff80", "105": 20}
        yield {"104": 500, "105": 900, "106": 2300}
        yield {"101": False, "105": 0}
        yield {"1": False}

    def snapshot():
        snapshots.append(
            (device.get_property("105"), light.is_on, light.brightness, light.hs_color)
        )

    mocker.patch.object(device, "async_receive", frames)
    mocker.patch.object(light, "schedule_update_ha_state", side_effect=snapshot)
    light.hass = mocker.Mock()
    device._children = [light]
    await device.receive_loop()
    assert snapshots == [
        (20, True, 128, (120, 100)),
        (900, True, 128, (120, 100)),
        (0, True, 128, (120, 100)),
        (0, False, 128, (120, 100)),
    ]
    assert not light.available
    device.async_set_properties.assert_not_called()


async def test_socket_scene_on_and_off_preserve_outlet(device):
    light = light_for(device, "moes_rgb_socket", {"1": True, "2": "white", "101": True})
    assert light.supported_color_modes == {ColorMode.WHITE, ColorMode.HS}
    assert light.supported_features == LightEntityFeature.EFFECT
    assert "Scene 2" in light.effect_list and light.effect == EFFECT_OFF
    await light.async_turn_on()
    device.async_set_properties.assert_not_called()
    await light.async_turn_on(effect="Scene 2")
    device.anticipate_property_value("2", "scene_2")
    assert light.effect == "Scene 2"
    await light.async_turn_on(effect="Scene 2")
    await light.async_turn_on(effect=EFFECT_OFF)
    await light.async_turn_off()
    assert device.async_set_properties.await_args_list == [
        call({"2": "scene_2"}),
        call({"2": "white"}),
        call({"1": False}),
    ]


async def test_rgb_mode_and_brightness_use_same_color_packet(device):
    light = light_for(
        device,
        "rgbcw_lightbulbv2",
        {"1": False, "2": "white", "3": 255, "4": 0, "5": "ff00000000ffff"},
    )
    assert light.color_mode == ColorMode.COLOR_TEMP
    assert light.color_temp_kelvin == 2700
    await light.async_turn_on(hs_color=(120, 100), brightness=255)
    device.async_set_properties.assert_awaited_once_with(
        {"1": True, "2": "colour", "5": "00ff000078ffff"}
    )
    for key, value in device.async_set_properties.await_args.args[0].items():
        device.anticipate_property_value(key, value)
    assert light.color_temp_kelvin is None
    assert light.hs_color == (120, 100)
    await light.async_turn_on(brightness=128)
    device.async_set_properties.assert_awaited_with({"5": "0080000078ff80"})


@pytest.mark.parametrize(("kelvin", "raw"), [(1500, 0), (8500, 255)])
async def test_group_temperature_clamped_to_bulb_range(device, kelvin, raw):
    light = light_for(device, "rgbcw_lightbulbv2", {"1": True, "2": "colour"})
    assert (light.min_color_temp_kelvin, light.max_color_temp_kelvin) == (2700, 6500)
    await light.async_turn_on(color_temp_kelvin=kelvin, brightness=1)
    device.async_set_properties.assert_awaited_once_with(
        {"2": "white", "3": 25, "4": raw}
    )


async def test_named_palette_and_effect_share_one_control(device):
    light = light_for(device, "tylohelo_sl2_sauna", {"101": 0})
    assert not light.is_on
    assert light.supported_color_modes == {ColorMode.HS}
    await light.async_turn_on()
    device.anticipate_property_value("101", 1)
    assert light.is_on
    await light.async_turn_on(hs_color=(239, 100))
    device.anticipate_property_value("101", 4)
    assert light.hs_color == (240, 100)
    await light.async_turn_on(effect="Rainbow")
    device.anticipate_property_value("101", 8)
    assert light.effect == "Rainbow"
    await light.async_turn_off()
    assert device.async_set_properties.await_args_list == [
        call({"101": 1}),
        call({"101": 4}),
        call({"101": 8}),
        call({"101": 0}),
    ]


async def test_brightness_only_control_uses_zero_for_off(device):
    light = light_for(device, "petrust_tkwf002_petfountain", {"12": 0})
    assert light.supported_color_modes == {ColorMode.BRIGHTNESS}
    assert light.supported_features == 0
    assert not light.is_on
    await light.async_turn_on()
    device.anticipate_property_value("12", 4)
    assert light.is_on and light.brightness == 255
    await light.async_turn_off()
    assert device.async_set_properties.await_args_list == [
        call({"12": 4}),
        call({"12": 0}),
    ]


async def test_native_kelvin_without_switch_tracks_availability(device):
    config = TuyaEntityConfig(
        None,
        {
            "entity": "light",
            "dps": [
                {
                    "id": 4,
                    "name": "color_temp",
                    "type": "integer",
                    "range": {"min": 3000, "max": 5000},
                }
            ],
        },
    )
    light = TuyaLocalLight(device, config)
    assert not light.is_on
    device.anticipate_property_value("4", 3500)
    assert light.is_on and light.color_temp_kelvin == 3500
    assert (light.min_color_temp_kelvin, light.max_color_temp_kelvin) == (3000, 5000)
    with pytest.raises(NotImplementedError):
        await light.async_turn_off()
    device.async_set_properties.assert_not_called()
