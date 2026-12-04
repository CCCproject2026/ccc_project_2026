"""推論結果の生成と、MQTTで送るJSONへの変換。"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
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
