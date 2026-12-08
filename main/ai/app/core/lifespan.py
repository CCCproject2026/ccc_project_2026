"""起動時に依存を組み立て、終了時に所有リソースを解放する（設計01 §5）。"""

import asyncio
import logging
import os
import signal
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from time import monotonic

from fastapi import FastAPI

from app.core.config import Settings
from app.core.health import evaluate
from app.core.logging_setup import (
    FORWARD_CLOSE_TIMEOUT_SECONDS,
    MqttLogForwarder,
    install_log_forwarder,
    remove_log_forwarder,
    setup_logging,
)
from app.processing.inference import InferenceEngine
from app.processing.pipeline import InputPipeline

logger = logging.getLogger(__name__)


@dataclass
class Runtime:
    settings: Settings
    pipeline: InputPipeline
    inference: InferenceEngine
    log_forwarder: MqttLogForwarder | None = None
    started: bool = False
    stopping: bool = False
    fatal_reason: str | None = None


def _load_and_check(settings: Settings) -> InferenceEngine:
    inference = InferenceEngine.load(settings)
    # 構造不一致（shape・dtype・非有限）はここで起動失敗にする。
    inference.smoke_test()
    return inference


def _hard_exit() -> None:
    # SIGTERM後も正常終了できない（Workerのnative処理が戻らない等）場合の最終手段。
    logging.shutdown()
    os._exit(1)


def _trigger_fatal(runtime: Runtime, reason: str) -> None:
    """プロセス終了を要求し、運用側の再起動に委ねる。readiness失敗だけでは呼ばない。"""
    if runtime.fatal_reason is not None:
        return
    runtime.fatal_reason = reason
    logger.critical("SERVER_FATAL", extra={"fields": {"reason": reason}})
    timer = threading.Timer(Settings.FATAL_EXIT_GRACE_SECONDS, _hard_exit)
    timer.daemon = True
    timer.start()
    # uvicornの通常終了経路（lifespan shutdown）で上限付き停止を行う。
    os.kill(os.getpid(), signal.SIGTERM)


async def _monitor(runtime: Runtime) -> None:
    """Ready遷移の記録と、致命障害の検知。HTTP healthと同じ判定を使う。"""
    was_ready: bool | None = None
    while True:
        await asyncio.sleep(Settings.HEALTH_CHECK_INTERVAL_SECONDS)
        try:
            health = evaluate(runtime)
        except Exception:
            # 判定の一時的な失敗で監視タスク自体が消え、致命障害を見逃すことを防ぐ。
            logger.exception("HEALTH_MONITOR_ERROR")
            continue
        if health.ready != was_ready:
            if health.ready:
                logger.info("SERVER_READY")
            elif was_ready is not None or health.reasons:
                logger.warning(
                    "SERVER_NOT_READY",
                    extra={
                        "fields": {
                            "reason": health.reasons[0] if health.reasons else None,
                            "count": len(health.reasons),
                        }
                    },
                )
            was_ready = health.ready
        if health.fatal_reason is not None:
            _trigger_fatal(runtime, health.fatal_reason)
            return


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # モデルロード失敗もstdoutへ残すため、最初に設定する。
    server_run_id = setup_logging()
    logger.info("SERVER_START")
    settings = Settings.from_env()
    # 設計04: MQTT受付より前に一度ロードし、構造smoke testまで通す。失敗時は起動中止。
    try:
        inference = await asyncio.to_thread(_load_and_check, settings)
    except Exception:
        logger.exception("MODEL_LOAD_FAILED")
        raise
    logger.info("MODEL_LOADED model_version=%s", inference.model_version)
    if not inference.compatibility_verified:
        logger.warning(
            "MODEL_COMPATIBILITY_NOT_VERIFIED reason=known_io_not_reproduced"
        )
    runtime = Runtime(
        settings=settings,
        pipeline=InputPipeline(settings, inference),
        inference=inference,
    )
    runtime.log_forwarder = MqttLogForwarder(
        publish=runtime.pipeline.connection.publish_operation_log,
        can_forward=runtime.pipeline.can_forward_logs,
        server_run_id=server_run_id,
    )
    app.state.runtime = runtime
    monitor: asyncio.Task | None = None
    try:
        install_log_forwarder(runtime.log_forwarder)
        runtime.pipeline.start()
        runtime.started = True
        monitor = asyncio.create_task(_monitor(runtime))
        yield
    finally:
        # 非Ready化を最初に行い、停止中のWorker終了を致命障害と誤検知しない。
        runtime.started = False
        runtime.stopping = True
        if monitor is not None:
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor
        deadline = monotonic() + Settings.SHUTDOWN_TIMEOUT_SECONDS

        def close_forwarder(remaining: float) -> None:
            remove_log_forwarder(
                runtime.log_forwarder,
                min(FORWARD_CLOSE_TIMEOUT_SECONDS, remaining),
            )

        try:
            # thread joinでASGIイベントループを止めない。
            await asyncio.to_thread(
                runtime.pipeline.shutdown,
                deadline=deadline,
                before_disconnect=close_forwarder,
            )
        finally:
            if runtime.fatal_reason is not None:
                # 運用側の再起動ポリシー（on-failure等）が働くよう非ゼロで終了する。
                _hard_exit()
