"""運用ログ設定（設計06 §2、AI-16）。

標準loggingの出力を1行1JSONへそろえ、安全な属性だけをstdoutへ出す。
アプリのログは `"EVENT key=value ..."` 形式で書き、keyは SAFE_FIELDS のものだけ残す。
例外はクラス名だけを出し、例外文字列・tracebackは出さない（payloadやURLを含み得るため）。
反復するWARNING以上は、event/理由コードごとに初回＋60秒単位の件数へ集約する。

必要なeventは MqttLogForwarder が運用ログMQTTへbest effortで転送する。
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
from math import isfinite
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread, local
from time import monotonic, sleep, time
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
# 運用ログMQTTへ送るevent。Log Workerとの契約（[TBD]）が決まるまで従来の4種を維持する。
FORWARDED_EVENTS = frozenset(
    {"INFERENCE_SUCCESS", "INFERENCE_ERROR", "PUBLISH_ERROR", "RESULT_DROPPED"}
)
FORWARD_QUEUE_CAPACITY = 100
FORWARD_CLOSE_TIMEOUT_SECONDS = 0.5

logger = logging.getLogger(__name__)
_forwarding = local()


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


def _safe_extra(value: object) -> bool:
    if value is None or isinstance(value, bool | int):
        return True
    if isinstance(value, float):
        return isfinite(value)
    return isinstance(value, str) and len(value) <= MAX_VALUE_LENGTH


def build_payload(record: logging.LogRecord, server_run_id: str) -> dict[str, object]:
    """stdoutとMQTT運用ログで共通の構造化レコードを作る。"""
    event, fields = parse_record(record)
    payload: dict[str, object] = {
        "logged_at": datetime.fromtimestamp(record.created, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "level": record.levelname,
        "event": event,
        "message": event,
        "server_run_id": server_run_id,
        "logger": record.name,
    }
    payload.update(fields)
    # extra={"fields": {...}} は型を保って出す。keyと値は同じallowlistで検査する。
    extra = getattr(record, "fields", None)
    if event != "LIBRARY_LOG" and isinstance(extra, dict):
        payload.update(
            {k: v for k, v in extra.items() if k in SAFE_FIELDS and _safe_extra(v)}
        )
    aggregated = getattr(record, "aggregated_count", None)
    if aggregated is not None:
        payload["count"] = aggregated
        payload["aggregated"] = True
    if record.exc_info and record.exc_info[0] is not None:
        payload["error_type"] = record.exc_info[0].__name__
    return payload


class JsonFormatter(logging.Formatter):
    def __init__(self, server_run_id: str) -> None:
        super().__init__()
        self.server_run_id = server_run_id

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            build_payload(record, self.server_run_id),
            ensure_ascii=False,
            separators=(",", ":"),
        )


@dataclass(slots=True)
class _Window:
    started: float
    suppressed: int
    sample: logging.LogRecord


class RepeatAggregator:
    """WARNING以上の反復を (event, 理由コード) ごとに初回＋窓ごとの件数へまとめる。

    状態はkey数に上限を持ち、自身のlockで守る。窓の締めは次の入力時とdrain時に行い、
    専用タイマーは持たない。ログが止まると件数の出力も次の入力まで遅れる。
    """

    def __init__(
        self,
        *,
        window_seconds: float = AGGREGATION_WINDOW_SECONDS,
        max_keys: int = MAX_AGGREGATION_KEYS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if window_seconds <= 0 or max_keys <= 0:
            raise ValueError("aggregation_limits")
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.clock = clock
        self._windows: dict[tuple[str, str], _Window] = {}
        self._lock = Lock()

    def admit(self, record: logging.LogRecord) -> list[logging.LogRecord]:
        """出力すべきレコード（締めた窓の件数＋このレコード）を順に返す。"""
        with self._lock:
            now = self.clock()
            out = self._flush(now)
            if record.levelno < logging.WARNING:
                out.append(record)
                return out
            key = self._key(record)
            window = self._windows.get(key)
            if window is not None:
                window.suppressed += 1
                return out
            self._windows[key] = _Window(now, 0, record)
            out.append(record)
            return out

    def drain(self) -> list[logging.LogRecord]:
        """終了時用。全窓を締め、未出力の件数を返す。"""
        with self._lock:
            return self._flush(None)

    @staticmethod
    def _code(record: logging.LogRecord) -> tuple[str, str]:
        """集約に使う理由コードと、その元のkey名（reason / error_code）。"""
        _, fields = parse_record(record)
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            fields = {**{k: str(v) for k, v in extra.items()}, **fields}
        for name in ("reason", "error_code"):
            if fields.get(name):
                return name, fields[name][:MAX_VALUE_LENGTH]
        return "reason", ""

    def _key(self, record: logging.LogRecord) -> tuple[str, str]:
        event, _ = parse_record(record)
        key = (event, self._code(record)[1])
        if key not in self._windows and len(self._windows) >= self.max_keys:
            # 不正なcodeが大量に来ても状態を増やさない。
            return ("AGGREGATION_OVERFLOW", "")
        return key

    def _flush(self, now: float | None) -> list[logging.LogRecord]:
        out = []
        for key, window in list(self._windows.items()):
            if now is not None and now - window.started < self.window_seconds:
                continue
            del self._windows[key]
            if window.suppressed:
                out.append(self._summary(key, window))
        return out

    @staticmethod
    def _summary(key: tuple[str, str], window: _Window) -> logging.LogRecord:
        """件数行を作る。最初の1件のevent_id・device_code等は引き継がない。

        引き継ぐと「そのevent_idでN件」と誤読されるため、集約key（event・理由）と
        件数だけを残す。AGGREGATION_OVERFLOWは元eventを区別できないのでそのまま出す。
        """
        event, code = key
        summary = logging.makeLogRecord(
            {
                "name": window.sample.name,
                "levelno": window.sample.levelno,
                "levelname": window.sample.levelname,
                "msg": event,
                "args": None,
                "created": time(),
            }
        )
        if code:
            summary.fields = {RepeatAggregator._code(window.sample)[0]: code}
        summary.aggregated_count = window.suppressed
        return summary


class AggregatingStreamHandler(logging.StreamHandler):
    """反復集約付きのstdout handler。"""

    def __init__(self, stream: TextIO, **aggregation) -> None:
        super().__init__(stream)
        self.aggregator = RepeatAggregator(**aggregation)

    def emit(self, record: logging.LogRecord) -> None:
        for item in self.aggregator.admit(record):
            super().emit(item)

    def close(self) -> None:
        # 終了時に未出力の件数を残す。
        self.acquire()
        try:
            for item in self.aggregator.drain():
                super().emit(item)
        finally:
            self.release()
        super().close()


class MqttLogForwarder(logging.Handler):
    """運用ログMQTTへのbest effort転送（設計06 §2、05 §2）。

    ログを出したスレッドでは有限Queueへ非ブロッキングで入れるだけにする。
    MqttConnectionはstate_lockを持ったままログを出す箇所があるため、ここで直接
    publishすると自己デッドロックやlock順序の逆転が起き得る。送信は専用スレッドが行う。
    - 転送対象は FORWARDED_EVENTS のみ。転送中に出たログ（送信失敗等）は転送しない。
    - can_forward() が偽（結果送信の未ACKが多い等）の間は転送せず破棄し、結果送信を優先する。
    - Queue満杯・送信不可は件数だけ数える。stdoutには元のログが残る。
    """

    def __init__(
        self,
        *,
        publish: Callable[[dict[str, object]], bool],
        can_forward: Callable[[], bool],
        server_run_id: str,
        capacity: int = FORWARD_QUEUE_CAPACITY,
        aggregator: RepeatAggregator | None = None,
    ) -> None:
        super().__init__(level=logging.INFO)
        if capacity <= 0:
            raise ValueError("capacity")
        self.publish = publish
        self.can_forward = can_forward
        self.server_run_id = server_run_id
        self.aggregator = aggregator or RepeatAggregator()
        self._queue: Queue[dict[str, object]] = Queue(maxsize=capacity)
        self._stop = Event()
        self._counts_lock = Lock()
        self._counts = {"forwarded": 0, "dropped": 0, "failed": 0}
        self._thread = Thread(target=self._run, name="log-forwarder", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def counts(self) -> dict[str, int]:
        with self._counts_lock:
            return self._counts.copy()

    def handle(self, record: logging.LogRecord) -> bool:
        # Handler標準のhandleはlockを取ってからemitする。ここではlockを取らず、
        # 判定と非ブロッキング投入だけを行う（呼出元がどのlockを持っていても安全）。
        if getattr(_forwarding, "active", False) or record.levelno < self.level:
            return False
        if parse_record(record)[0] not in FORWARDED_EVENTS:
            return False
        for item in self.aggregator.admit(record):
            self._enqueue(build_payload(item, self.server_run_id))
        return True

    def emit(self, record: logging.LogRecord) -> None:
        self.handle(record)

    def close(self, timeout: float = FORWARD_CLOSE_TIMEOUT_SECONDS) -> None:
        """未出力の件数を入れ、送信スレッドを上限付きで止める。"""
        for item in self.aggregator.drain():
            self._enqueue(build_payload(item, self.server_run_id))
        deadline = monotonic() + max(0.0, timeout)
        while not self._queue.empty() and monotonic() < deadline:
            sleep(0.01)
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, deadline - monotonic()))
        # 期限内に送れなかった分は破棄件数に含め、黙って失わない。
        while True:
            try:
                self._queue.get_nowait()
            except Empty:
                break
            self._queue.task_done()
            self._count("dropped")
        super().close()

    def _enqueue(self, payload: dict[str, object]) -> None:
        try:
            self._queue.put_nowait(payload)
        except Full:
            self._count("dropped")

    def _count(self, name: str) -> None:
        with self._counts_lock:
            self._counts[name] += 1

    def _run(self) -> None:
        _forwarding.active = True  # このスレッドで出たログは転送しない（再帰防止）
        while not self._stop.is_set():
            try:
                payload = self._queue.get(timeout=0.2)
            except Empty:
                continue
            try:
                if not self.can_forward():
                    self._count("dropped")
                elif self.publish(payload):
                    self._count("forwarded")
                else:
                    self._count("failed")
            except Exception:
                # 転送失敗をさらにログ転送しない。stdoutへ理由コードだけ残す。
                self._count("failed")
                logger.warning("LOG_FORWARD_FAILED reason=exception")
            finally:
                self._queue.task_done()


def install_log_forwarder(forwarder: MqttLogForwarder) -> None:
    """rootへ転送handlerを追加し、送信スレッドを開始する。"""
    forwarder.start()
    logging.getLogger().addHandler(forwarder)


def remove_log_forwarder(forwarder: MqttLogForwarder, timeout: float) -> None:
    logging.getLogger().removeHandler(forwarder)
    forwarder.close(timeout=timeout)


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
