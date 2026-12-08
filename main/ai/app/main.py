"""唯一の ASGI 入口: main/ai を実行ルートにして app.main:app を指定する。"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.health import evaluate
from app.core.lifespan import lifespan

app = FastAPI(title="AI Server", lifespan=lifespan)


@app.get("/health/live")
async def live(request: Request) -> JSONResponse:
    """プロセスと入力Workerの生存・進捗。Broker切断だけではliveを落とさない。"""
    health = evaluate(getattr(request.app.state, "runtime", None))
    return JSONResponse(
        status_code=200 if health.live else 503,
        content={
            "status": "live" if health.live else "not_live",
            "worker_progress_age_seconds": health.details.get(
                "worker_progress_age_seconds"
            ),
        },
    )


@app.get("/health/ready")
async def ready(request: Request) -> JSONResponse:
    """結果を正しく配信できる全条件。未達の理由をreasonsで返す。"""
    runtime = getattr(request.app.state, "runtime", None)
    health = evaluate(runtime)
    return JSONResponse(
        status_code=200 if health.ready else 503,
        content={
            "status": "ready" if health.ready else "not_ready",
            "reasons": list(health.reasons),
            "model_loaded": runtime is not None,
            "model_version": runtime.inference.model_version if runtime else None,
            "model_compatibility_verified": bool(
                runtime and runtime.inference.compatibility_verified
            ),
            "result_publish": {
                "topic": "fall/{device_code}/events",
                "qos": 1,
                "retain": False,
            },
            **health.details,
        },
    )


@app.get("/health/input")
async def input_health(request: Request) -> JSONResponse:
    """接続・購読・Workerの状態を表示。生データや接続資格情報は返さない。"""
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None or not runtime.started:
        return JSONResponse(status_code=503, content={"status": "stopped"})
    state = runtime.pipeline.snapshot()
    if runtime.log_forwarder is not None:
        state["log_forwarding"] = runtime.log_forwarder.counts()
    ready = state["connected"] and state["subscribed"] and state["worker_alive"]
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "receiving" if ready else "not_receiving", **state},
    )
