"""AI-14 送達状態の追跡と、AI-15 受信→結果の横断条件のunit test。Brokerへ接続しない。"""

import unittest
from datetime import UTC, datetime, timedelta
from threading import Lock
from unittest.mock import patch

import numpy as np
import paho.mqtt.client as paho

from app.application.sensor_input import SensorInputService
from app.core.config import Settings
from app.domain.sensor import InvalidSensorBatch, SensorBatch, SensorSample
from app.integrations.mqtt_client import MqttConnection, MqttSensorInput
from app.processing.buffer import SensorWindow
from app.processing.inference import Prediction
from app.processing.pipeline import InputPipeline
from app.processing.result import (
    DeliveryState,
    PublishAttempt,
    ResultDeliveryTracker,
    create_result_event,
)

ENDED_AT = datetime(2026, 12, 3, 1, 0, 1, 980000, tzinfo=UTC)
PREDICTION = Prediction(p_fall=0.91, result="fall", model_version="model")


def window(ended_at: datetime = ENDED_AT, generation: int = 0) -> SensorWindow:
    return SensorWindow(
        device_code="ESP32-001",
        started_at=ended_at - timedelta(seconds=1.98),
        ended_at=ended_at,
        values=np.zeros((100, 6), dtype=np.float32),
        generation=generation,
    )


def event(**kwargs):
    return create_result_event(
        window(**kwargs), result="fall", model_version="model", score=0.9
    )


class FakeHandle:
    def __init__(self, published: bool = False, error: Exception | None = None):
        self.published = published
        self.error = error

    def is_published(self) -> bool:
        if self.error is not None:
            raise self.error
        return self.published


def accepted(handle=None) -> PublishAttempt:
    return PublishAttempt(
        DeliveryState.ACCEPTED_BY_CLIENT, handle=handle or FakeHandle()
    )


class ResultDeliveryTrackerTest(unittest.TestCase):
    def tracker(self, capacity: int = 10) -> ResultDeliveryTracker:
        return ResultDeliveryTracker(ack_timeout_seconds=5.0, capacity=capacity)

    def test_ack_moves_accepted_result_to_acked(self):
        tracker, handle = self.tracker(), FakeHandle()
        self.assertEqual(tracker.record(event(), accepted(handle), now_monotonic=0), [])

        self.assertEqual(tracker.poll(now_monotonic=1.0), [])
        handle.published = True
        updates = tracker.poll(now_monotonic=1.5)

        self.assertEqual([u.state for u in updates], [DeliveryState.ACKED])
        self.assertAlmostEqual(updates[0].waited_seconds, 1.5)
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["pending"], 0)
        self.assertEqual(snapshot["accepted_by_client"], 1)
        self.assertEqual(snapshot["acked"], 1)

    def test_ack_timeout_boundary_is_delivery_unknown_not_failed(self):
        tracker = self.tracker()
        tracker.record(event(), accepted(), now_monotonic=10.0)

        self.assertEqual(tracker.poll(now_monotonic=14.999), [])
        updates = tracker.poll(now_monotonic=15.0)

        self.assertEqual(updates[0].state, DeliveryState.DELIVERY_UNKNOWN)
        self.assertEqual(updates[0].error_code, "ack_timeout")
        self.assertEqual(tracker.snapshot()["failed"], 0)
        self.assertEqual(tracker.snapshot()["delivery_unknown"], 1)
        # 一度確定した結果は追跡から外れ、二重に報告しない。
        self.assertEqual(tracker.poll(now_monotonic=30.0), [])

    def test_immediate_failure_is_not_tracked(self):
        tracker = self.tracker()
        attempt = PublishAttempt(DeliveryState.FAILED, error_code="queue_full")

        updates = tracker.record(event(), attempt, now_monotonic=0)

        self.assertEqual([u.state for u in updates], [DeliveryState.FAILED])
        self.assertEqual(tracker.snapshot()["pending"], 0)
        self.assertEqual(tracker.snapshot()["failed"], 1)

    def test_tracking_is_bounded_and_oldest_becomes_unknown(self):
        tracker = self.tracker(capacity=2)
        first = event()
        tracker.record(first, accepted(), now_monotonic=0)
        tracker.record(event(), accepted(), now_monotonic=1)

        updates = tracker.record(event(), accepted(), now_monotonic=2)

        self.assertEqual(len(updates), 1)
        self.assertIs(updates[0].event, first)
        self.assertEqual(updates[0].error_code, "tracking_capacity")
        self.assertEqual(tracker.snapshot()["pending"], 2)

    def test_client_error_on_completion_check_is_unknown(self):
        tracker = self.tracker()
        tracker.record(
            event(), accepted(FakeHandle(error=RuntimeError("x"))), now_monotonic=0
        )

        updates = tracker.poll(now_monotonic=0.1)

        self.assertEqual(updates[0].state, DeliveryState.DELIVERY_UNKNOWN)
        self.assertEqual(updates[0].error_code, "client_error")

    def test_invalid_configuration_is_rejected(self):
        for kwargs in (
            {"ack_timeout_seconds": 0, "capacity": 1},
            {"ack_timeout_seconds": 1, "capacity": 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ResultDeliveryTracker(**kwargs)


class FakePahoInfo:
    def __init__(self, rc: int) -> None:
        self.rc = rc

    def is_published(self) -> bool:
        return False


class FakePahoClient:
    def __init__(self, rc: int = 0, error: Exception | None = None) -> None:
        self.rc = rc
        self.error = error
        self.calls = 0

    def publish(self, topic, payload, qos=0, retain=False):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return FakePahoInfo(self.rc)


class MqttPublishClassificationTest(unittest.TestCase):
    def attempt(self, client: FakePahoClient) -> PublishAttempt:
        receiver = MqttSensorInput(SensorInputService(consume=lambda _batch: None))
        connection = MqttConnection(Settings(), receiver)
        connection.client = client
        connection.connected = True
        return connection.publish_result("ESP32-001", b"{}")

    def test_success_is_accepted_by_client_with_handle(self):
        attempt = self.attempt(FakePahoClient(rc=paho.MQTT_ERR_SUCCESS))
        self.assertIs(attempt.state, DeliveryState.ACCEPTED_BY_CLIENT)
        self.assertIsNotNone(attempt.handle)

    def test_full_paho_queue_is_failed(self):
        attempt = self.attempt(FakePahoClient(rc=paho.MQTT_ERR_QUEUE_SIZE))
        self.assertIs(attempt.state, DeliveryState.FAILED)
        self.assertEqual(attempt.error_code, "queue_full")

    def test_no_conn_is_unknown_because_paho_keeps_qos1_message(self):
        attempt = self.attempt(FakePahoClient(rc=paho.MQTT_ERR_NO_CONN))
        self.assertIs(attempt.state, DeliveryState.DELIVERY_UNKNOWN)
        self.assertIsNone(attempt.handle)

    def test_exception_from_publish_is_failed(self):
        attempt = self.attempt(FakePahoClient(error=ValueError("payload")))
        self.assertIs(attempt.state, DeliveryState.FAILED)


class FakeInference:
    def __init__(self) -> None:
        self.calls = 0

    def predict(self, _values):
        self.calls += 1
        return PREDICTION


class FakeConnection:
    def __init__(self, attempt_factory=accepted) -> None:
        self.state_lock = Lock()
        self.attempt_factory = attempt_factory
        self.handles: list[FakeHandle] = []
        self.results: list[bytes] = []
        self.logs: list[dict] = []
        self.subscribed = True
        self.generation = 0

    def can_publish(self, generation):
        return generation == self.generation

    def publish_result(self, _device_code, payload):
        self.results.append(payload)
        handle = FakeHandle()
        self.handles.append(handle)
        return self.attempt_factory(handle)

    def publish_operation_log(self, record):
        self.logs.append(record)
        return True


class FakeDeviceManager:
    def __init__(self, state: str = "ACTIVE", on_resolve=None) -> None:
        self.state = state
        self.on_resolve = on_resolve
        self.resolved: list[str] = []

    def resolve(self, code: str) -> str:
        self.resolved.append(code)
        if self.on_resolve is not None:
            self.on_resolve()
        return self.state

    def snapshot(self):
        return {"configured": True}

    def expire(self):
        return None

    def close(self):
        return None


def pipeline(settings: Settings | None = None) -> InputPipeline:
    result = InputPipeline(settings or Settings(window_step=100), FakeInference())
    result.connection = FakeConnection()
    result.receiver.discontinuity.clear()
    return result


def batch(count: int, *, generation: int = 0, start: datetime = ENDED_AT):
    samples = tuple(
        SensorSample(
            device_code="ESP32-001",
            measured_at=start + timedelta(milliseconds=20 * index),
            accelerometer=(0.0, 0.0, 1.0),
            gyroscope=(0.0, 0.0, 0.0),
        )
        for index in range(count)
    )
    return SensorBatch("ESP32-001", samples, start, generation)


class PipelineDeliveryTest(unittest.TestCase):
    def test_ack_timeout_is_reported_once_and_result_is_not_republished(self):
        p = pipeline()
        with patch("app.processing.pipeline.monotonic", return_value=100.0):
            p._process_window(window())
        with patch("app.processing.pipeline.monotonic", return_value=105.0):
            p._poll_deliveries()
            p._poll_deliveries()

        self.assertEqual(len(p.connection.results), 1)
        errors = [log for log in p.connection.logs if log["event"] == "PUBLISH_ERROR"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["delivery_state"], "DELIVERY_UNKNOWN")
        self.assertEqual(errors[0]["error_code"], "ack_timeout")
        self.assertIn("event_id", errors[0])
        self.assertEqual(p.delivery.snapshot()["delivery_unknown"], 1)

    def test_ack_is_counted_without_extra_operation_log(self):
        p = pipeline()
        p._process_window(window())
        log_count = len(p.connection.logs)
        p.connection.handles[0].published = True

        p._poll_deliveries()

        self.assertEqual(p.delivery.snapshot()["acked"], 1)
        self.assertEqual(len(p.connection.logs), log_count)

    def test_unknown_on_publish_is_counted_as_failure_not_success(self):
        p = pipeline()
        p.connection.attempt_factory = lambda _handle: PublishAttempt(
            DeliveryState.DELIVERY_UNKNOWN, error_code="paho_rc_4"
        )

        p._process_window(window())

        self.assertEqual(p.published_results, 0)
        self.assertEqual(p.publish_failures, 1)
        self.assertEqual(p.connection.logs[-1]["delivery_state"], "DELIVERY_UNKNOWN")


class PipelineFreshnessTest(unittest.TestCase):
    def test_stale_window_is_dropped_before_publish(self):
        p = pipeline(Settings(window_step=100, buffer_max_sample_age_seconds=10))

        p._process_window(window(ended_at=datetime.now(UTC) - timedelta(seconds=11)))

        self.assertEqual(p.connection.results, [])
        self.assertEqual(p.stale_results, 1)
        self.assertEqual(p.connection.logs[-1]["error_code"], "stale_result")

    def test_fresh_window_is_published_when_age_limit_is_set(self):
        p = pipeline(Settings(window_step=100, buffer_max_sample_age_seconds=10))

        p._process_window(window(ended_at=datetime.now(UTC) - timedelta(seconds=1)))

        self.assertEqual(len(p.connection.results), 1)
        self.assertEqual(p.stale_results, 0)

    def test_without_age_limit_old_window_is_still_published(self):
        # 鮮度上限は未合意。設定されていない場合に独自値で捨てない。
        p = pipeline()

        p._process_window(window())

        self.assertEqual(len(p.connection.results), 1)

    def test_generation_change_after_inference_drops_result(self):
        p = pipeline()
        p.connection.generation = 1

        p._process_window(window(generation=0))

        self.assertEqual(p.connection.results, [])
        self.assertEqual(p.connection.logs[-1]["error_code"], "connection_not_ready")


class PipelineFlowTest(unittest.TestCase):
    def test_step_50_and_100_over_200_points(self):
        for step, expected in ((50, 3), (100, 2)):
            with self.subTest(step=step):
                p = pipeline(Settings(window_step=step))
                p._accept_batch(batch(200))
                self.assertEqual(len(p.connection.results), expected)

    def test_reconnect_during_device_api_wait_rejects_batch(self):
        p = pipeline()

        def reconnect():
            p.connection.generation += 1

        p.device_manager = FakeDeviceManager(on_resolve=reconnect)

        with self.assertRaisesRegex(InvalidSensorBatch, "interrupted_batch"):
            p._accept_batch(batch(100))
        self.assertEqual(p.inference.calls, 0)
        self.assertEqual(len(p.buffer_manager), 0)

    def test_queue_overflow_during_device_api_wait_rejects_batch(self):
        p = pipeline()
        p.device_manager = FakeDeviceManager(on_resolve=p.receiver.discontinuity.set)

        with self.assertRaisesRegex(InvalidSensorBatch, "interrupted_batch"):
            p._accept_batch(batch(100))
        self.assertEqual(p.connection.results, [])

    def test_inactive_device_is_rejected_before_buffer_and_inference(self):
        for state in ("INACTIVE", "NOT_FOUND", "UNKNOWN"):
            with self.subTest(state=state):
                p = pipeline()
                p.device_manager = FakeDeviceManager(state=state)

                with self.assertRaisesRegex(
                    InvalidSensorBatch, f"device_{state.lower()}"
                ):
                    p._accept_batch(batch(100))
                self.assertEqual(p.inference.calls, 0)
                self.assertEqual(len(p.buffer_manager), 0)

    def test_device_reset_requires_new_100_points(self):
        p = pipeline()
        p._accept_batch(batch(60))
        # 無効化→復帰でDeviceManagerが呼ぶreset callback相当。
        p._reset_device("ESP32-001", "device_inactive")
        p._accept_batch(batch(60, start=ENDED_AT + timedelta(seconds=2)))
        self.assertEqual(p.connection.results, [])

        p._accept_batch(batch(40, start=ENDED_AT + timedelta(seconds=3.2)))
        self.assertEqual(len(p.connection.results), 1)


if __name__ == "__main__":
    unittest.main()
