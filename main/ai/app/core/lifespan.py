"""起動時に依存を組み立て、終了時に所有リソースを解放する。"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI

from app.core.config import Settings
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


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # モデルロード失敗もstdoutへ残すため、最初に設定する。
    server_run_id = setup_logging()
    settings = Settings.from_env()
    # 設計04: MQTT受付より前に一度ロードする。失敗時は起動を中止する。
    try:
        inference = await asyncio.to_thread(InferenceEngine.load, settings)
    except Exception:
        logger.exception("MODEL_LOAD_FAILED")
        raise
    logger.info("MODEL_LOADED model_version=%s", inference.model_version)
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
    try:
        install_log_forwarder(runtime.log_forwarder)
        runtime.pipeline.start()
        runtime.started = True
        yield
    finally:
        runtime.started = False
        # MQTT切断前に残りのログ転送を短時間だけ待つ。thread joinでイベントループを止めない。
        await asyncio.to_thread(
            remove_log_forwarder,
            runtime.log_forwarder,
            FORWARD_CLOSE_TIMEOUT_SECONDS,
        )
        await asyncio.to_thread(runtime.pipeline.stop)
