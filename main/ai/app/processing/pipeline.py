"""受信Queueを処理する単一Worker。入力検証、Window生成、推論、結果送信を担当する。"""

import logging
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from queue import Empty
from threading import Event, Thread
from time import monotonic, sleep

from app.application.sensor_input import SensorInputService
from app.core.config import Settings
from app.domain.sensor import InvalidSensorBatch, SensorBatch
from app.integrations.device import DeviceApiClient, DeviceManager
from app.integrations.mqtt_client import (
    MAX_INFLIGHT_MESSAGES,
    MAX_QUEUED_MESSAGES,
    MqttConnection,
    MqttSensorInput,
)
from app.processing.buffer import (
    AppendOutcome,
    BufferCapacityError,
    BufferManager,
    ContinuityPolicy,
    SensorWindow,
)
from app.processing.inference import InferenceEngine, ModelFailure
from app.processing.result import (
    DeliveryState,
    DeliveryUpdate,
    ResultDeliveryTracker,
    create_result_event,
    format_utc,
)

logger = logging.getLogger(__name__)


def _fields(**values: object) -> dict[str, dict[str, object]]:
    """logging extra用。stdoutとMQTT運用ログの両方へ型を保って渡す。"""
    return {"fields": values}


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
    def __init__(self, settings: Settings, inference: InferenceEngine) -> None:
        self.stop_requested = Event()
        self.accepted_batches = 0
        self.accepted_samples = 0
        self.rejected_batches = 0
        # published_resultsはPahoが受け付けた件数（ACKED件数ではない）。
        self.published_results = 0
        self.publish_failures = 0
        self.stale_results = 0
        # Bufferの連続性検査で通常受理にならなかった点の理由別累計。時計異常・欠落を運用で検知するため。
        self.sample_outcomes = {
            outcome.value: 0
            for outcome in AppendOutcome
            if outcome is not AppendOutcome.ACCEPTED
        }
        self.inference_errors = 0
        # 障害監視用。Workerが最後に進んだ時刻と、モデル障害の連続回数。
        self.last_progress_monotonic = monotonic()
        self.consecutive_model_failures = 0
        self.model_failure: str | None = None
        self.last_result_published_at: datetime | None = None
        self.inference = inference
        # 送信直前の鮮度上限。未合意のため、Bufferの古さ上限が設定された場合だけ使う。
        self.result_max_age_seconds = settings.buffer_max_sample_age_seconds
        self.delivery = ResultDeliveryTracker(
            ack_timeout_seconds=Settings.RESULT_ACK_TIMEOUT_SECONDS,
            capacity=MAX_QUEUED_MESSAGES,
        )
        # Bufferの状態もWorkerだけが変更する。
        # 時刻境界は未合意のため、明示設定された場合だけ有効化する。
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
        self.shutdown(deadline=monotonic() + Settings.SHUTDOWN_TIMEOUT_SECONDS)

    def shutdown(
        self,
        *,
        deadline: float,
        before_disconnect: Callable[[float], None] | None = None,
    ) -> None:
        """設計01 §5の順に、全体をdeadlineまでの上限付きで止める。

        新着受付停止 → Worker終了 → 結果のACK待ち → (ログ転送終了) → MQTT切断。
        未ACKの結果は送達不明として件数を残す。永続outboxはない。
        """
        logger.info("SERVER_STOPPING")
        self.connection.stop_accepting()
        self.stop_requested.set()
        reserve = WORKER_SHUTDOWN_RESERVE_SECONDS
        if self.worker.ident is not None:
            self.worker.join(timeout=max(0.0, deadline - monotonic() - 2 * reserve))
        worker_stopped = not self.worker.is_alive()
        if not worker_stopped:
            logger.error("SENSOR_WORKER_STOP_TIMEOUT")
        undelivered_count = None
        try:
            # 逆順に登録し、ACK確認やログ転送の終了に失敗してもMQTTを停止する。
            with ExitStack() as cleanup:
                cleanup.callback(
                    lambda: self.connection.stop(
                        timeout=max(0.0, deadline - monotonic())
                    )
                )
                if before_disconnect is not None:
                    cleanup.callback(
                        lambda: before_disconnect(
                            max(0.0, deadline - monotonic() - reserve)
                        )
                    )
                undelivered_count = self._finish_deliveries(deadline - 2 * reserve)
        finally:
            with self.connection.state_lock:
                self._discard_queue(reason="shutdown")
            logger.info(
                "SERVER_STOPPED",
                extra=_fields(
                    count=undelivered_count,
                    state="worker_stopped" if worker_stopped else "worker_timeout",
                ),
            )
        if not worker_stopped:
            raise RuntimeError("sensor input worker did not stop")

    def _finish_deliveries(self, deadline: float) -> int:
        while self.delivery.pending_count() and monotonic() < deadline:
            self._poll_deliveries()
            if self.delivery.pending_count():
                sleep(min(0.05, max(0.0, deadline - monotonic())))
        self._poll_deliveries()
        undelivered = self.delivery.abandon(now_monotonic=monotonic())
        if undelivered:
            logger.warning(
                "RESULT_UNDELIVERED_AT_SHUTDOWN",
                extra=_fields(count=len(undelivered)),
            )
        return len(undelivered)

    def progress_age(self, now_monotonic: float) -> float:
        """Workerが最後に進んでからの秒数。監視スレッド・HTTPから読む。"""
        return max(0.0, now_monotonic - self.last_progress_monotonic)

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
                "sample_outcomes": self.sample_outcomes.copy(),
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
        outcomes: dict[str, int] = {}
        # Device API待機の後に取得する。待機中に古くなった点はここで落ちる（鮮度再検査）。
        now_utc = datetime.now(UTC)
        try:
            for sample in batch.samples:
                result = self.buffer_manager.append(
                    sample,
                    generation=batch.generation,
                    now_monotonic=monotonic(),
                    now_utc=now_utc,
                )
                if result.outcome is not AppendOutcome.ACCEPTED:
                    outcomes[result.outcome.value] = (
                        outcomes.get(result.outcome.value, 0) + 1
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
            for reason, count in outcomes.items():
                self.sample_outcomes[reason] += count
        for reason, count in outcomes.items():
            # 1バッチ1行に集約する。反復はlogging側でさらに60秒単位に集約される。
            logger.warning(
                "SENSOR_CONTINUITY_ANOMALY",
                extra=_fields(
                    device_code=batch.device_code, reason=reason, count=count
                ),
            )
        for window in windows:
            logger.info("SENSOR_WINDOW_GENERATED samples=%d", len(window.values))
            self._process_window(window)
            self.last_progress_monotonic = monotonic()
        logger.info("SENSOR_BATCH_ACCEPTED samples=%d", len(batch.samples))

    def _process_window(self, window: SensorWindow) -> None:
        """1つのWindowを推論して結果をMQTTへ送る。運用ログ転送はlogging側が行う。"""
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
            code = (
                error.code if isinstance(error, ModelFailure) else type(error).__name__
            )
            with self.connection.state_lock:
                self.inference_errors += 1
            logger.error(
                "INFERENCE_ERROR",
                extra=_fields(
                    device_code=window.device_code,
                    window_end=format_utc(window.ended_at),
                    error_code=code,
                ),
            )
            if isinstance(error, ModelFailure):
                self._record_model_failure(error)
            return
        self.consecutive_model_failures = 0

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
                "PUBLISH_ERROR",
                extra=_fields(
                    device_code=window.device_code,
                    window_end=format_utc(window.ended_at),
                    result=prediction.result,
                    event_id=event.event_id,
                    delivery_state=str(attempt.state),
                    error_code=attempt.error_code,
                ),
            )
            return
        # 受付時に返るのは、追跡上限から押し出された古い結果だけ。
        self._report_delivery(updates)

        with self.connection.state_lock:
            self.published_results += 1
            self.last_result_published_at = datetime.now(UTC)
        logger.info(
            "INFERENCE_SUCCESS",
            extra=_fields(
                device_code=window.device_code,
                window_end=format_utc(window.ended_at),
                result=prediction.result,
                score=prediction.p_fall,
                duration_ms=duration_ms,
                model_version=prediction.model_version,
            ),
        )

    def _record_model_failure(self, error: ModelFailure) -> None:
        """構造不一致は即時、その他は連続上限で致命扱い（設計06 §1）。同じWindowは再推論しない。"""
        self.consecutive_model_failures += 1
        if self.model_failure is not None:
            return
        if (
            error.structural
            or self.consecutive_model_failures >= Settings.MODEL_FAILURE_LIMIT
        ):
            # 監視側がこの値を見て非Ready化・プロセス終了する。
            self.model_failure = error.code
            logger.critical(
                "MODEL_FAILURE",
                extra=_fields(
                    error_code=error.code, count=self.consecutive_model_failures
                ),
            )

    def _drop_result(self, window: SensorWindow, result: str, reason: str) -> None:
        logger.warning(
            "RESULT_DROPPED",
            extra=_fields(
                device_code=window.device_code,
                window_end=format_utc(window.ended_at),
                result=result,
                error_code=reason,
            ),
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
            "PUBLISH_ERROR",
            extra=_fields(
                device_code=update.event.device_code,
                window_end=format_utc(update.event.detected_at),
                result=update.event.result,
                event_id=update.event.event_id,
                delivery_state=str(update.state),
                error_code=update.error_code,
                waited_ms=waited_ms,
            ),
        )

    def can_forward_logs(self) -> bool:
        """運用ログ転送の可否。結果の未ACKが詰まっている間はログを送らない。"""
        return self.delivery.pending_count() < MAX_INFLIGHT_MESSAGES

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
                # 待機中も0.2秒ごとに進む。10秒進まなければ監視側がhangと判断する。
                self.last_progress_monotonic = monotonic()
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
