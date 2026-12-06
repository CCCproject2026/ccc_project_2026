"""推論結果の生成とMQTT Publish境界のunit test。Brokerへ接続しない。"""

import json
import unittest
from datetime import UTC, datetime, timedelta
from threading import Lock

import numpy as np

from app.application.sensor_input import SensorInputService
from app.core.config import Settings
from app.domain.sensor import InvalidSensorBatch, SensorBatch, SensorSample
from app.integrations.mqtt_client import MqttConnection, MqttSensorInput
from app.processing.buffer import SensorWindow
from app.processing.inference import Prediction
from app.processing.pipeline import InputPipeline
from app.processing.result import create_result_event, format_utc

STARTED_AT = datetime(2026, 12, 3, 1, 0, 0, tzinfo=UTC)
ENDED_AT = STARTED_AT + timedelta(seconds=1, milliseconds=980)


def window(device_code: str = "ESP32-001", generation: int = 3) -> SensorWindow:
    return SensorWindow(
        device_code=device_code,
        started_at=STARTED_AT,
        ended_at=ENDED_AT,
        values=np.zeros((100, 6), dtype=np.float32),
        generation=generation,
    )


class FakePublishInfo:
    rc = 0


class FakeMqttClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, int, bool]] = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.calls.append((topic, payload, qos, retain))
        return FakePublishInfo()


def connection() -> tuple[MqttConnection, FakeMqttClient]:
    receiver = MqttSensorInput(SensorInputService(consume=lambda _batch: None))
    result = MqttConnection(Settings(), receiver)
    fake = FakeMqttClient()
    result.client = fake
    result.connected = True
    result.subscribed = True
    result.generation = 3
    return result, fake


class ResultEventTest(unittest.TestCase):
    def test_payload_matches_web_contract_and_uses_utc_milliseconds(self):
        event = create_result_event(
            window(),
            result="fall",
            model_version="sisfall-a7d4589b1542-8bc81b30acf3",
            score=0.93,
            event_id="6f1c2a9e-3b4d-4e8f-9a01-2c3d4e5f6a7b",
        )

        self.assertEqual(
            event.payload(),
            {
                "event_id": "6f1c2a9e-3b4d-4e8f-9a01-2c3d4e5f6a7b",
                "device_code": "ESP32-001",
                "result": "fall",
                "detected_at": "2026-12-03T01:00:01.980Z",
                "model_version": "sisfall-a7d4589b1542-8bc81b30acf3",
                "score": 0.93,
            },
        )
        self.assertEqual(json.loads(event.encode()), event.payload())

    def test_new_event_gets_a_uuid_and_invalid_values_are_rejected(self):
        event = create_result_event(
            window(),
            result="normal",
            model_version="model",
            score=0.0,
        )
        self.assertRegex(
            event.event_id,
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        )

        for kwargs in (
            {"result": "unknown", "model_version": "model", "score": 0.5},
            {"result": "fall", "model_version": "", "score": 0.5},
            {"result": "fall", "model_version": "model", "score": 1.1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                create_result_event(window(), **kwargs)

    def test_naive_datetime_is_rejected(self):
        with self.assertRaises(ValueError):
            format_utc(datetime(2026, 12, 3))


class MqttResultPublisherTest(unittest.TestCase):
    def test_publish_result_uses_event_topic_qos1_and_no_retain(self):
        mqtt, fake = connection()
        event = create_result_event(
            window(), result="fall", model_version="model", score=0.9
        )

        self.assertTrue(mqtt.publish_result(event.device_code, event.encode()))
        topic, payload, qos, retain = fake.calls[0]
        self.assertEqual(topic, "fall/ESP32-001/events")
        self.assertEqual(qos, 1)
        self.assertFalse(retain)
        self.assertEqual(json.loads(payload)["event_id"], event.event_id)

    def test_publish_log_uses_separate_topic_qos0(self):
        mqtt, fake = connection()

        self.assertTrue(mqtt.publish_operation_log({"event": "INFERENCE_SUCCESS"}))
        topic, payload, qos, retain = fake.calls[0]
        self.assertEqual(topic, "ai/server/logs")
        self.assertEqual(qos, 0)
        self.assertFalse(retain)
        self.assertEqual(json.loads(payload)["event"], "INFERENCE_SUCCESS")

    def test_disconnected_or_stale_generation_is_not_published(self):
        mqtt, fake = connection()
        event = create_result_event(
            window(), result="normal", model_version="model", score=0.1
        )

        self.assertFalse(mqtt.can_publish(2))
        mqtt.connected = False
        self.assertFalse(mqtt.can_publish(3))
        self.assertFalse(mqtt.publish_result(event.device_code, event.encode()))
        self.assertEqual(fake.calls, [])


class FakeInference:
    def __init__(self, prediction=None, error=None) -> None:
        self.prediction = prediction
        self.error = error
        self.windows = []

    def predict(self, values):
        self.windows.append(values)
        if self.error is not None:
            raise self.error
        return self.prediction


class FakeConnection:
    def __init__(self, *, can_publish=True, publish_result=True) -> None:
        self.state_lock = Lock()
        self.can_publish_value = can_publish
        self.publish_result_value = publish_result
        self.results = []
        self.logs = []

    def can_publish(self, _generation):
        return self.can_publish_value

    def publish_result(self, _device_code, payload):
        self.results.append(payload)
        return self.publish_result_value

    def publish_operation_log(self, record):
        self.logs.append(record)
        return True


def pipeline_with(inference):
    pipeline = InputPipeline(Settings(window_step=100), inference)
    pipeline.connection = FakeConnection()
    return pipeline


PREDICTION = Prediction(
    p_fall=0.91,
    result="fall",
    model_version="sisfall-a7d4589b1542-8bc81b30acf3",
)


class PipelinePublishTest(unittest.TestCase):
    def test_successful_inference_publishes_result_and_structured_log(self):
        inference = FakeInference(prediction=PREDICTION)
        pipeline = pipeline_with(inference)

        pipeline._process_window(window())

        self.assertEqual(len(inference.windows), 1)
        self.assertEqual(len(pipeline.connection.results), 1)
        self.assertEqual(json.loads(pipeline.connection.results[0])["result"], "fall")
        self.assertEqual(pipeline.published_results, 1)
        success = pipeline.connection.logs[-1]
        self.assertEqual(success["event"], "INFERENCE_SUCCESS")
        self.assertEqual(success["device_code"], "ESP32-001")
        self.assertAlmostEqual(success["score"], 0.91)
        self.assertEqual(success["window_end"], "2026-12-03T01:00:01.980Z")

    def test_inference_error_is_not_published_as_normal(self):
        pipeline = pipeline_with(FakeInference(error=RuntimeError("bad window")))

        pipeline._process_window(window())

        self.assertEqual(pipeline.connection.results, [])
        self.assertEqual(pipeline.inference_errors, 1)
        self.assertEqual(pipeline.connection.logs[-1]["event"], "INFERENCE_ERROR")
        self.assertEqual(pipeline.connection.logs[-1]["error_code"], "RuntimeError")

    def test_publish_failure_is_counted_and_reported(self):
        pipeline = pipeline_with(FakeInference(prediction=PREDICTION))
        pipeline.connection = FakeConnection(publish_result=False)

        pipeline._process_window(window())

        self.assertEqual(json.loads(pipeline.connection.results[0])["result"], "fall")
        self.assertEqual(pipeline.published_results, 0)
        self.assertEqual(pipeline.publish_failures, 1)
        self.assertEqual(pipeline.connection.logs[-1]["event"], "PUBLISH_ERROR")

    def test_connection_generation_change_drops_result(self):
        pipeline = pipeline_with(FakeInference(prediction=PREDICTION))
        pipeline.connection = FakeConnection(can_publish=False)

        pipeline._process_window(window())

        self.assertEqual(pipeline.connection.results, [])
        self.assertEqual(pipeline.connection.logs[-1]["event"], "RESULT_DROPPED")


class PipelineAcceptTest(unittest.TestCase):
    def test_accept_batch_reaches_inference_and_publish_without_broker(self):
        inference = FakeInference(prediction=PREDICTION)
        pipeline = pipeline_with(inference)
        samples = tuple(
            SensorSample(
                device_code="ESP32-001",
                measured_at=STARTED_AT + timedelta(milliseconds=20 * index),
                accelerometer=(0.0, 0.0, 1.0),
                gyroscope=(0.0, 0.0, 0.0),
            )
            for index in range(100)
        )
        batch = SensorBatch("ESP32-001", samples, STARTED_AT, 0)
        # FakeConnectionにはgeneration/subscribedが無いため、受理チェック用の値だけ足す。
        pipeline.connection.subscribed = True
        pipeline.connection.generation = 0
        pipeline.receiver.discontinuity.clear()

        pipeline._accept_batch(batch)

        self.assertEqual(len(pipeline.connection.results), 1)
        self.assertEqual(pipeline.accepted_samples, 100)

    def test_invalid_sample_rejects_batch_and_discards_partial_segment(self):
        pipeline = pipeline_with(FakeInference(prediction=PREDICTION))
        good = SensorSample(
            device_code="ESP32-001",
            measured_at=STARTED_AT,
            accelerometer=(0.0, 0.0, 1.0),
            gyroscope=(0.0, 0.0, 0.0),
        )
        # float32範囲外。decodeを通過した後の境界値異常を模擬する。
        bad = SensorSample(
            device_code="ESP32-001",
            measured_at=STARTED_AT + timedelta(milliseconds=20),
            accelerometer=(1e40, 0.0, 1.0),
            gyroscope=(0.0, 0.0, 0.0),
        )
        batch = SensorBatch("ESP32-001", (good, bad), STARTED_AT, 0)
        pipeline.connection.subscribed = True
        pipeline.connection.generation = 0
        pipeline.receiver.discontinuity.clear()

        with self.assertRaises(InvalidSensorBatch):
            pipeline._accept_batch(batch)

        self.assertEqual(len(pipeline.buffer_manager), 0)
        self.assertEqual(pipeline.accepted_samples, 0)


if __name__ == "__main__":
    unittest.main()
