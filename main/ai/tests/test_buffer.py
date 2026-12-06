"""Buffer/Windowの標準ライブラリunit test。Brokerやモデルを使わない。"""

import unittest
from datetime import UTC, datetime, timedelta

from app.core.config import Settings
from app.domain.sensor import SensorSample
from app.processing.buffer import (
    AppendOutcome,
    AppendResult,
    BufferCapacityError,
    BufferManager,
    ContinuityPolicy,
)
from app.processing.pipeline import continuity_policy

BASE = datetime(2026, 1, 1, tzinfo=UTC)


def sample(code: str, index: int) -> SensorSample:
    return SensorSample(
        device_code=code,
        measured_at=BASE + timedelta(milliseconds=20 * index),
        accelerometer=(float(index), 0.0, 1.0),
        gyroscope=(0.0, 0.0, 0.0),
    )


def manager(
    *, window_step: int = 100, policy: ContinuityPolicy | None = None, **kwargs
) -> BufferManager:
    return BufferManager(
        policy=policy or ContinuityPolicy(), window_step=window_step, **kwargs
    )


def append(
    buffer: BufferManager,
    item: SensorSample,
    *,
    generation: int = 1,
    now_monotonic: float = 0,
    now_utc: datetime | None = None,
) -> AppendResult:
    # 既定では「サンプル時刻＝現在時刻」とし、鮮度検査の影響を受けないようにする。
    return buffer.append(
        item,
        generation=generation,
        now_monotonic=now_monotonic,
        now_utc=now_utc or item.measured_at,
    )


class BufferManagerTest(unittest.TestCase):
    def test_step_50_emits_100_150_200_and_window_is_immutable(self):
        buffer = manager(window_step=50)
        windows = []
        for index in range(200):
            result = append(
                buffer, sample("ESP32-001", index), generation=3, now_monotonic=index
            )
            if result.window is not None:
                windows.append(result.window)
        self.assertEqual(
            [window.ended_at for window in windows],
            [sample("ESP32-001", index).measured_at for index in (99, 149, 199)],
        )
        self.assertEqual(windows[0].values.shape, (100, 6))
        self.assertFalse(windows[0].values.flags.writeable)
        self.assertEqual(windows[0].values[0, 0], 0.0)
        self.assertEqual(windows[0].values[-1, 0], 99.0)
        self.assertEqual(windows[0].generation, 3)

    def test_step_100_emits_only_100_and_200(self):
        buffer = manager(window_step=100)
        emitted = [
            result.window
            for index in range(200)
            if (
                result := append(
                    buffer, sample("ESP32-001", index), now_monotonic=index
                )
            ).window
            is not None
        ]
        self.assertEqual(len(emitted), 2)

    def test_invalid_window_step_is_rejected(self):
        with self.assertRaises(ValueError):
            manager(window_step=30)

    def test_devices_are_isolated_and_duplicate_does_not_advance_count(self):
        buffer = manager()
        for index in range(99):
            self.assertIsNone(append(buffer, sample("A", index)).window)
            self.assertIsNone(append(buffer, sample("B", index)).window)
        duplicate = append(buffer, sample("A", 98), now_monotonic=100)
        self.assertEqual(duplicate.outcome, AppendOutcome.DUPLICATE)
        self.assertIsNone(duplicate.window)
        self.assertEqual(append(buffer, sample("A", 99)).window.device_code, "A")
        self.assertEqual(append(buffer, sample("B", 99)).window.device_code, "B")

    def test_duplicate_does_not_extend_offline_deadline(self):
        buffer = manager(policy=ContinuityPolicy(offline_after=timedelta(seconds=5)))
        append(buffer, sample("ESP32-001", 0), now_monotonic=0)
        append(buffer, sample("ESP32-001", 0), now_monotonic=4)
        self.assertEqual(buffer.expire(now_monotonic=5), ("ESP32-001",))

    def test_reverse_time_discards_the_point_and_requires_new_100_samples(self):
        buffer = manager()
        for index in range(50):
            append(buffer, sample("ESP32-001", index), now_monotonic=index)
        reverse = append(buffer, sample("ESP32-001", 10), now_monotonic=51)
        self.assertEqual(reverse.outcome, AppendOutcome.OUT_OF_ORDER)
        for index in range(51, 150):
            self.assertIsNone(
                append(buffer, sample("ESP32-001", index), now_monotonic=index).window
            )
        self.assertIsNotNone(
            append(buffer, sample("ESP32-001", 150), now_monotonic=150).window
        )

    def test_generation_change_and_expiry_reset_continuity(self):
        buffer = manager(policy=ContinuityPolicy(offline_after=timedelta(seconds=5)))
        for index in range(10):
            append(buffer, sample("ESP32-001", index), now_monotonic=index)
        append(buffer, sample("ESP32-001", 10), generation=2, now_monotonic=10)
        self.assertEqual(buffer.expire(now_monotonic=14), ())
        self.assertEqual(buffer.expire(now_monotonic=15), ("ESP32-001",))

    def test_expire_is_disabled_without_offline_policy(self):
        buffer = manager()
        append(buffer, sample("ESP32-001", 0), now_monotonic=0)
        self.assertEqual(buffer.expire(now_monotonic=10_000), ())
        self.assertEqual(len(buffer), 1)

    def test_capacity_rejects_new_device_without_evicting_existing_data(self):
        buffer = manager(max_devices=1)
        append(buffer, sample("A", 0))
        with self.assertRaises(BufferCapacityError):
            append(buffer, sample("B", 0))
        self.assertEqual(len(buffer), 1)


class ContinuityPolicyTest(unittest.TestCase):
    def test_unset_boundaries_accept_old_and_irregular_samples(self):
        buffer = manager()
        far_future_now = BASE + timedelta(days=365)
        first = append(buffer, sample("A", 0), now_utc=far_future_now)
        gap = append(buffer, sample("A", 1000), now_utc=far_future_now)
        self.assertEqual(first.outcome, AppendOutcome.ACCEPTED)
        self.assertEqual(gap.outcome, AppendOutcome.ACCEPTED)

    def test_stale_sample_is_dropped_when_max_age_is_set(self):
        buffer = manager(policy=ContinuityPolicy(max_sample_age=timedelta(seconds=60)))
        now = BASE + timedelta(seconds=61)
        self.assertEqual(
            append(buffer, sample("A", 0), now_utc=now).outcome, AppendOutcome.STALE
        )
        self.assertEqual(len(buffer), 0)
        # 境界ちょうどは受理する。
        self.assertEqual(
            append(
                buffer, sample("A", 0), now_utc=BASE + timedelta(seconds=60)
            ).outcome,
            AppendOutcome.ACCEPTED,
        )

    def test_future_sample_is_dropped_when_skew_is_set(self):
        buffer = manager(policy=ContinuityPolicy(max_future_skew=timedelta(seconds=5)))
        future = append(buffer, sample("A", 0), now_utc=BASE - timedelta(seconds=6))
        self.assertEqual(future.outcome, AppendOutcome.FUTURE)

    def test_interval_gap_restarts_the_segment(self):
        buffer = manager(
            policy=ContinuityPolicy(
                min_interval=timedelta(milliseconds=10),
                max_interval=timedelta(milliseconds=100),
            )
        )
        for index in range(50):
            append(buffer, sample("A", index))
        gap = append(buffer, sample("A", 60))
        self.assertEqual(gap.outcome, AppendOutcome.DISCONTINUITY)
        # gap点を先頭に新しい区間が始まるため、さらに99点でWindowになる。
        for index in range(61, 159):
            self.assertIsNone(append(buffer, sample("A", index)).window)
        self.assertIsNotNone(append(buffer, sample("A", 159)).window)

    def test_invalid_policy_values_are_rejected(self):
        with self.assertRaises(ValueError):
            ContinuityPolicy(max_sample_age=timedelta(0))
        with self.assertRaises(ValueError):
            ContinuityPolicy(
                min_interval=timedelta(seconds=2), max_interval=timedelta(seconds=1)
            )

    def test_policy_is_built_only_from_explicit_settings(self):
        self.assertEqual(continuity_policy(Settings()), ContinuityPolicy())
        policy = continuity_policy(
            Settings(
                offline_timeout_seconds=30,
                buffer_min_gap_seconds=0.001,
                buffer_max_gap_seconds=1,
                buffer_max_sample_age_seconds=60,
                buffer_max_future_skew_seconds=5,
            )
        )
        self.assertEqual(policy.offline_after, timedelta(seconds=30))
        self.assertEqual(policy.min_interval, timedelta(milliseconds=1))
        self.assertEqual(policy.max_interval, timedelta(seconds=1))
        self.assertEqual(policy.max_sample_age, timedelta(seconds=60))
        self.assertEqual(policy.max_future_skew, timedelta(seconds=5))


if __name__ == "__main__":
    unittest.main()
