"""live / ready / 致命障害の判定（設計01 §5、04 §5、06 §1）。

HTTP health と監視タスクが同じ判定を使うよう、ここに集約する。
- live: プロセスと入力Workerが生きて進んでいるか（Broker切断だけでは落とさない）。
- ready: 結果を正しく配信できる全条件がそろっているか。未達理由を reasons で返す。
- fatal: プロセス終了・運用側再起動に委ねる障害。readinessの503だけでは終了しない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING

from app.core.config import Settings

if TYPE_CHECKING:
    from app.core.lifespan import Runtime


@dataclass(frozen=True, slots=True)
class Health:
    live: bool
    ready: bool
    reasons: tuple[str, ...]
    fatal_reason: str | None
    details: dict[str, object] = field(default_factory=dict)


def evaluate(runtime: Runtime | None, now_monotonic: float | None = None) -> Health:
    if runtime is None:
        return Health(False, False, ("starting",), None)
    now = monotonic() if now_monotonic is None else now_monotonic
    pipeline = runtime.pipeline
    state = pipeline.snapshot()
    device = state["device_api"]
    progress_age = pipeline.progress_age(now)

    fatal_reason = None
    if runtime.started:
        # 判定順は原因の分かりやすさ順。最初の1つだけを終了理由にする。
        if not state["worker_alive"]:
            fatal_reason = "worker_dead"
        elif progress_age > Settings.WORKER_PROGRESS_TIMEOUT_SECONDS:
            fatal_reason = "worker_stalled"
        elif pipeline.model_failure is not None:
            fatal_reason = "model_failure"

    reasons: list[str] = []
    if not runtime.started:
        reasons.append("stopping" if runtime.stopping else "starting")
    if fatal_reason is not None:
        reasons.append(fatal_reason)
    if not runtime.inference.compatibility_verified:
        # known_io未照合。構造smoke testの成功だけではReadyにしない（設計04 §3）。
        reasons.append("model_compatibility_not_verified")
    if not state["connected"]:
        reasons.append("mqtt_not_connected")
    elif not state["subscribed"]:
        reasons.append("mqtt_not_subscribed")
    if device.get("authentication_stopped"):
        reasons.append("device_api_authentication_stopped")
    elif device.get("degraded"):
        reasons.append("device_api_degraded")

    live = (
        runtime.started
        and state["worker_alive"]
        and progress_age <= Settings.WORKER_PROGRESS_TIMEOUT_SECONDS
    )
    return Health(
        live=live,
        ready=not reasons,
        reasons=tuple(reasons),
        fatal_reason=fatal_reason,
        details={
            "worker_alive": state["worker_alive"],
            "worker_progress_age_seconds": round(progress_age, 3),
            "model_failure": pipeline.model_failure,
            "connected": state["connected"],
            "subscribed": state["subscribed"],
            "device_api": device,
        },
    )
