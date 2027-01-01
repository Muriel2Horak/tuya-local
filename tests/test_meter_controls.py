"""Offline checks for devices that report power alongside unrelated controls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.lock import LockEntityFeature
from homeassistant.components.media_player import MediaPlayerState

from custom_components.tuya_local.helpers.device_config import TuyaEntityConfig
from custom_components.tuya_local.lock import TuyaLocalLock
from custom_components.tuya_local.media_player import TuyaLocalMediaPlayer

from .helpers import mock_device


def _dp(number, name, kind="boolean", **options):
    return {"id": number, "name": name, "type": kind, **options}


def _config(entity, *points):
    return TuyaEntityConfig(
        SimpleNamespace(name="Metered device"), {"entity": entity, "dps": points}
    )


@pytest.fixture
def device(mocker):
    state = {"19": 75}
    device = mock_device(state, mocker)
    device._cached_state = state
    device.async_set_properties = AsyncMock()
    return device


def test_lock_feedback_independent_of_meter(device):
    config = _config(
        "lock",
        _dp(1, "lock"),
        _dp(2, "lock_state"),
        _dp(3, "open"),
        _dp(4, "jammed"),
        _dp(5, "available"),
    )
    lock = TuyaLocalLock(device, config)
    state = device._cached_state
    state.update({"1": False, "2": True, "3": False, "4": True, "5": False})
    assert not lock.available
    state["19"] = 0
    lock.on_receive({"19": 0}, False)
    assert not lock.available
    state["5"] = True
    assert lock.available
    assert lock.is_locked is True
    assert lock.is_open is False
    assert lock.is_jammed is True
    assert lock.supported_features & LockEntityFeature.OPEN
    del state["2"]
    assert lock.is_locked is False
    device.async_set_properties.assert_not_called()


def test_transient_lock_events_clear_only_the_reported_point(device):
    config = _config(
        "lock",
        _dp(1, "unlock_app", persist=False),
        _dp(2, "unlock_card", "integer", persist=False),
    )
    lock = TuyaLocalLock(device, config)
    device._cached_state.update({"1": True, "2": 7})
    assert lock.is_locked is False
    assert lock.changed_by == "App"
    assert lock.changed_by == "Card #7"
    assert lock.changed_by is None
    assert lock.is_locked is True
    assert device._cached_state == {"19": 75}
    device.async_set_properties.assert_not_called()


@pytest.mark.parametrize(
    "command, expected",
    [
        ("async_lock", {"1": True}),
        ("async_unlock", {"1": False}),
        ("async_open", {"2": True}),
    ],
)
async def test_lock_commands_are_isolated(device, command, expected):
    lock = TuyaLocalLock(device, _config("lock", _dp(1, "lock"), _dp(2, "open")))
    await getattr(lock, command)()
    device.async_set_properties.assert_awaited_once_with(expected)


@pytest.mark.parametrize("command", ["async_lock", "async_unlock"])
async def test_lock_rejects_missing_input_without_writing(device, command):
    sensor = TuyaLocalLock(device, _config("lock", _dp(1, "lock_state")))
    with pytest.raises(NotImplementedError):
        await getattr(sensor, command)()
    keypad = TuyaLocalLock(device, _config("lock", _dp(2, "code_unlock", "string")))
    assert keypad.code_format == r".{8}"
    with pytest.raises(ValueError, match="Code required"):
        await getattr(keypad, command)()
    device.async_set_properties.assert_not_called()


async def test_power_report_cannot_substitute_for_unlock_request(device):
    lock = TuyaLocalLock(
        device, _config("lock", _dp(1, "request_unlock"), _dp(2, "approve_unlock"))
    )
    device._cached_state["1"] = False
    lock.on_receive({"19": 75}, False)
    with pytest.raises(TimeoutError):
        await lock.async_unlock()
    device.async_set_properties.assert_not_called()
    device._cached_state["1"] = True
    await lock.async_unlock()
    device.async_set_properties.assert_awaited_once_with({"2": True})


PLAYER = _config(
    "media_player",
    _dp(1, "switch"),
    _dp(2, "play"),
    _dp(3, "pause"),
    _dp(4, "stop"),
    _dp(5, "prev"),
    _dp(6, "next"),
    _dp(7, "mute"),
    _dp(8, "volume", "integer", mapping=[{"scale": 100}]),
    _dp(9, "seek_position", "integer"),
    _dp(10, "clear_playlist"),
    _dp(11, "repeat", "string"),
    _dp(12, "shuffle"),
    _dp(13, "source", "string", mapping=[{"dps_val": "A", "value": "usb"}]),
    _dp(14, "sound_mode", "string", mapping=[{"dps_val": "B", "value": "movie"}]),
    _dp(15, "media_position", "integer"),
    _dp(16, "media_title", "string"),
)


def test_playback_metadata_survives_meter_update(device):
    player = TuyaLocalMediaPlayer(device, PLAYER)
    state = device._cached_state
    state.update(
        {
            "1": True,
            "11": "one",
            "12": False,
            "13": "A",
            "14": "B",
            "15": 10,
            "16": "Track",
        }
    )
    player.on_receive(state, True)
    timestamp = player.media_position_updated_at
    assert timestamp is not None
    state["19"] = 0
    player.on_receive({"19": 0}, False)
    assert player.media_position_updated_at == timestamp
    assert player.media_position == 10
    assert player.media_title == "Track"
    assert player.source == "usb"
    assert player.source_list == ["usb"]
    assert player.sound_mode == "movie"
    assert player.sound_mode_list == ["movie"]
    assert player.shuffle is False
    assert player.repeat == "one"
    assert player.volume_step == 0.01
    assert player.state == MediaPlayerState.ON
    state["2"] = True
    assert player.state == MediaPlayerState.PLAYING
    state.update({"2": False, "3": True})
    assert player.state == MediaPlayerState.PAUSED
    state.update({"1": False, "3": False})
    assert player.state == MediaPlayerState.OFF
    device.has_returned_state = False
    assert not player.available
    device.async_set_properties.assert_not_called()


def test_player_with_only_playback_feedback(device):
    player = TuyaLocalMediaPlayer(
        device, _config("media_player", _dp(1, "playback_state", "string"))
    )
    assert player.state is None
    device._cached_state["1"] = "idle"
    assert player.state == MediaPlayerState.IDLE
    assert player.source is player.source_list is None
    assert player.sound_mode is player.sound_mode_list is None
    assert player.shuffle is player.repeat is player.volume_step is None


@pytest.mark.parametrize(
    "command, args, expected",
    [
        ("turn_on", (), {"1": True}),
        ("turn_off", (), {"1": False}),
        ("media_play", (), {"2": True}),
        ("media_pause", (), {"3": True}),
        ("media_stop", (), {"4": True}),
        ("media_previous_track", (), {"5": True}),
        ("media_next_track", (), {"6": True}),
        ("mute_volume", (True,), {"7": True}),
        ("set_volume_level", (0.42,), {"8": 42}),
        ("media_seek", (17,), {"9": 17}),
        ("clear_playlist", (), {"10": True}),
        ("set_repeat", ("one",), {"11": "one"}),
        ("set_shuffle", (True,), {"12": True}),
        ("select_source", ("usb",), {"13": "A"}),
        ("select_sound_mode", ("movie",), {"14": "B"}),
    ],
)
async def test_media_commands_only_write_configured_point(
    device, command, args, expected
):
    method = f"async_{command}"
    unsupported = TuyaLocalMediaPlayer(device, _config("media_player"))
    assert unsupported.state is None
    with pytest.raises(NotImplementedError):
        await getattr(unsupported, method)(*args)
    device.async_set_properties.assert_not_called()
    player = TuyaLocalMediaPlayer(device, PLAYER)
    await getattr(player, method)(*args)
    device.async_set_properties.assert_awaited_once_with(expected)
