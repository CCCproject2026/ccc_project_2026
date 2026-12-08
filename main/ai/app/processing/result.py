"""推論結果の生成、MQTTで送るJSONへの変換、送達状態の追跡。"""

import json
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from threading import Lock
from typing import Protocol
from uuid import uuid4

from app.processing.buffer import SensorWindow


def format_utc(value: datetime) -> str:
    """API契約に合わせ、UTCのISO 8601（ミリ秒）へそろえる。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime_timezone")
    return (
        value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


@dataclass(frozen=True, slots=True)
class ResultEvent:
    """1つのWindowに対する判定結果。再送しても同じevent_idを使う。"""

    event_id: str
    device_code: str
    result: str
    detected_at: datetime
    model_version: str
    score: float
    generation: int

    def payload(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "device_code": self.device_code,
            "result": self.result,
            "detected_at": format_utc(self.detected_at),
            "model_version": self.model_version,
            # Webは現在この項目を無視する。誤検知の調査用として追加する。
            "score": self.score,
        }

    def encode(self) -> bytes:
        return json.dumps(
            self.payload(), separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")


def create_result_event(
    window: SensorWindow,
    *,
    result: str,
    model_version: str,
    score: float,
    event_id: str | None = None,
) -> ResultEvent:
    """検証済みWindowと推論結果から、送信用の不変イベントを作る。"""
    if result not in ("fall", "normal"):
        raise ValueError("result")
    if not 0.0 <= score <= 1.0:
        raise ValueError("score")
    if not model_version or len(model_version) > 64:
        raise ValueError("model_version")
    return ResultEvent(
        event_id=event_id or str(uuid4()),
        device_code=window.device_code,
        result=result,
        detected_at=window.ended_at,
        model_version=model_version,
        score=score,
        generation=window.generation,
    )


class DeliveryState(StrEnum):
    """設計05 §2の結果送達状態。QoS 1のACKEDはBroker受領で、Web受信ではない。"""

    ACCEPTED_BY_CLIENT = "ACCEPTED_BY_CLIENT"
    ACKED = "ACKED"
    FAILED = "FAILED"
    DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"


class DeliveryHandle(Protocol):
    """送信clientが返す完了確認用の参照（PahoのMQTTMessageInfo等）。"""

    def is_published(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class PublishAttempt:
    """publish()呼出し直後の分類。ACCEPTED_BY_CLIENTの場合だけhandleを持つ。"""

    state: DeliveryState
    handle: DeliveryHandle | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryUpdate:
    event: ResultEvent
    state: DeliveryState
    waited_seconds: float
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _PendingDelivery:
    event: ResultEvent
    handle: DeliveryHandle
    accepted_monotonic: float


class ResultDeliveryTracker:
    """client受付済み結果のACKを、有限件数・有限時間だけ追跡する。

    状態の更新は単一Workerだけが行う。snapshotはHTTP側から読むためlockで守る。
    ACK待ち超過は「未送達確定」ではなく送達不明とし、アプリ側で再Publishしない。
    """

    def __init__(self, *, ack_timeout_seconds: float, capacity: int) -> None:
        if ack_timeout_seconds <= 0:
            raise ValueError("ack_timeout_seconds")
        if capacity <= 0:
            raise ValueError("capacity")
        self.ack_timeout_seconds = ack_timeout_seconds
        self.capacity = capacity
        self._pending: deque[_PendingDelivery] = deque()
        self._lock = Lock()
        self._counts = {state: 0 for state in DeliveryState}

    def record(
        self, event: ResultEvent, attempt: PublishAttempt, *, now_monotonic: float
    ) -> list[DeliveryUpdate]:
        """publish()の結果を登録し、即時に確定した状態の変化を返す。"""
        updates: list[DeliveryUpdate] = []
        with self._lock:
            self._counts[attempt.state] += 1
            if attempt.state is not DeliveryState.ACCEPTED_BY_CLIENT:
                return [DeliveryUpdate(event, attempt.state, 0.0, attempt.error_code)]
            if attempt.handle is None:
                raise ValueError("delivery_handle")
            self._pending.append(_PendingDelivery(event, attempt.handle, now_monotonic))
            # Pahoの送信Queueも有限だが、追跡側も独立に上限を持つ。
            while len(self._pending) > self.capacity:
                oldest = self._pending.popleft()
                updates.append(
                    self._finish(
                        oldest,
                        DeliveryState.DELIVERY_UNKNOWN,
                        now_monotonic,
                        "tracking_capacity",
                    )
                )
        return updates

    def poll(self, *, now_monotonic: float) -> list[DeliveryUpdate]:
        """ACK済み・待機期限超過の結果を追跡対象から外して返す。"""
        updates: list[DeliveryUpdate] = []
        with self._lock:
            remaining: deque[_PendingDelivery] = deque()
            for pending in self._pending:
                try:
                    published = pending.handle.is_published()
                except (RuntimeError, ValueError):
                    # client側で送信不能になった。再送の有無は分からない。
                    updates.append(
                        self._finish(
                            pending,
                            DeliveryState.DELIVERY_UNKNOWN,
                            now_monotonic,
                            "client_error",
                        )
                    )
                    continue
                waited = now_monotonic - pending.accepted_monotonic
                if published:
                    updates.append(
                        self._finish(pending, DeliveryState.ACKED, now_monotonic)
                    )
                elif waited >= self.ack_timeout_seconds:
                    updates.append(
                        self._finish(
                            pending,
                            DeliveryState.DELIVERY_UNKNOWN,
                            now_monotonic,
                            "ack_timeout",
                        )
                    )
                else:
                    remaining.append(pending)
            self._pending = remaining
        return updates

    def abandon(self, *, now_monotonic: float) -> list[DeliveryUpdate]:
        """終了時用。ACK未確認の結果をすべて送達不明として確定する。"""
        with self._lock:
            updates = [
                self._finish(
                    pending, DeliveryState.DELIVERY_UNKNOWN, now_monotonic, "shutdown"
                )
                for pending in self._pending
            ]
            self._pending.clear()
        return updates

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "pending": len(self._pending),
                "accepted_by_client": self._counts[DeliveryState.ACCEPTED_BY_CLIENT],
                "acked": self._counts[DeliveryState.ACKED],
                "failed": self._counts[DeliveryState.FAILED],
                "delivery_unknown": self._counts[DeliveryState.DELIVERY_UNKNOWN],
                "ack_timeout_seconds": self.ack_timeout_seconds,
            }

    def _finish(
        self,
        pending: _PendingDelivery,
        state: DeliveryState,
        now_monotonic: float,
        error_code: str | None = None,
    ) -> DeliveryUpdate:
        """呼出元が_lockを持つ。終端状態の件数を数える。"""
        self._counts[state] += 1
        return DeliveryUpdate(
            pending.event,
            state,
            max(0.0, now_monotonic - pending.accepted_monotonic),
            error_code,
        )
