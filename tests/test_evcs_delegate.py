import json
import os
import sys
import unittest
import uuid
from datetime import datetime, timezone

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)
sys.path.insert(0, os.path.join(_REPO_ROOT, "ext", "aiovelib"))

import helper  # noqa: E402  (must be imported before globals/evcs_delegate -- circular import)
from globals import EvcsGxFlags, C_DISABLE_EVCS_CONTROL, C_EVCS_VRM_FLAGS  # noqa: E402
from evcs_delegate import EVCSDelegate  # noqa: E402
from dynamicess_window import DynamicEssWindow  # noqa: E402
from s2python.common import ControlType, PowerRange, CommodityQuantity, Transition  # noqa: E402
from s2python.ombc import OMBCOperationMode, OMBCSystemDescription  # noqa: E402


_UNSET = object()


class FakeService:
    """Minimal stand-in for aiovelib.client.Service: only get_value/name/owner,
    which is all EVCSDelegate actually touches on it."""

    def __init__(self, name="com.victronenergy.evcharger.fake", owner=":1.99"):
        self.name = name
        self.owner = owner
        self._values = {"/Mode": 1, "/Status": 2}

    def get_value(self, path):
        return self._values.get(path)

    def set(self, path, value):
        self._values[path] = value


class FakeMonitor:
    """Minimal stand-in for helper.AioMonitor. KeepAlive always acks True,
    modelling an RM whose KeepAlive method doesn't verify session identity."""

    def __init__(self):
        self.keepalive_calls = 0

    async def dbus_call(self, service_name, path, method, signature, *args, **kwargs):
        if method == "KeepAlive":
            self.keepalive_calls += 1
        return [True]

    async def add_message_handler(self, *args, **kwargs):
        pass

    async def remove_message_handler(self, *args, **kwargs):
        pass


class DummyDess:
    active = True


class EvcsS2ActiveLivenessTest(unittest.IsolatedAsyncioTestCase):
    def _make_delegate(self, active_value=_UNSET):
        C_DISABLE_EVCS_CONTROL.current_value = 0  # control not administratively disabled
        service = FakeService()
        monitor = FakeMonitor()
        delegate = EVCSDelegate(service, 40, monitor, DummyDess())
        delegate.gx_flags = EvcsGxFlags.GX_AUTO_ACQUIRED | EvcsGxFlags.CONTROLLABLE
        if active_value is not _UNSET:
            service.set("/S2/0/Active", active_value)
        return delegate

    async def test_dead_rm_session_is_detected_even_though_keepalive_still_acks(self):
        """Session was confirmed alive at least once, then /S2/0/Active flips
        to 0 while still latched -> must be dropped so the retry-connect
        logic can re-acquire it."""
        delegate = self._make_delegate(active_value=1)
        await delegate._check_conditions()  # observes Active=1, arms the check

        result = await delegate._aiomonitor.dbus_call(
            delegate.service.name, delegate.s2rmpath, "KeepAlive", "s", "CEM")
        self.assertEqual(result, [True])

        delegate.service.set("/S2/0/Active", 0)
        await delegate._check_conditions()

        self.assertNotIn(EvcsGxFlags.CONTROLLABLE, delegate.gx_flags)

    async def test_healthy_session_is_left_alone(self):
        """/S2/0/Active=1 -> no false-positive disconnect."""
        delegate = self._make_delegate(active_value=1)
        before = delegate.gx_flags

        await delegate._check_conditions()

        self.assertEqual(delegate.gx_flags, before)

    async def test_missing_active_path_is_not_treated_as_dead(self):
        """Charger that doesn't publish /S2/0/Active at all (get_value ->
        None) must not be wrongly disconnected."""
        delegate = self._make_delegate(active_value=_UNSET)
        before = delegate.gx_flags

        await delegate._check_conditions()

        self.assertEqual(delegate.gx_flags, before)

    async def test_freshly_connected_session_is_not_dropped_before_rm_publishes_active(self):
        """Right after begin(), /S2/0/Active is read from aiovelib's locally
        cached Item (see ext/aiovelib/aiovelib/client.py Service.get_value) --
        it isn't a live read, and the RM hasn't necessarily published (or we
        haven't yet received) Active=1 by the time the very next
        _check_conditions() tick runs. A session that has never yet been
        observed as active must not be torn down just because it hasn't
        confirmed itself alive yet."""
        delegate = self._make_delegate(active_value=0)
        before = delegate.gx_flags

        await delegate._check_conditions()

        self.assertEqual(delegate.gx_flags, before)

        # once the RM does publish Active=1, the session must still be
        # usable -- confirm the check arms itself rather than staying stuck.
        delegate.service.set("/S2/0/Active", 1)
        await delegate._check_conditions()
        self.assertEqual(delegate.gx_flags, before)

        delegate.service.set("/S2/0/Active", 0)
        await delegate._check_conditions()
        self.assertNotIn(EvcsGxFlags.CONTROLLABLE, delegate.gx_flags)


class EvcsScheduledSetpointTest(unittest.IsolatedAsyncioTestCase):
    """Scheduled kWh in window.to_ev must be converted to average W over window.duration (seconds)."""

    def _make_delegate(self):
        C_DISABLE_EVCS_CONTROL.current_value = 0
        C_EVCS_VRM_FLAGS.current_value = "{}"
        delegate = EVCSDelegate(FakeService(), 40, FakeMonitor(), DummyDess())
        delegate.gx_flags = EvcsGxFlags.CONTROLLABLE
        delegate.active_control_type = ControlType.OPERATION_MODE_BASED_CONTROL
        delegate.ombc_active_operation_mode = object()
        delegate.ombc_system_description = object()

        async def _noop():
            pass

        delegate._approach_setpoint = _noop
        return delegate

    def _make_window(self, kwh, duration):
        return DynamicEssWindow(
            datetime.now(timezone.utc), duration, 50, 50, True, 0, 0, 0, 0,
            json.dumps({"40": kwh}))

    async def _run(self, kwh, duration):
        delegate = self._make_delegate()
        await delegate.loop(self._make_window(kwh, duration), datetime.now(timezone.utc))
        return delegate

    async def test_15min_window(self):
        delegate = await self._run(kwh=1.0, duration=900)
        self.assertAlmostEqual(delegate.power_setpoint, 4000)
        self.assertIn(EvcsGxFlags.CHARGING, delegate.gx_flags)
        self.assertIn(EvcsGxFlags.SCHEDULED, delegate.gx_flags)

    async def test_60min_window(self):
        delegate = await self._run(kwh=2.0, duration=3600)
        self.assertAlmostEqual(delegate.power_setpoint, 2000)

    async def test_30min_window(self):
        delegate = await self._run(kwh=1.5, duration=1800)
        self.assertAlmostEqual(delegate.power_setpoint, 3000)

    async def test_zero_duration_does_not_divide_by_zero(self):
        delegate = await self._run(kwh=1.0, duration=0)
        self.assertEqual(delegate.power_setpoint, 0)

    async def test_zero_energy_stops_charging(self):
        delegate = self._make_delegate()
        delegate.add_flag(EvcsGxFlags.CHARGING)
        delegate.power_setpoint = 4000
        await delegate.loop(self._make_window(0, 900), datetime.now(timezone.utc))
        self.assertEqual(delegate.power_setpoint, 0)
        self.assertNotIn(EvcsGxFlags.CHARGING, delegate.gx_flags)


class EvcsRangeModelTest(unittest.IsolatedAsyncioTestCase):
    """_approach_setpoint() against OMBC models that contain power ranges."""

    @staticmethod
    def _mode(label, start, end):
        return OMBCOperationMode(
            id=uuid.uuid4(), diagnostic_label=label, abnormal_condition_only=False,
            power_ranges=[PowerRange(start_of_range=start, end_of_range=end,
                                     commodity_quantity=CommodityQuantity.ELECTRIC_POWER_L1)])

    def _make_delegate(self, modes, active, transitions=()):
        """modes: list of OMBCOperationMode. active: the mode the EVCS is in.
        transitions: (from_mode, to_mode) pairs."""
        C_DISABLE_EVCS_CONTROL.current_value = 0
        C_EVCS_VRM_FLAGS.current_value = "{}"
        delegate = EVCSDelegate(FakeService(), 40, FakeMonitor(), DummyDess())
        # same ordering as the model-update handler: highest end_of_range first.
        ordered = sorted(modes, key=lambda m: sum(r.end_of_range for r in m.power_ranges), reverse=True)
        delegate.ombc_system_description = OMBCSystemDescription(
            message_id=uuid.uuid4(), valid_from=datetime.now(timezone.utc),
            operation_modes=ordered,
            transitions=[Transition(id=uuid.uuid4(), from_=f.id, to=t.id,
                                    start_timers=[], blocking_timers=[], abnormal_condition_only=False)
                         for f, t in transitions],
            timers=[])
        delegate.ombc_active_operation_mode = active
        delegate.sent = []

        async def _capture(message):
            delegate.sent.append(message)

        delegate._s2_send_message = _capture
        return delegate

    async def _approach(self, delegate, setpoint):
        delegate.power_setpoint = setpoint
        await delegate._approach_setpoint()
        self.assertEqual(len(delegate.sent), 1, "expected exactly one instruction")
        return delegate.sent[0]

    # 1) a single operation mode covering 0 - 11000W
    async def test_single_range_mode(self):
        full = self._mode("0-11000", 0, 11000)

        for setpoint, omf in ((5500, 0.5), (11000, 1.0), (20000, 1.0), (0, 0.0)):
            with self.subTest(setpoint=setpoint):
                delegate = self._make_delegate([full], active=full)
                instruction = await self._approach(delegate, setpoint)
                self.assertEqual(instruction.operation_mode_id, full.id)
                self.assertAlmostEqual(instruction.operation_mode_factor, omf, places=2)
                self.assertEqual(instruction.abnormal_condition, setpoint == 0)

    async def test_single_range_mode_unchanged_factor_is_not_resent(self):
        full = self._mode("0-11000", 0, 11000)
        delegate = self._make_delegate([full], active=full)
        delegate.ombc_active_operation_mode_factor = 0.5
        delegate.power_setpoint = 5500
        await delegate._approach_setpoint()
        self.assertEqual(delegate.sent, [])

        delegate.power_setpoint = 8250  # factor changes within the active mode
        await delegate._approach_setpoint()
        self.assertEqual(len(delegate.sent), 1)
        self.assertAlmostEqual(delegate.sent[0].operation_mode_factor, 0.75, places=2)

    # 2) dedicated standby (0W) + range 1 - 11000W
    async def test_standby_plus_range(self):
        standby = self._mode("standby", 0, 0)
        charge = self._mode("1-11000", 1, 11000)

        cases = (
            (0, standby, 1.0),
            (0.7, charge, 0.0),       # below the range minimum, but nearer to it than to standby
            (500, charge, 0.05),
            (5500, charge, 0.5),
            (20000, charge, 1.0),     # above the maximum -> clamped
        )
        for setpoint, expected_mode, omf in cases:
            with self.subTest(setpoint=setpoint):
                delegate = self._make_delegate(
                    [standby, charge], active=standby,
                    transitions=[(standby, charge), (charge, standby)])
                instruction = await self._approach(delegate, setpoint)
                self.assertEqual(instruction.operation_mode_id, expected_mode.id)
                self.assertAlmostEqual(instruction.operation_mode_factor, omf, places=2)
                self.assertEqual(instruction.abnormal_condition, expected_mode is standby)

    async def test_standby_plus_range_from_inside_range(self):
        standby = self._mode("standby", 0, 0)
        charge = self._mode("1-11000", 1, 11000)
        delegate = self._make_delegate(
            [standby, charge], active=charge,
            transitions=[(standby, charge), (charge, standby)])
        instruction = await self._approach(delegate, 0)
        self.assertEqual(instruction.operation_mode_id, standby.id)
        self.assertTrue(instruction.abnormal_condition)

    # 3) dedicated standby + two overlapping ranges 1 - 7200W and 4600 - 11000W
    async def test_standby_plus_two_overlapping_ranges(self):
        standby = self._mode("standby", 0, 0)
        low = self._mode("1-7200", 1, 7200)
        high = self._mode("4600-11000", 4600, 11000)

        cases = (
            (0, standby, 1.0),
            (3000, low, (3000 - 1) / (7200 - 1)),        # only the low range covers it
            (4000, low, (4000 - 1) / (7200 - 1)),
            (5000, high, (5000 - 4600) / (11000 - 4600)),  # both cover it -> highest max wins
            (9000, high, (9000 - 4600) / (11000 - 4600)),
            (20000, high, 1.0),                            # clamped to the highest range
        )
        # transition order deliberately puts the low range first: selection must not depend on it.
        transitions = [(standby, low), (standby, high), (low, standby), (high, standby)]
        for setpoint, expected_mode, omf in cases:
            with self.subTest(setpoint=setpoint):
                delegate = self._make_delegate(
                    [standby, low, high], active=standby, transitions=transitions)
                instruction = await self._approach(delegate, setpoint)
                self.assertEqual(instruction.operation_mode_id, expected_mode.id)
                self.assertAlmostEqual(instruction.operation_mode_factor, omf, places=2)

    async def test_unreachable_target_is_capped_when_only_low_range_is_eligible(self):
        standby = self._mode("standby", 0, 0)
        low = self._mode("1-7200", 1, 7200)
        high = self._mode("4600-11000", 4600, 11000)
        # no transition standby -> high, so it is not eligible
        delegate = self._make_delegate(
            [standby, low, high], active=standby, transitions=[(standby, low)])
        instruction = await self._approach(delegate, 10000)
        self.assertEqual(instruction.operation_mode_id, low.id)
        self.assertAlmostEqual(instruction.operation_mode_factor, 1.0, places=2)


if __name__ == "__main__":
    unittest.main()
