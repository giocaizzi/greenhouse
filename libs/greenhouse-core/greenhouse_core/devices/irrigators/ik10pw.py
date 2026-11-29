"""Rainpoint IK10PW adapter.

The IK10PW exposes a hidden Duration DP (102) over the local protocol v3.5
which the Cloud API refuses to write (error 2008). The cycle recipe is:

1. set DP 102 via local v3.5,
2. flip the cloud ``switch`` on,
3. the device runs its own countdown and auto-stops.

Both pieces are needed — cloud-only cannot bound the cycle, local-only
struggles to keep a Zigbee-gateway device awake. When the local Duration write
fails (IP changed, network blip) a bounded start is refused before any ON is
sent: an unbounded run that only a 20 s keep-alive loop could stop is not
something the server (scheduler / threadpool workers) can run safely.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from greenhouse_core.devices.health import DeviceHealthState, HealthAlarm
from greenhouse_core.devices.irrigators.tuya_generic import TuyaIrrigatorAdapter
from greenhouse_core.devices.profile import IrrigatorProfile, load_profile_json

if TYPE_CHECKING:
    from greenhouse_core.devices.gateway import DeviceGateway
    from greenhouse_core.models import Irrigator

logger = logging.getLogger(__name__)


def alarm_indicates_no_water(value: object, bitmask: int = 0x01) -> bool:
    """True when a DP 105 reading indicates the reservoir is empty / dry pump.

    Accepts the multiple shapes a Tuya fault DP can take: an int bitmap (we
    AND against ``bitmask`` — bit 0 on IK10PW), a bool (truthy means fault),
    a string (decoded as an int when it looks numeric — Tuya local protocol
    sometimes returns DP values as strings). Returns False for None, empty
    strings, and any unrecognised type, so callers never treat "unknown" as
    "dry".

    DP 105 on the IK10PW is detected motor-current-based: when the pump
    runs dry, current drops below threshold and the bit is raised. The same
    low-current condition can be triggered by a clogged or missing filter
    on the water intake, so false positives are possible. False positives
    are safe (we stop early); the pump-protection concern is false
    negatives, which appear to be rare in practice but argue for adding a
    hardware float switch as a belt-and-suspenders independent safeguard.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value & bitmask)
    if isinstance(value, str):
        return _numeric_text_alarm(value, bitmask)
    return False  # None and unrecognised types: "unknown" is never "dry"


def _numeric_text_alarm(value: str, bitmask: int) -> bool:
    """A DP value sent as text: decoded as an int bitmap; blank or non-numeric text is no fault."""
    text = value.strip()
    if not text:
        return False
    try:
        return bool(int(text) & bitmask)
    except ValueError:
        return False


def _load_profile() -> IrrigatorProfile:
    raw = load_profile_json("ik10pw.json")
    return IrrigatorProfile(
        model_key=raw["model_key"],
        vendor=raw["vendor"],
        transport=raw["transport"],
        protocol_version=raw.get("protocol_version"),
        dp_map=dict(raw.get("dp_map", {})),
        capabilities=frozenset(raw.get("capabilities", [])),
        duration_unit=raw.get("duration_unit"),
        alarm_bitmask=raw.get("alarm_bitmask"),
    )


IK10PW_PROFILE = _load_profile()
# The dry-run / water-shortage alarm DP (105): the pump watcher polls it and records it on a trip.
IK10PW_ALARM_DP = IK10PW_PROFILE.dp("alarm")


class IK10PWAdapter(TuyaIrrigatorAdapter):
    """Rainpoint IK10PW driver.

    Overrides :meth:`start` for the local-Duration-DP + cloud-switch recipe
    and :meth:`read_health` for the DP 105 bitmask. Status reads inherit
    the base implementation; the profile's DP map drives the field shape.
    """

    health_capabilities = frozenset({HealthAlarm.NO_WATER, HealthAlarm.DEVICE_OFFLINE})

    def __init__(self, gateway: DeviceGateway, profile: IrrigatorProfile | None = None) -> None:
        """Bind to ``gateway``, with the bundled IK10PW profile unless one is given."""
        super().__init__(profile or IK10PW_PROFILE, gateway)

    # ── Cycle start ───────────────────────────────────────────────────────

    def _set_duration_local(self, irrigator: Irrigator, seconds: int) -> tuple[bool, str]:
        """Write DP 102 (Duration) over local v3.5.

        The Cloud API returns error 2008 for this custom DP, so the local
        path is the only way to control the on-device countdown. The write goes
        through ``DeviceGateway.run_local``, so a stale stored ``local_key``
        (error 914) is refreshed and the write retried once — the write is
        idempotent, and the Cloud ON in :meth:`start` still follows only a
        successful write.
        """
        duration_dp = self.profile.dp("duration")
        try:
            result = self._gateway.run_local(
                irrigator, self.profile.protocol_version, lambda device: device.set_value(duration_dp, seconds)
            )
            refused = bool(result and result.get("Error"))
        except Exception as e:  # noqa: BLE001 — any local failure becomes the (False, reason) device result
            return False, f"Local connection failed: {e}"
        if refused:
            return False, f"Local API error: {result}"
        return True, f"Duration set to {seconds}s"

    def start(self, irrigator: Irrigator, minutes: int | None = None) -> tuple[bool, str]:
        """Start irrigation with optional duration.

        Strategy:

        1. Set Duration DP (102) via local protocol to requested minutes.
        2. Send switch ON via Cloud API.
        3. Device handles its own timer — no sleep/polling needed.
        4. Device auto-stops after Duration seconds.

        If the local Duration write fails (e.g. device IP changed), the start
        is refused with ``(False, …)`` before any ON is sent: without the
        on-device countdown only a keep-alive loop could bound the run, and
        that is not supported in the server. Callers record the refusal
        (pipeline: ``attempted``; manual start: 502).
        """
        if minutes is None:
            return self.on(irrigator)

        duration_seconds = int(minutes * 60)

        # Step 1: local Duration DP
        dur_ok, dur_msg = self._set_duration_local(irrigator, duration_seconds)
        if not dur_ok:
            logger.warning("Local Duration set failed (%s); refusing the bounded start", dur_msg)
            return False, (
                f"Local Duration DP unavailable ({dur_msg}); keep-alive is not supported in the server — "
                "irrigation not started"
            )

        # Step 2: cloud switch — device auto-stops after Duration seconds
        success, msg = self.on(irrigator)
        if not success:
            return False, f"Failed to start irrigation: {msg}"
        return (
            True,
            f"Irrigation started for {minutes} min (Duration DP set to {duration_seconds}s, device auto-stops)",
        )

    # ── Health read ───────────────────────────────────────────────────────

    def read_health(self, irrigator: Irrigator) -> DeviceHealthState:
        """Read the dry-run / water-shortage alarm state.

        Reads DP 105 over local protocol v3.5. On the Rainpoint IK10PW this
        flag is the only signal the firmware exposes for "the pump is
        running but no water is moving", which is the condition that
        damages the pump.

        Local-only by design — the Cloud API does not expose DP 105, and
        the cloud round-trip latency (>1 s) would defeat the purpose for a
        pump-safety check. On a failed read returns ``offline=True`` with
        an empty alarm set so callers distinguish "no fault" from "no
        signal" — the monitor maps ``offline`` to
        :attr:`HealthAlarm.DEVICE_OFFLINE`. A stale stored ``local_key``
        (error 914) is refreshed and the read retried once by the gateway.
        """
        now = int(time.time())
        try:
            status = self._gateway.run_local(irrigator, self.profile.protocol_version, lambda device: device.status())
        except Exception as exc:  # noqa: BLE001 — any local failure reads as offline, never raises to the monitor
            return _offline(now, exc)
        if isinstance(status, dict) and status.get("Error"):  # tinytuya returns 901/902/905/914, never raises
            return _offline(now, status["Error"])

        dps = (status or {}).get("dps") or {}
        alarm_raw = dps.get(str(self.profile.dp("alarm")))
        bitmask = self.profile.alarm_bitmask or 0x01
        alarms: set[HealthAlarm] = set()
        if alarm_indicates_no_water(alarm_raw, bitmask):
            alarms.add(HealthAlarm.NO_WATER)
        return DeviceHealthState(
            observed_at=now,
            offline=False,
            alarms=frozenset(alarms),
            raw={
                "alarm_raw": alarm_raw,
                "running": dps.get(str(self.profile.dp("switch"))),
                "left_time": dps.get(str(self.profile.dp("left_time"))),
                "work_status": dps.get(str(self.profile.dp("work_status"))),
                "source": "local",
            },
        )


def _offline(now: int, error: object) -> DeviceHealthState:
    """The health state of a failed local read: offline, no alarms, the error kept for the watcher."""
    return DeviceHealthState(
        observed_at=now, offline=True, alarms=frozenset(), raw={"error": f"local read failed: {error}"}
    )


__all__ = ["IK10PW_ALARM_DP", "IK10PW_PROFILE", "IK10PWAdapter", "alarm_indicates_no_water"]

