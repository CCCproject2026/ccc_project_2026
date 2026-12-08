"""運用ログ設定（設計06 §2、AI-16）。

標準loggingの出力を1行1JSONへそろえ、安全な属性だけをstdoutへ出す。
アプリのログは `"EVENT key=value ..."` 形式で書き、keyは SAFE_FIELDS のものだけ残す。
例外はクラス名だけを出し、例外文字列・tracebackは出さない（payloadやURLを含み得るため）。
反復するWARNING以上は、event/理由コードごとに初回＋60秒単位の件数へ集約する。

運用ログMQTTへの転送は現在 pipeline._publish_log が担う（AI-16の後続作業で統合する）。
ログのDB保存は外部Log Workerに委ねる。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic, time
from typing import TextIO
from uuid import uuid4

# 出力してよいkey。秘密・生payload・Elder情報を表すkeyを追加しないこと。
SAFE_FIELDS = frozenset(
    {
        "batches",
        "buffers",
        "configuration_required",
        "count",
        "delivery_state",
        "device_code",
        "duration_ms",
        "error_code",
        "event_id",
        "mode",
        "model_version",
        "qos",
        "rc",
        "reason",
        "result",
        "retry",
        "samples",
        "scope",
        "score",
        "stage",
        "state",
        "topic",
        "waited_ms",
        "window_end",
    }
)
MAX_VALUE_LENGTH = 64
AGGREGATION_WINDOW_SECONDS = 60.0
MAX_AGGREGATION_KEYS = 64

_EVENT = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
_FIELD = re.compile(r"([a-z_]{1,32})=(\S{1,256})")
_HANDLER_MARK = "_ai_server_handler"
# event形式で解釈するのはアプリ自身のloggerだけ。
APP_LOGGER_PREFIX = "app."


def parse_record(record: logging.LogRecord) -> tuple[str, dict[str, str]]:
    """メッセージからeventと安全なfieldだけを取り出す。"""
    head, _, rest = record.getMessage().partition(" ")
    if not record.name.startswith(APP_LOGGER_PREFIX) or not _EVENT.fullmatch(head):
        # 外部ライブラリ等の自由文（URLを含み得る）は本文を出さず、発生元だけを残す。
        return "LIBRARY_LOG", {}
    fields = {
        key: value
        for key, value in _FIELD.findall(rest)
        if key in SAFE_FIELDS and len(value) <= MAX_VALUE_LENGTH
    }
    return head, fields


class JsonFormatter(logging.Formatter):
    def __init__(self, server_run_id: str) -> None:
        super().__init__()
        self.server_run_id = server_run_id

    def format(self, record: logging.LogRecord) -> str:
        event, fields = parse_record(record)
        payload: dict[str, object] = {
            "logged_at": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "event": event,
            "message": event,
            "server_run_id": self.server_run_id,
            "logger": record.name,
        }
        payload.update(fields)
        aggregated = getattr(record, "aggregated_count", None)
        if aggregated is not None:
            payload["count"] = aggregated
            payload["aggregated"] = True
        if record.exc_info and record.exc_info[0] is not None:
            payload["error_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


@dataclass(slots=True)
class _Window:
    started: float
    suppressed: int
    sample: logging.LogRecord


class AggregatingStreamHandler(logging.StreamHandler):
    """WARNING以上の反復ログを初回＋窓ごとの件数へまとめるstdout handler。

    集約状態はkey数に上限を持つ。emitはHandlerのlock内で呼ばれるため
    Worker・MQTT・HTTPの各スレッドから呼ばれても状態は壊れない。
    窓の締めは次のログ出力時と close 時に行う（専用タイマーは持たない）。
    """

    def __init__(
        self,
        stream: TextIO,
        *,
        window_seconds: float = AGGREGATION_WINDOW_SECONDS,
        max_keys: int = MAX_AGGREGATION_KEYS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        super().__init__(stream)
        if window_seconds <= 0 or max_keys <= 0:
            raise ValueError("aggregation_limits")
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.clock = clock
        self._windows: dict[tuple[str, str], _Window] = {}

    def emit(self, record: logging.LogRecord) -> None:
        now = self.clock()
        self._flush_expired(now)
        if record.levelno < logging.WARNING:
            super().emit(record)
            return
        key = self._key(record)
        window = self._windows.get(key)
        if window is not None:
            window.suppressed += 1
            return
        self._windows[key] = _Window(now, 0, record)
        super().emit(record)

    def close(self) -> None:
        # 終了時に未出力の件数を残す。
        self.acquire()
        try:
            self._flush_expired(None)
        finally:
            self.release()
        super().close()

    def _key(self, record: logging.LogRecord) -> tuple[str, str]:
        event, fields = parse_record(record)
        code = fields.get("reason") or fields.get("error_code") or ""
        key = (event, code)
        if key not in self._windows and len(self._windows) >= self.max_keys:
            # 不正なcodeが大量に来ても状態を増やさない。
            return ("AGGREGATION_OVERFLOW", "")
        return key

    def _flush_expired(self, now: float | None) -> None:
        for key, window in list(self._windows.items()):
            if now is not None and now - window.started < self.window_seconds:
                continue
            del self._windows[key]
            if window.suppressed:
                summary = logging.makeLogRecord(window.sample.__dict__)
                summary.created = time()
                summary.aggregated_count = window.suppressed
                super().emit(summary)


def setup_logging(*, stream: TextIO | None = None, level: int = logging.INFO) -> str:
    """rootへJSON handlerを1つだけ設定し、このプロセスのserver_run_idを返す。"""
    server_run_id = str(uuid4())
    handler = AggregatingStreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(server_run_id))
    setattr(handler, _HANDLER_MARK, True)
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARK, False):
            root.removeHandler(existing)
            existing.close()
    root.addHandler(handler)
    root.setLevel(level)
    # リクエストURLを毎回INFOで出すライブラリは抑える。
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return server_run_id
