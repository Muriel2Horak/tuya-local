"""A metered plug and a robot can reuse DP numbers without sharing state or writes."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.components.vacuum import VacuumActivity, VacuumEntityFeature

from custom_components.tuya_local import fast_meter
from custom_components.tuya_local.device import setup_device
from custom_components.tuya_local.helpers.device_config import (
    TuyaDeviceConfig,
    TuyaEntityConfig,
)
from custom_components.tuya_local.sensor import TuyaLocalSensor
from custom_components.tuya_local.switch import TuyaLocalSwitch
from custom_components.tuya_local.vacuum import TuyaLocalVacuum


@pytest.fixture
def pair(hass, mocker):
    """Use the installed profiles and device caches with independent fake transports."""

    def device(profile):
        link = Mock(id=profile, parent=None)
        mocker.patch("tinytuya.Device", return_value=link)
        owner = setup_device(
            hass,
            {
                "device_id": profile,
                "type": profile,
                "name": profile,
                "host": "example.invalid",
                "local_key": "",
                "protocol_version": 3.4,
                "poll_only": False,
            },
        )
        mocker.patch.object(owner, "async_set_properties")
        configs = {
            e.config_id: e for e in TuyaDeviceConfig(f"{profile}.yaml").all_entities()
        }
        return owner, configs

    plug, p = device("smartplugv2_energyv2")
    robot, r = device("lefant_m213_vacuum")
    return (
        plug,
        TuyaLocalSensor(plug, p["sensor_power"]),
        TuyaLocalSwitch(plug, p["switch_outlet"]),
        robot,
        TuyaLocalVacuum(robot, r["vacuum"]),
    )


def report(device, values):
    """Apply a simulated status reply through the regular cache update."""
    device._api.status.return_value = {"dps": values}
    device._refresh_cached_state()


def test_meter_reports_are_local(pair, monkeypatch):
    """DP 18 means current on the plug but a fault bitfield on the robot."""
    plug, power, relay, robot, vacuum = pair
    assert plug._meter is not None and robot._meter is None
    assert not vacuum.available and not relay.available and not power.available
    report(plug, {"1": True, "19": 0})
    assert relay.available and relay.is_on and power.native_value == 0
    assert not vacuum.available
    report(robot, {"1": True, "2": True, "5": "1", "18": 0, "19": "map", "101": "nar"})
    assert vacuum.available and vacuum.activity == VacuumActivity.CLEANING
    assert vacuum.fan_speed == "Medium"
    assert vacuum.fan_speed_list == ["Low", "Medium", "High"]
    assert relay.device_class == SwitchDeviceClass.OUTLET
    monkeypatch.setattr(
        fast_meter, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None)
    )
    link = plug._api
    link.updatedps.return_value = {"dps": {"1": False}}
    link.status.return_value = {"dps": {"18": 850, "19": 1975, "20": 2320}}
    frame = fast_meter.sample(link, True)
    link.updatedps.assert_called_once_with([18, 19, 20])
    report(plug, frame["dps"])
    assert relay.is_on is False and power.native_value == 197.5
    assert vacuum.activity == VacuumActivity.CLEANING
    assert vacuum.extra_state_attributes["map_parameter"] == "map"
    robot._api.updatedps.assert_not_called()
    plug.async_set_properties.assert_not_awaited()
    robot.async_set_properties.assert_not_awaited()


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"5": "0"}, VacuumActivity.PAUSED),
        ({"5": "4"}, VacuumActivity.RETURNING),
        ({"5": "5"}, VacuumActivity.DOCKED),
        ({"5": "7"}, VacuumActivity.IDLE),
        ({"1": False}, VacuumActivity.IDLE),
        ({"2": False}, VacuumActivity.PAUSED),
        ({"5": "5", "18": 1}, VacuumActivity.ERROR),
    ],
)
def test_robot_reports_do_not_toggle_plug(pair, changes, expected):
    """Robot power, status and errors cannot affect another device's outlet."""
    plug, power, relay, robot, vacuum = pair
    report(plug, {"1": True, "19": 125})
    report(robot, {"1": True, "2": True, "5": "1", "18": 0, **changes})
    assert vacuum.activity == expected
    assert relay.is_on is True and power.native_value == 12.5
    plug.async_set_properties.assert_not_awaited()


@pytest.mark.parametrize(
    ("action", "args", "payload"),
    [
        ("turn_on", (), {"1": True}),
        ("turn_off", (), {"1": False}),
        ("toggle", (), {"1": False}),
        ("start", (), {"2": True}),
        ("pause", (), {"2": False}),
        ("return_to_base", (), {"3": "chargego"}),
        ("clean_spot", (), {"3": "spiral"}),
        ("stop", (), {"3": "standby"}),
        ("locate", (), {"13": True}),
        ("send_command", ("stop",), {"4": "stop"}),
        ("send_command", ("left",), {"4": "turn_left"}),
        ("send_command", ("wall_follow",), {"3": "wall_follow"}),
        ("set_fan_speed", ("Medium",), {"101": "nar"}),
    ],
)
async def test_vacuum_command_isolation(pair, action, args, payload):
    """Only the robot receives a write, including the two different stop commands."""
    plug, _, _, robot, vacuum = pair
    report(
        robot,
        {"1": True, "2": True, "5": "1", "13": False, "4": "forward", "101": "low"},
    )
    await getattr(vacuum, f"async_{action}")(*args)
    robot.async_set_properties.assert_awaited_once_with(payload)
    plug.async_set_properties.assert_not_awaited()


async def test_switch_commands_and_unsupported_vacuum_command(pair):
    """Power readings confer no new controls and unknown robot commands are inert."""
    plug, _, relay, robot, vacuum = pair
    report(robot, {"5": "7", "101": "low"})
    features = vacuum.supported_features
    for name in (
        "START",
        "PAUSE",
        "RETURN_HOME",
        "FAN_SPEED",
        "LOCATE",
        "CLEAN_SPOT",
        "STOP",
    ):
        assert features & getattr(VacuumEntityFeature, name)
    await vacuum.async_send_command("unsupported")
    plug.async_set_properties.assert_not_awaited()
    await relay.async_turn_on()
    plug.async_set_properties.assert_awaited_once_with({"1": True})
    plug.async_set_properties.reset_mock()
    await relay.async_turn_off()
    plug.async_set_properties.assert_awaited_once_with({"1": False})
    robot.async_set_properties.assert_not_awaited()


async def test_status_only_robot_does_not_borrow_plug_controls(pair):
    """A robot without power or activation DPs must use its own status commands."""
    plug, _, _, robot, _ = pair
    report(plug, {"1": True, "18": 200, "19": 450, "20": 2300})
    status = {
        "id": 5,
        "type": "string",
        "name": "status",
        "mapping": [
            {"dps_val": "run", "value": "start"},
            {"dps_val": "wait", "value": "pause"},
        ],
    }
    config = TuyaEntityConfig(robot, {"entity": "vacuum", "dps": [status]})
    vacuum = TuyaLocalVacuum(robot, config)
    assert not vacuum.available
    report(robot, {"5": "wait"})
    assert vacuum.supported_features & VacuumEntityFeature.START
    assert vacuum.supported_features & VacuumEntityFeature.PAUSE
    assert not vacuum.supported_features & VacuumEntityFeature.TURN_ON
    await vacuum.async_turn_on()
    robot.async_set_properties.assert_not_awaited()
    await vacuum.async_start()
    robot.async_set_properties.assert_awaited_once_with({"5": "run"})
    robot.async_set_properties.reset_mock()
    await vacuum.async_pause()
    robot.async_set_properties.assert_awaited_once_with({"5": "wait"})
    plug.async_set_properties.assert_not_awaited()


def test_power_data_is_not_a_vacuum_status(pair):
    """Reject incomplete vacuum definitions even if a separate power sensor is available."""
    plug, power, _, robot, _ = pair
    report(plug, {"19": 620})
    config = TuyaEntityConfig(
        robot,
        {"entity": "vacuum", "dps": [{"id": 1, "type": "boolean", "name": "power"}]},
    )
    with pytest.raises(AttributeError, match="missing a status dps"):
        TuyaLocalVacuum(robot, config)
    assert power.available and power.native_value == 62
