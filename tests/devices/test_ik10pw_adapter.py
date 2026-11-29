"""Tests for the IK10PW irrigator adapter and the TR-301Z sensor adapter.

These exercise the adapters directly against the one shared
:class:`DeviceGateway`. Tests patch ``greenhouse_core.devices.tinytuya.Cloud``
because that is how the gateway constructs its single cloud client.
"""

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from fake_data import FAKE_DEVICE_ID
from greenhouse_core.devices import (
    DeviceGateway,
    DeviceRegistry,
    HealthAlarm,
    IK10PWAdapter,
    TR301ZAdapter,
    alarm_indicates_no_water,
    build_default_registry,
)
from greenhouse_core.devices.health import DeviceHealthState
from greenhouse_core.models import Irrigator, Sensor

LOCAL_LEFT_TIME = 42  # DP 104 in the canned local status
LOCAL_WORK_STATUS = 2  # DP 106 in the canned local status


def _make_irrigator(device_type: str = "rainpoint.ik10pw") -> Irrigator:
    return Irrigator(
        id=1,
        cluster_id=1,
        tuya_device_id=FAKE_DEVICE_ID,
        name="Test Irrigator",
        type=device_type,
        config={},
    )


def _make_sensor() -> Sensor:
    return Sensor(
        id=1,
        cluster_id=1,
        tuya_device_id=FAKE_DEVICE_ID,
        name="Test Sensor",
        type="tuya.tr301z",
        plant_id=None,
        config={},
    )


@pytest.fixture
def fake_cloud(fake_tuya_env: None) -> Iterator[MagicMock]:
    """Patch ``tinytuya.Cloud`` so the gateway never hits a real network."""
    del fake_tuya_env  # side-effect fixture (fake Tuya credentials in the environment)
    with patch("greenhouse_core.devices.tinytuya.Cloud") as cloud_class:
        cloud = MagicMock()
        cloud_class.return_value = cloud
        yield cloud


@pytest.fixture
def gateway(fake_cloud: MagicMock) -> DeviceGateway:
    """Provide a gateway built from the fake Tuya environment and the patched Cloud."""
    del fake_cloud  # side-effect fixture (tinytuya.Cloud is patched)
    return DeviceGateway()


@pytest.fixture
def adapter(gateway: DeviceGateway) -> IK10PWAdapter:
    """Provide an IK10PW adapter on the test gateway."""
    return IK10PWAdapter(gateway)


@pytest.fixture
def registry(gateway: DeviceGateway) -> DeviceRegistry:
    """Provide the default registry on the test gateway."""
    return build_default_registry(gateway)


class TestIK10PWAdapterActuation:
    """The adapter's cloud actuation path delegates to ``transport.send_command``."""

    def test_on_sends_switch_true(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """``on`` sends the switch-true Cloud command and reports success."""
        fake_cloud.sendcommand.return_value = {"success": True}
        success, msg = adapter.on(_make_irrigator())

        assert success
        assert "ON" in msg
        commands = fake_cloud.sendcommand.call_args[0][1]["commands"]
        assert commands[0]["code"] == "switch"
        assert commands[0]["value"] is True

    def test_off_sends_switch_false(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """``off`` sends the switch-false Cloud command and reports success."""
        fake_cloud.sendcommand.return_value = {"success": True}
        success, msg = adapter.off(_make_irrigator())

        assert success
        assert "OFF" in msg
        commands = fake_cloud.sendcommand.call_args[0][1]["commands"]
        assert commands[0]["code"] == "switch"
        assert commands[0]["value"] is False

    def test_start_without_duration_just_turns_on(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """An unbounded start is just a switch-on."""
        fake_cloud.sendcommand.return_value = {"success": True}
        success, msg = adapter.start(_make_irrigator(), minutes=None)
        assert success
        assert "ON" in msg

    def test_start_with_duration_sets_dp_then_switches_on(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """Successful local Duration write → cloud switch ON."""
        fake_cloud.sendcommand.return_value = {"success": True}
        with patch.object(adapter, "_set_duration_local", return_value=(True, "Duration set to 300s")):
            success, msg = adapter.start(_make_irrigator(), minutes=5)

        assert success
        assert "5 min" in msg
        fake_cloud.sendcommand.assert_called_once()

    def test_start_refuses_when_local_duration_fails(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """Local DP write fails → the bounded start is refused before any Cloud ON."""
        fake_cloud.sendcommand.return_value = {"success": True}
        with patch.object(adapter, "_set_duration_local", return_value=(False, "Connection refused")):
            success, msg = adapter.start(_make_irrigator(), minutes=3)

        assert not success
        assert "keep-alive is not supported in the server" in msg
        fake_cloud.sendcommand.assert_not_called()

    def test_actuation_failure_propagates(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """A Cloud failure is reported as ``(False, message)``."""
        fake_cloud.sendcommand.return_value = {"success": False, "msg": "Device offline"}
        success, msg = adapter.on(_make_irrigator())

        assert not success
        assert "failed" in msg.lower()

    def test_actuation_network_exception_propagates(self, fake_cloud: MagicMock, adapter: IK10PWAdapter) -> None:
        """A network error during actuation propagates to the caller."""
        fake_cloud.sendcommand.side_effect = ConnectionError("Network unreachable")
        with pytest.raises(ConnectionError):
            adapter.on(_make_irrigator())


class TestIK10PWAdapterStatus:
    """``status`` reads cloud when local isn't reachable."""

    def test_status_parses_cloud_response(
        self, fake_cloud: MagicMock, gateway: DeviceGateway, adapter: IK10PWAdapter
    ) -> None:
        """``status`` parses the Cloud status into named fields."""
        fake_cloud.getstatus.return_value = {
            "success": True,
            "result": [
                {"code": "switch", "value": True},
                {"code": "work_state", "value": "watering"},
            ],
        }
        # Force the local path to fail so the adapter falls back to cloud.
        with patch.object(gateway, "open_local", side_effect=ConnectionError("no route")):
            status = adapter.status(_make_irrigator())

        assert status["running"] is True
        assert status["work_state"] == "watering"


class TestAlarmParser:
    """alarm_indicates_no_water handles the multiple shapes the DP can take."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, False),
            (0, False),
            (1, True),
            (3, True),  # bitmap with bit 0 set
            (2, False),  # bitmap without bit 0
            (False, False),
            (True, True),
            ("0", False),
            ("1", True),
            ("", False),
            ("garbage", False),
            ({"unexpected": "shape"}, False),
        ],
    )
    def test_alarm_parser(self, value: object, *, expected: bool) -> None:
        """Each supported alarm-DP shape decodes to the expected no-water flag."""
        assert alarm_indicates_no_water(value) is expected


class TestIK10PWReadHealth:
    """``read_health`` wraps the local DP 105 read into a :class:`DeviceHealthState`."""

    def _make_local_status(self, *, dps: dict[str, object]) -> MagicMock:
        fake_local = MagicMock()
        fake_local.status.return_value = {"dps": dps}
        return fake_local

    def test_no_water_alarm_surfaces(self, gateway: DeviceGateway, adapter: IK10PWAdapter) -> None:
        """A set alarm bit surfaces as the no-water health alarm."""
        fake_local = self._make_local_status(dps={"1": True, "104": 42, "105": 1, "106": 2})
        with patch.object(gateway, "open_local", return_value=fake_local):
            state = adapter.read_health(_make_irrigator())

        assert state.offline is False
        assert HealthAlarm.NO_WATER in state.alarms
        assert state.raw["alarm_raw"] == 1
        assert state.raw["running"] is True
        assert state.raw["left_time"] == LOCAL_LEFT_TIME
        assert state.raw["work_status"] == LOCAL_WORK_STATUS
        assert state.raw["source"] == "local"

    def test_clear_alarm(self, gateway: DeviceGateway, adapter: IK10PWAdapter) -> None:
        """A clear alarm DP yields no alarms."""
        fake_local = self._make_local_status(dps={"1": True, "105": 0})
        with patch.object(gateway, "open_local", return_value=fake_local):
            state = adapter.read_health(_make_irrigator())

        assert state.offline is False
        assert HealthAlarm.NO_WATER not in state.alarms
        assert state.raw["alarm_raw"] == 0

    def test_missing_dp(self, gateway: DeviceGateway, adapter: IK10PWAdapter) -> None:
        """A missing alarm DP yields no alarms rather than an error."""
        fake_local = self._make_local_status(dps={"1": True})
        with patch.object(gateway, "open_local", return_value=fake_local):
            state = adapter.read_health(_make_irrigator())

        assert state.offline is False
        assert HealthAlarm.NO_WATER not in state.alarms
        assert state.raw["alarm_raw"] is None

    def test_local_failure_marks_offline(self, gateway: DeviceGateway, adapter: IK10PWAdapter) -> None:
        """A failed local connection marks the device offline."""
        with patch.object(gateway, "open_local", side_effect=ConnectionError("no route")):
            state = adapter.read_health(_make_irrigator())

        assert state.offline is True
        assert state.alarms == frozenset()
        assert "no route" in state.raw["error"]

    def test_error_dict_marks_offline(self, gateway: DeviceGateway, adapter: IK10PWAdapter) -> None:
        """An unreachable device answers with an error dict (no exception) and still reads offline."""
        fake_local = MagicMock()
        fake_local.status.return_value = {"Error": "Network Error: Device Unreachable", "Err": "905", "Payload": None}
        with patch.object(gateway, "open_local", return_value=fake_local):
            state = adapter.read_health(_make_irrigator())

        assert state.offline is True
        assert state.alarms == frozenset()
        assert state.raw == {"error": "local read failed: Network Error: Device Unreachable"}


class TestRegistry:
    """Smoke checks: the registry yields the expected concrete adapters."""

    def test_registry_resolves_the_irrigator_model_key(self, registry: DeviceRegistry) -> None:
        """The irrigator model key resolves to the IK10PW adapter."""
        assert isinstance(registry.get_irrigator(_make_irrigator("rainpoint.ik10pw")), IK10PWAdapter)

    def test_registry_resolves_the_sensor_model_key(self, registry: DeviceRegistry) -> None:
        """The sensor model key resolves to the TR301Z adapter."""
        assert isinstance(registry.get_sensor(_make_sensor()), TR301ZAdapter)

    def test_health_state_is_typed(self, adapter: IK10PWAdapter) -> None:
        """``read_health`` returns a typed ``DeviceHealthState``."""
        state = adapter.read_health(_make_irrigator())
        assert isinstance(state, DeviceHealthState)
