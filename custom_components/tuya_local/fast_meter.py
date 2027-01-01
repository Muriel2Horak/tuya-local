"""Opt-in electrical readings inside the Tuya Local owner's receive loop."""

from __future__ import annotations

import asyncio
import json
import logging
import select
import time
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any, TypeGuard

STOCK = object()
PROFILES = {
    "smartplugv2_energyv2": "3.4",
    "quad_powerstrip_usb": "3.4",
    "pj1103_clamp_meter": "3.5",
    "gosund_sp211_dualsmartplug": "3.3",
}
_LOGGER = logging.getLogger(__name__)
INTERVAL = 3.0
Runner = Callable[..., Awaitable[Any]]


def integer(value: object) -> TypeGuard[int]:
    """Accept true integer measurements, excluding boolean switch states."""
    return isinstance(value, int) and not isinstance(value, bool)


def selection(path: Path, devices: dict[str, str]) -> tuple[str, int, int, int] | None:
    """Fail closed on absent, malformed, duplicate or expired selections."""
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(records, list) or len(records) > 8:
        return None
    hits = []
    for row in records:
        if not isinstance(row, dict):
            return None
        name, dev = row.get("sensor"), row.get("device")
        slot, until, gen = (row.get(k) for k in ("slot", "until", "generation"))
        if (
            not isinstance(name, str)
            or not name.startswith("sensor.")
            or not isinstance(dev, str)
            or not dev
        ):
            return None
        if not (
            integer(slot)
            and integer(until)
            and integer(gen)
            and 0 <= slot < 8
            and gen > 0
        ):
            return None
        if devices.get(name) == dev and (until == 0 or until > time.time()):
            hits.append((name, gen, slot, until))
    return hits[0] if len(hits) == 1 else None


def readable(sock: Any, timeout: float = 0.0) -> bool:
    """Check readiness without occupying an executor thread waiting for push."""
    return bool(select.select([sock], [], [], timeout)[0])


def _dps(packet: Any) -> dict[str, Any]:
    if packet is None:
        return {}
    if not isinstance(packet, dict) or "Err" in packet or "Error" in packet:
        raise ValueError("unusable packet")
    data = packet.get("dps", {})
    if not isinstance(data, dict):
        raise ValueError("malformed dps")
    return data


class FrameError(ValueError):
    """Preserve unrelated reports if a sample was not usable."""

    def __init__(self, data: dict[str, Any]):
        self.other = {k: v for k, v in data.items() if k not in ("18", "19", "20")}
        super().__init__("Incomplete measurement")


def complete(data: dict[str, Any]) -> bool:
    """Never combine different frames to make a measurement."""
    return (
        all(integer(data.get(k)) and data[k] >= 0 for k in ("18", "19", "20"))
        and 0 < data["20"] <= 3000
    )


def sample(link: Any, plug: bool) -> dict[str, Any]:
    """Request only metering fields, keeping the owner's normal socket options."""
    started = time.monotonic()
    old_timeout, old_retry = link.connection_timeout, link.retry
    pushed: dict[str, Any] = {}
    try:
        link.set_socketTimeout(1.6)
        link.set_retry(False)
        pushed.update(_dps(link.updatedps([18, 19, 20])))
        time.sleep(0.45)
        link.set_socketTimeout(min(1.6, max(0.2, 2.45 - (time.monotonic() - started))))
        frame = _dps(link.status())
        pushed.update(frame)
        for _ in range(2):
            remaining = 2.65 - (time.monotonic() - started)
            if complete(frame) or remaining < 0.1 or not link.socket:
                break
            if not readable(link.socket, min(0.6, remaining)):
                break
            link.set_socketTimeout(min(0.4, remaining))
            frame = _dps(link.receive())
            pushed.update(frame)
        if not complete(frame) or (
            plug and "1" in pushed and not isinstance(pushed["1"], bool)
        ):
            raise ValueError("no coherent sample")
        if time.monotonic() - started >= 2.7:
            raise TimeoutError("slow meter exchange")
        return {"dps": pushed}
    except Exception as exc:
        raise FrameError(pushed) from exc
    finally:
        link.set_retry(old_retry)
        link.set_socketTimeout(old_timeout)


async def finish(job: Awaitable[Any]) -> Any:
    """Keep the per-device lock until the worker has stopped touching its socket."""
    task = asyncio.ensure_future(job)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class Meter:  # pylint: disable=too-many-instance-attributes
    """Never start another worker or connection. Disable on first sampling error."""

    def __init__(self, path: Path, profile: str):
        self.path = path
        self.plug = profile != "pj1103_clamp_meter"
        self.reload_at = self.due = 0.0
        self.choice: tuple[str, int, int, int] | None = None
        self.failed: tuple[str, int] | None = None
        self.sampled = False
        self.failures: list[float] = []
        self.resume_at = 0.0

    def suspend(self) -> None:
        """Stop trials. For deployed meters only, allow two retries per hour after cooldown."""
        if self.choice:
            self.failed = self.choice[:2]
            now = time.monotonic()
            self.failures = [x for x in self.failures if x > now - 3600] + [now]
            self.resume_at = now + 120 * len(self.failures)

    async def step(
        self,
        run: Runner,
        link: Any,
        lock: asyncio.Lock,
        entities: Iterable[Any],
        ready: bool,
    ) -> Any:
        """Return STOCK to use the normal path, None for idle or a real packet."""
        self.sampled = False
        if not ready:
            return STOCK
        try:
            return await self._poll(run, link, lock, entities)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.suspend()
            _LOGGER.warning(
                "Meter sampling paused (%s): %s",
                self.choice[0] if self.choice else "setup",
                type(exc).__name__ + "/" + type(exc.__cause__).__name__,
            )
            other = getattr(exc, "other", None) if isinstance(exc, FrameError) else None
            if other:
                return {"dps": other}
            return STOCK

    async def _poll(
        self, run: Runner, link: Any, lock: asyncio.Lock, entities: Iterable[Any]
    ) -> Any:
        now = time.monotonic()
        if now >= self.reload_at:
            self.reload_at = now + 8
            devices = {
                e.entity_id: getattr(
                    getattr(e, "registry_entry", None), "device_id", None
                )
                for e in entities
                if str(getattr(getattr(e, "_sensor_dps", None), "id", "")) == "19"
            }
            selected = await run(selection, self.path, devices)
            if selected and (not self.choice or selected[:2] != self.choice[:2]):
                self.failed = None
                self.failures.clear()
                self.due = now + (selected[2] * INTERVAL / 8 - now) % INTERVAL
            self.choice = selected
        if not self.choice or (self.choice[3] and self.choice[3] <= time.time()):
            return STOCK
        if self.failed == self.choice[:2]:
            if self.choice[3] or len(self.failures) >= 3 or now < self.resume_at:
                return STOCK
            self.failed = None
        if lock.locked() or link.socket is None:
            return None
        async with lock:
            if now < self.due:
                received = (
                    await finish(run(link.receive)) if readable(link.socket) else None
                )
                if isinstance(received, dict) and received.get("Err") == "904":
                    return None
                return received
            self.due = max(self.due + INTERVAL, now + INTERVAL - 0.12)
            result = await finish(run(sample, link, self.plug))
            # A stalled HA loop can resume long after the worker returned.
            # Skip all missed slots without penalising a timely device.
            completed = time.monotonic()
            if completed >= self.due:
                self.due = completed + INTERVAL
            self.sampled = True
            return result
