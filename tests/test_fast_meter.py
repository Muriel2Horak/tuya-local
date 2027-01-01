"""Contract tests for the optional fast sampling path."""

import asyncio
import json
import socket
from contextlib import aclosing
from time import time
from types import SimpleNamespace

import pytest

from custom_components.tuya_local import fast_meter as fm
from custom_components.tuya_local.const import DOMAIN
from custom_components.tuya_local.device import setup_device

POWER = "sensor.test_power"
PARAMS = {"sensor": POWER, "device": "reg-1", "until": 0, "generation": 1, "slot": 0}
DPS = {"1": True, "18": 123, "19": 321, "20": 2345}


class Link:
    connection_timeout = 5
    retry = True

    def set_socketTimeout(self, value):
        self.connection_timeout = value

    def set_retry(self, value):
        self.retry = value

    def __init__(self):
        self.socket = object()
        self.log = []
        self.data = dict(DPS)
        self.reply = None

    def updatedps(self, indexes):
        self.log.append(("refresh", indexes))
        return self.reply

    def status(self):
        self.log.append("status")
        return {"dps": self.data.copy()}

    def receive(self):
        self.log.append("receive")
        return {"dps": {"1": True}}


async def runner(fn, *args):
    return fn(*args)


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "meters.json"
    cfg.write_text(json.dumps([PARAMS]))
    monkeypatch.setattr(
        fm,
        "time",
        SimpleNamespace(monotonic=lambda: 10.0, time=time, sleep=lambda _: None),
    )
    entry = SimpleNamespace(device_id="reg-1")
    child = SimpleNamespace(
        entity_id=POWER, registry_entry=entry, _sensor_dps=SimpleNamespace(id="19")
    )
    m = fm.Meter(cfg, "smartplugv2_energyv2")
    link = Link()
    return cfg, child, m, link


@pytest.mark.parametrize(
    "change",
    [
        {"until": 1},
        {"slot": 8},
        {"generation": False},
        {"sensor": "switch.test"},
        {"device": "other"},
        {"sensor": "sensor.other"},
        {"until": -1},
    ],
)
def test_gates(env, change):
    path, child, _, _ = env
    path.write_text(json.dumps([{**PARAMS, **change}]))
    assert fm.selection(path, {POWER: child.registry_entry.device_id}) is None


def test_missing_bad_duplicate(env):
    path, _, _, _ = env
    for v in ("[]", "{", "[{}]", "[3]", '{"foo":1}', json.dumps([PARAMS, PARAMS])):
        path.write_text(v)
        assert fm.selection(path, {POWER: "reg-1"}) is None
    path.unlink()
    assert fm.selection(path, {}) is None


def test_sample(env, monkeypatch):
    link = env[-1]
    result = fm.sample(link, True)
    assert result == {"dps": DPS}
    assert link.log == [("refresh", [18, 19, 20]), "status"]
    link.reply = {"dps": {"8": 0}}
    link.data = {k: v for k, v in DPS.items() if k != "1"}
    assert fm.sample(link, False)["dps"]["8"] == 0
    assert link.log[-1] == "status"
    assert "1" not in fm.sample(link, True)["dps"]
    assert link.connection_timeout == 5 and link.retry is True
    monkeypatch.setattr(fm, "readable", lambda *args: True)
    link.data = {"1": False, "18": 2}
    link.receive = lambda: {"dps": {"19": 3, "20": 2400}}
    with pytest.raises(fm.FrameError) as fault:
        fm.sample(link, True)
    assert fault.value.other["1"] is False
    link.receive = lambda: {"dps": DPS}
    assert fm.sample(link, True)["dps"]["1"] is True


@pytest.mark.parametrize(
    "reply", [{"Err": "905"}, {"Error": "network"}, False, {"dps": 3}]
)
def test_reject(env, reply):
    link = env[-1]
    link.reply = reply
    with pytest.raises(ValueError):
        fm.sample(link, True)
    assert len(link.log) == 1


@pytest.mark.parametrize("v", [{"19": None}, {"20": 0}, {"18": False}, {"19": -1}])
def test_partial(env, v, monkeypatch):
    monkeypatch.setattr(fm, "readable", lambda *args: False)
    link = env[-1]
    link.data.update(v)
    with pytest.raises(ValueError):
        fm.sample(link, True)


@pytest.mark.asyncio
async def test_cycle_and_revert(env, monkeypatch):
    path, child, m, link = env
    lock = asyncio.Lock()

    async def once():
        return await m.step(runner, link, lock, [child], True)

    monkeypatch.setattr(fm, "readable", lambda _: False)
    assert await once() is None
    m.due = 0
    assert await once() == {"dps": DPS}
    assert m.due > fm.time.monotonic()
    assert len(link.log) == 2
    assert await once() is None
    assert link.log == [("refresh", [18, 19, 20]), "status"]
    monkeypatch.setattr(fm, "readable", lambda _: True)
    assert await once() == {"dps": {"1": True}}
    assert link.log[-1] == "receive"
    path.unlink()
    m.reload_at = 0
    assert await once() is fm.STOCK


@pytest.mark.asyncio
async def test_fault_disables(env, monkeypatch):
    _, child, m, link = env
    lock = asyncio.Lock()

    async def once():
        return await m.step(runner, link, lock, [child], True)

    monkeypatch.setattr(fm, "readable", lambda _: False)
    await once()
    m.due = 0
    link.reply = {"Err": "905"}
    assert await once() is fm.STOCK
    m.reload_at = m.due = 0
    assert await once() is fm.STOCK
    assert len(link.log) == 1


def test_readable():
    a, b = socket.socketpair()
    with a, b:
        assert not fm.readable(a)
        b.send(b"x")
        assert fm.readable(a)


@pytest.mark.asyncio
async def test_busy_pause_and_slow(env, monkeypatch):
    _, child, m, link = env
    lock = asyncio.Lock()

    async def once():
        return await m.step(runner, link, lock, [child], True)

    assert await m.step(runner, link, lock, [child], False) is fm.STOCK
    async with lock:
        assert await once() is None
    assert link.log == []
    m.due = 0
    ticks = iter([10, 10, 10.5, 10.5, 13, 13])
    monkeypatch.setattr(
        fm, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None)
    )
    assert await once() == {"dps": {"1": True}}
    assert m.failed


@pytest.fixture
def meter_device(env, mocker):
    """Use the integration's device and its real lock with simulated Tuya I/O."""
    path, _, _, link = env
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda _: str(path)),
        async_add_executor_job=runner,
        is_stopping=False,
        data={},
    )
    config = {
        "name": "Meter",
        "device_id": "test-meter",
        "host": "meter.invalid",
        "local_key": "",
        "protocol_version": 3.4,
        "poll_only": False,
        "type": "smartplugv2_energyv2",
    }
    api = mocker.patch("tinytuya.Device")
    api.return_value.parent = None
    api.return_value.id = config["device_id"]
    api.return_value.status.side_effect = link.status
    api.return_value.updatedps.side_effect = link.updatedps
    api.return_value.receive.side_effect = link.receive
    return hass, config, api


@pytest.mark.parametrize(
    "change",
    [
        {"type": "lamp"},
        {"poll_only": True},
        {"protocol_version": "auto"},
        {"protocol_version": 3.3},
        {"device_cid": "test-child"},
    ],
)
def test_ineligible_device_keeps_normal_monitor(meter_device, change):
    hass, config, _ = meter_device
    assert setup_device(hass, config | change)._meter is None


@pytest.mark.asyncio
async def test_receive_loop(env, meter_device, monkeypatch):
    """Use the existing connection and give a due full poll priority over sampling."""
    _, child, _, link = env
    hass, config, api = meter_device
    device = setup_device(hass, config)
    identity = device.device_info
    entry = hass.data[DOMAIN][config["device_id"]]
    device._children.append(child)
    device._running = device._api_protocol_working = True
    device._cached_state["updated_at"] = device._last_full_poll = time()
    monkeypatch.setattr(fm.time, "monotonic", lambda: 12.0)
    async with aclosing(device.async_receive()) as messages, asyncio.timeout(2):
        assert await anext(messages) == dict(DPS, full_poll=False)
        assert link.log == [("refresh", [18, 19, 20]), "status"]
        device._last_full_poll = device._meter.due = 0
        assert await anext(messages) == dict(DPS, full_poll=True)
    assert link.log == [("refresh", [18, 19, 20]), "status", "status"]
    api.assert_called_once()
    api.return_value.set_multiple_values.assert_not_called()
    assert device._api is entry["tuyadevice"] is api.return_value
    assert device._api_lock is entry["tuyadevicelock"]
    assert device.device_info == identity
    assert device.unique_id == config["device_id"]


@pytest.mark.asyncio
async def test_cancel_drains_job():
    gate = asyncio.Event()
    work = asyncio.create_task(fm.finish(gate.wait()))
    await asyncio.sleep(0)
    work.cancel()
    await asyncio.sleep(0)
    assert not work.done()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await work


@pytest.mark.asyncio
async def test_preserve_other_updates(env, monkeypatch):
    _, child, m, link = env
    lock = asyncio.Lock()

    async def once():
        return await m.step(runner, link, lock, [child], True)

    monkeypatch.setattr(fm, "readable", lambda *args: True)
    link.receive = lambda: {"Err": "904"}
    assert await once() is None
    m.due = 0
    link.data = {"1": False}
    link.receive = lambda: None
    assert await once() == {"dps": {"1": False}}
    assert m.failed
    assert link.connection_timeout == 5 and link.retry is True


@pytest.mark.asyncio
async def test_other_sensor(env):
    _, child, m, link = env
    child._sensor_dps.id = 52
    assert await m.step(runner, link, asyncio.Lock(), [child], True) is fm.STOCK
    assert not link.log


@pytest.mark.asyncio
async def test_global_stall_is_not_device_timeout(env, monkeypatch):
    _, child, m, link = env
    m.reload_at = 100
    m.choice = (POWER, 1, 0, 0)
    ticks = iter([10, 10, 10.5, 10.6, 10.6, 21])
    monkeypatch.setattr(
        fm, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None)
    )
    assert await m.step(runner, link, asyncio.Lock(), [child], True) == {"dps": DPS}
    assert m.due == 24 and not m.failed


@pytest.mark.asyncio
async def test_transient_cooldown_and_strike_limit(env):
    _, child, m, link = env
    m.reload_at = fm.time.monotonic() + 30
    m.choice = (POWER, 1, 0, 0)

    async def poll():
        m.due = 0
        return await m.step(runner, link, asyncio.Lock(), [child], True)

    m.suspend()
    assert await poll() is fm.STOCK
    m.resume_at = 0
    assert await poll() == {"dps": DPS}
    m.suspend()
    m.suspend()
    m.resume_at = 0
    assert await poll() is fm.STOCK


@pytest.mark.asyncio
async def test_no_retry_for_failed_trial(env):
    _, child, m, link = env
    m.reload_at = fm.time.monotonic() + 10
    m.choice = (POWER, 1, 0, 2**40)
    m.suspend()
    m.resume_at = 0
    assert await m.step(runner, link, asyncio.Lock(), [child], True) is fm.STOCK
    assert link.log == []
