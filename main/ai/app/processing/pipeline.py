"""受信Queueを処理する単一Worker。入力検証、Window生成、推論、結果送信を担当する。"""

import logging
from datetime import UTC, datetime, timedelta
from queue import Empty
from threading import Event, Thread
from time import monotonic
<<<<<<< HEAD
from typing import TYPE_CHECKING
=======
from uuid import uuid4
>>>>>>> main

from app.application.sensor_input import SensorInputService
from app.core.config import Settings
from app.domain.sensor import InvalidSensorBatch, SensorBatch
from app.integrations.device import DeviceApiClient, DeviceManager
<<<<<<< HEAD
from app.integrations.mqtt_client import MqttConnection, MqttSensorInput
from app.processing.buffer import BufferCapacityError, BufferManager, SensorWindow

if TYPE_CHECKING:
    from app.processing.inference import InferenceEngine
=======
from app.integrations.mqtt_client import (
    MAX_QUEUED_MESSAGES,
    MqttConnection,
    MqttSensorInput,
)
from app.processing.buffer import (
    BufferCapacityError,
    BufferManager,
    ContinuityPolicy,
    SensorWindow,
)
from app.processing.inference import InferenceEngine
from app.processing.result import (
    DeliveryState,
    DeliveryUpdate,
    ResultDeliveryTracker,
    create_result_event,
    format_utc,
)
>>>>>>> main

logger = logging.getLogger(__name__)

# Queue待機（0.2秒）から復帰して終了するための予算を、合計5秒の内側に残す。
WORKER_SHUTDOWN_RESERVE_SECONDS = 0.5


def _seconds(value: float | None) -> timedelta | None:
    return None if value is None else timedelta(seconds=value)


def continuity_policy(settings: Settings) -> ContinuityPolicy:
    """環境変数で明示された時刻境界だけをBufferへ渡す。未設定の検査は無効。"""
    return ContinuityPolicy(
        min_interval=_seconds(settings.buffer_min_gap_seconds),
        max_interval=_seconds(settings.buffer_max_gap_seconds),
        max_sample_age=_seconds(settings.buffer_max_sample_age_seconds),
        max_future_skew=_seconds(settings.buffer_max_future_skew_seconds),
        offline_after=_seconds(settings.offline_timeout_seconds),
    )


class InputPipeline:
    def __init__(
<<<<<<< HEAD
        self, settings: Settings, inference: "InferenceEngine | None" = None
=======
        self,
        settings: Settings,
        inference: InferenceEngine,
        *,
        server_run_id: str | None = None,
>>>>>>> main
    ) -> None:
        self.stop_requested = Event()
        self.accepted_batches = 0
        self.accepted_samples = 0
        self.rejected_batches = 0
<<<<<<< HEAD
        # Bufferの状態もWorkerだけが変更する。
        # 推論は受信と同じWorker内で直列実行する（結果送信は未接続・ログのみ）。
        self.inference = inference
=======
        # published_resultsはPahoが受け付けた件数（ACKED件数ではない）。
        self.published_results = 0
        self.publish_failures = 0
        self.stale_results = 0
        self.inference_errors = 0
        self.last_result_published_at: datetime | None = None
        # stdoutログとMQTT運用ログで同じ実行IDを使う。
        self.server_run_id = server_run_id or str(uuid4())
        self.inference = inference
        # 送信直前の鮮度上限。未合意のため、Bufferの古さ上限が設定された場合だけ使う。
        self.result_max_age_seconds = settings.buffer_max_sample_age_seconds
        self.delivery = ResultDeliveryTracker(
            ack_timeout_seconds=Settings.RESULT_ACK_TIMEOUT_SECONDS,
            capacity=MAX_QUEUED_MESSAGES,
        )
        # Bufferの状態もWorkerだけが変更する。
        # 時刻境界は未合意のため、明示設定された場合だけ有効化する。
>>>>>>> main
        self.buffer_manager = BufferManager(
            policy=continuity_policy(settings),
            window_step=settings.window_step,
        )
        self.device_manager = (
            DeviceManager(DeviceApiClient(settings), self._reset_device)
            if settings.device_api_url
            else None
        )
        self.device_api_state = (
            self.device_manager.snapshot()
            if self.device_manager
            else {"configured": False}
        )
        if self.device_manager is None:
            logger.warning("DEVICE_API_DISABLED mode=input_validation_only")
        self.receiver = MqttSensorInput(
            SensorInputService(consume=self._accept_batch), Settings.QUEUE_CAPACITY
        )
        self.connection = MqttConnection(settings, self.receiver)
        self.worker = Thread(target=self._run, name="sensor-input", daemon=True)

    def start(self) -> None:
        # 先にWorkerを起動して、購読直後の受信を処理できるようにする。
        self.worker.start()
        self.connection.start()

    def stop(self) -> None:
        # callbackの受付を止めた後でWorkerを終了する。残りQueueは復元しない。
        self.stop_requested.set()
        deadline = monotonic() + Settings.SHUTDOWN_TIMEOUT_SECONDS
        try:
            self.connection.stop(
                timeout=max(
                    0.0, deadline - monotonic() - WORKER_SHUTDOWN_RESERVE_SECONDS
                )
            )
        finally:
            # MQTT停止が失敗してもWorker終了とQueue解放を省略しない。
            if self.worker.ident is not None:
                self.worker.join(timeout=max(0.0, deadline - monotonic()))
            if self.worker.is_alive():
                raise RuntimeError("sensor input worker did not stop")
            with self.connection.state_lock:
                self._discard_queue(reason="shutdown")

    def snapshot(self) -> dict:
        with self.connection.state_lock:
            receive_rejections = self.receiver.rejection_counts()
            queue_discards = self.receiver.queue_discard_counts()
            return {
                "connected": self.connection.connected,
                "subscribed": self.connection.subscribed,
                "worker_alive": self.worker.is_alive(),
                "accepted_batches": self.accepted_batches,
                "accepted_samples": self.accepted_samples,
                "rejected_batches": self.rejected_batches
                + sum(receive_rejections.values()),
                "receive_rejections": receive_rejections,
                "discarded_batches": sum(queue_discards.values()),
                "queue_discards": queue_discards,
                "queue_size": self.receiver.queue.qsize(),
                "published_results": self.published_results,
                "publish_failures": self.publish_failures,
                "stale_results": self.stale_results,
                "result_delivery": self.delivery.snapshot(),
                "inference_errors": self.inference_errors,
                "last_result_published_at": (
                    format_utc(self.last_result_published_at)
                    if self.last_result_published_at
                    else None
                ),
                "device_api": self.device_api_state.copy(),
            }

    def _reset_device(self, code: str | None, reason: str) -> None:
        if code is None:
            reset_count = self.buffer_manager.reset_all(reason=reason)
        else:
            reset_count = int(self.buffer_manager.reset(code, reason=reason))
        logger.info(
            "DEVICE_CONTINUITY_RESET reason=%s scope=%s buffers=%d",
            reason,
            "all" if code is None else "device",
            reset_count,
        )

    def _update_device_snapshot(self) -> None:
        if self.device_manager is not None:
            with self.connection.state_lock:
                self.device_api_state = self.device_manager.snapshot()

    def _discard_queue(self, *, reason: str) -> int:
        return self.receiver.discard_pending(reason=reason)

    def _accept_batch(self, batch: SensorBatch) -> None:
        with self.connection.state_lock:
            self._ensure_current_batch(batch)
        # HTTPはstate_lock外・Worker内で直列実行。待機後に世代を再確認する。
        if self.device_manager is not None:
            state = self.device_manager.resolve(batch.device_code)
            self._update_device_snapshot()
            if state != "ACTIVE":
                raise InvalidSensorBatch(f"device_{state.lower()}")
        # decode中に切断や欠落が発生する場合があるため、受理の直前に再確認する。
        with self.connection.state_lock:
            self._ensure_current_batch(batch)
        windows = []
        now_utc = datetime.now(UTC)
        try:
            for sample in batch.samples:
                result = self.buffer_manager.append(
                    sample,
                    generation=batch.generation,
                    now_monotonic=monotonic(),
                    now_utc=now_utc,
                )
                if result.window is not None:
                    windows.append(result.window)
        except BufferCapacityError as error:
            # codeは生payloadに由来するため出力せず、安全な理由だけを返す。
            raise InvalidSensorBatch(str(error)) from None
        except ValueError:
            # float32範囲外等の不正値でWorkerを停止させない。途中まで追加した
            # サンプルが残らないよう、当該デバイスの連続区間を破棄して拒否する。
            self.buffer_manager.reset(batch.device_code, reason="invalid_sample")
            raise InvalidSensorBatch("invalid_sample") from None
        with self.connection.state_lock:
            self._ensure_current_batch(batch)
            self.accepted_batches += 1
            self.accepted_samples += len(batch.samples)
<<<<<<< HEAD
        # AI-15接続（結果送信は未実装のためログのみ）。
        # 受信成功と推論成功は別ログで区別する: INFERENCE_FAILED でも受付は成功。
        for window in windows:
            logger.info("SENSOR_WINDOW_GENERATED samples=%d", len(window.values))
            self._predict(window)
        logger.info("SENSOR_BATCH_ACCEPTED samples=%d", len(batch.samples))

    def _predict(self, window: SensorWindow) -> None:
        """Windowを推論へ渡す。推論の失敗で受付Workerを止めない。"""
        if self.inference is None:
            return
        try:
            prediction = self.inference.predict(window.values)
        except Exception:
            logger.exception("INFERENCE_FAILED")
            return
        logger.info(
            "INFERENCE p_fall=%.4f result=%s model_version=%s window=%s..%s",
            prediction.p_fall,
            prediction.result,
            prediction.model_version,
            window.started_at.isoformat(),
            window.ended_at.isoformat(),
        )

=======
        for window in windows:
            logger.info("SENSOR_WINDOW_GENERATED samples=%d", len(window.values))
            self._process_window(window)
        logger.info("SENSOR_BATCH_ACCEPTED samples=%d", len(batch.samples))

    def _process_window(self, window: SensorWindow) -> None:
        """1つのWindowを推論し、結果と運用ログをMQTTへ送る。"""
        started = monotonic()
        try:
            prediction = self.inference.predict(window.values)
            event = create_result_event(
                window,
                result=prediction.result,
                model_version=prediction.model_version,
                score=prediction.p_fall,
            )
        except Exception as error:
            # 不正WindowでWorker全体を止めない。結果をnormalとして送らない。
            with self.connection.state_lock:
                self.inference_errors += 1
            logger.error("INFERENCE_ERROR reason=%s", type(error).__name__)
            self._publish_log(
                "ERROR",
                "INFERENCE_ERROR",
                device_code=window.device_code,
                window_end=format_utc(window.ended_at),
                error_code=type(error).__name__,
            )
            return

        duration_ms = round((monotonic() - started) * 1000, 3)
        if not self.connection.can_publish(window.generation):
            # 切断・再接続を跨いだWindowは送らない。再接続後は100点から作り直す。
            self._drop_result(window, prediction.result, "connection_not_ready")
            return
        if self._is_stale_result(window):
            # Queue待ち・推論遅延で古くなった結果を、新規通知として送らない。
            with self.connection.state_lock:
                self.stale_results += 1
            self._drop_result(window, prediction.result, "stale_result")
            return
        attempt = self.connection.publish_result(event.device_code, event.encode())
        updates = self.delivery.record(event, attempt, now_monotonic=monotonic())
        if attempt.state is not DeliveryState.ACCEPTED_BY_CLIENT:
            with self.connection.state_lock:
                self.publish_failures += 1
            logger.error(
                "PUBLISH_ERROR result=%s state=%s error_code=%s",
                prediction.result,
                attempt.state,
                attempt.error_code,
            )
            self._publish_log(
                "ERROR",
                "PUBLISH_ERROR",
                device_code=window.device_code,
                window_end=format_utc(window.ended_at),
                result=prediction.result,
                event_id=event.event_id,
                delivery_state=str(attempt.state),
                error_code=attempt.error_code,
            )
            return
        # 受付時に返るのは、追跡上限から押し出された古い結果だけ。
        self._report_delivery(updates)

        with self.connection.state_lock:
            self.published_results += 1
            self.last_result_published_at = datetime.now(UTC)
        logger.info(
            "INFERENCE_SUCCESS result=%s score=%.4f duration_ms=%.1f",
            prediction.result,
            prediction.p_fall,
            duration_ms,
        )
        self._publish_log(
            "INFO",
            "INFERENCE_SUCCESS",
            device_code=window.device_code,
            window_end=format_utc(window.ended_at),
            result=prediction.result,
            score=prediction.p_fall,
            duration_ms=duration_ms,
            model_version=prediction.model_version,
        )

    def _drop_result(self, window: SensorWindow, result: str, reason: str) -> None:
        logger.warning("RESULT_DROPPED reason=%s", reason)
        self._publish_log(
            "WARNING",
            "RESULT_DROPPED",
            device_code=window.device_code,
            window_end=format_utc(window.ended_at),
            result=result,
            error_code=reason,
        )

    def _is_stale_result(self, window: SensorWindow) -> bool:
        if self.result_max_age_seconds is None:
            return False
        age = (datetime.now(UTC) - window.ended_at).total_seconds()
        return age > self.result_max_age_seconds

    def _poll_deliveries(self) -> None:
        """Workerから定期的に呼び、ACK済み・送達不明を確定する。待機はしない。"""
        self._report_delivery(self.delivery.poll(now_monotonic=monotonic()))

    def _report_delivery(self, updates) -> None:
        for update in updates:
            self._report_delivery_update(update)

    def _report_delivery_update(self, update: DeliveryUpdate) -> None:
        waited_ms = round(update.waited_seconds * 1000, 3)
        if update.state is DeliveryState.ACKED:
            # 成功ごとのMQTT転送はINFERENCE_SUCCESSで足りるため、stdoutだけに残す。
            logger.info("RESULT_ACKED waited_ms=%.1f", waited_ms)
            return
        # 送達不明は再Publishしない。QoS 1の再送はPahoに任せ、Webが重複を処理する。
        logger.error(
            "PUBLISH_ERROR state=%s error_code=%s waited_ms=%.1f",
            update.state,
            update.error_code,
            waited_ms,
        )
        self._publish_log(
            "ERROR",
            "PUBLISH_ERROR",
            device_code=update.event.device_code,
            window_end=format_utc(update.event.detected_at),
            result=update.event.result,
            event_id=update.event.event_id,
            delivery_state=str(update.state),
            error_code=update.error_code,
            duration_ms=waited_ms,
        )

    def _publish_log(self, level: str, event: str, **fields: object) -> None:
        """運用ログを別Topicへbest effortで送る。失敗しても結果送信を止めない。"""
        record: dict[str, object] = {
            "logged_at": format_utc(datetime.now(UTC)),
            "level": level,
            "event": event,
            "message": event,
            "server_run_id": self.server_run_id,
        }
        record.update(fields)
        self.connection.publish_operation_log(record)

>>>>>>> main
    def _ensure_current_batch(self, batch: SensorBatch) -> None:
        """呼出元がstate_lockを持つ。HTTP待機前後の受付条件を共通化する。"""
        if (
            self.stop_requested.is_set()
            or not self.connection.subscribed
            or batch.generation != self.connection.generation
            or self.receiver.discontinuity.is_set()
        ):
            raise InvalidSensorBatch("interrupted_batch")

    def _run(self) -> None:
        try:
            while not self.stop_requested.is_set():
                if self.device_manager is not None:
                    self.device_manager.expire()
                    self._update_device_snapshot()
                self._poll_deliveries()
                expired = self.buffer_manager.expire(now_monotonic=monotonic())
                if expired:
                    logger.info("SENSOR_BUFFER_EXPIRED count=%d", len(expired))
                # 同じlockで通知解除とQueue掃除を行い、新しい欠落通知を消さない。
                with self.connection.state_lock:
                    if self.receiver.discontinuity.is_set():
                        self._discard_queue(reason="continuity_reset")
                        self.receiver.discontinuity.clear()
                        self._reset_device(None, "continuity_reset")
                        logger.info("SENSOR_CONTINUITY_RESET")
                try:
                    envelope = self.receiver.queue.get(timeout=0.2)
                except Empty:
                    continue
                try:
                    with self.connection.state_lock:
                        generation = self.connection.generation
                    self.receiver.process(envelope, generation=generation)
                except InvalidSensorBatch as error:
                    with self.connection.state_lock:
                        self.rejected_batches += 1
                    logger.warning("SENSOR_BATCH_REJECTED reason=%s", error)
                finally:
                    self.receiver.queue.task_done()
        except Exception:
            # 想定外エラーを握り潰して生存扱いにしない。live/受信healthが503になる。
            logger.exception("SENSOR_WORKER_FAILED")
        finally:
            if self.device_manager is not None:
                self.device_manager.close()
