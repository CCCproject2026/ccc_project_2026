"""環境変数の検証。MQTT接続・モデル設定を管理する。"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from typing import ClassVar, TypeVar
from urllib.parse import urlsplit

Number = TypeVar("Number", int, float)


@dataclass(frozen=True)
class Settings:
    """起動時に検証する設定。MQTT既定値はローカル開発用。"""

    window_size: int = 100
    window_step: int = 50  # 開発用の候補値。本番の合意値ではない。
    sampling_rate: float = 50.0
    inference_threshold: float = 0.5
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 1883
    mqtt_client_id: str = "ccc-ai-input"
    mqtt_tls: bool = False
    mqtt_ca_file: str = ""
    mqtt_keepalive: int = 60
    mqtt_qos: int = 0
    mqtt_username: str = field(default="", repr=False)
    mqtt_password: str = field(default="", repr=False)
    device_api_url: str = field(default="", repr=False)
    device_api_token: str = field(default="", repr=False)
    model_path: str = ""
    scaler_path: str = ""
    model_version: str = ""
    offline_timeout_seconds: float | None = None
    buffer_min_gap_seconds: float | None = None
    buffer_max_gap_seconds: float | None = None
    buffer_max_sample_age_seconds: float | None = None
    buffer_max_future_skew_seconds: float | None = None

    QUEUE_CAPACITY: ClassVar[int] = 16
    SHUTDOWN_TIMEOUT_SECONDS: ClassVar[float] = 5.0
    # 設計05 §2のACK待ち推奨値（[TBD]、T16）。合意まで内部値として扱いenv化しない。
    RESULT_ACK_TIMEOUT_SECONDS: ClassVar[float] = 5.0
    # 設計06 §3の内部上限。性能試験の結果で調整し、外部合意値とは区別する。
    WORKER_PROGRESS_TIMEOUT_SECONDS: ClassVar[float] = 10.0
    MODEL_FAILURE_LIMIT: ClassVar[int] = 3
    HEALTH_CHECK_INTERVAL_SECONDS: ClassVar[float] = 1.0
    # 致命障害でSIGTERMを送った後、正常終了しない場合に強制終了するまでの猶予。
    FATAL_EXIT_GRACE_SECONDS: ClassVar[float] = 15.0

    def __post_init__(self) -> None:
        if self.device_api_url or self.device_api_token:
            url = urlsplit(self.device_api_url)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.path not in ("", "/")
                or url.query
                or url.fragment
                or any(char.isspace() for char in self.device_api_url)
            ):
                raise ValueError("DEVICE_API_URL: HTTPS originを指定してください")
            if url.port is not None and not 1 <= url.port <= 65535:
                raise ValueError("DEVICE_API_URL: portが不正です")
            if re.fullmatch(r"[A-Za-z0-9+/_=-]{32,}", self.device_api_token) is None:
                raise ValueError(
                    "DEVICE_API_TOKEN: 32文字以上の参照専用tokenが必要です"
                )
        if not self.mqtt_host.strip() or not self.mqtt_client_id.strip():
            raise ValueError("MQTT_HOST / MQTT_CLIENT_ID: 空にはできません")
        if self.mqtt_qos not in (0, 1) or not 1 <= self.mqtt_keepalive <= 65535:
            raise ValueError("MQTT_QOSは0/1、KEEPALIVEは1〜65535")
        if self.mqtt_password and not self.mqtt_username:
            raise ValueError("MQTT_PASSWORDにはMQTT_USERNAMEが必要です")
        if self.mqtt_ca_file and not self.mqtt_tls:
            raise ValueError("MQTT_CA_FILEにはMQTT_TLS=trueが必要です")
        if self.window_size != 100:
            raise ValueError("WINDOW_SIZE: 100 のみ対応しています")
        if self.window_step not in (50, self.window_size):
            raise ValueError("WINDOW_STEP: 50 または 100 を指定してください")
        if self.sampling_rate != 50.0:
            raise ValueError("SAMPLING_RATE: 50 のみ対応しています")
        if not isfinite(self.inference_threshold) or self.inference_threshold != 0.5:
            raise ValueError("INFERENCE_THRESHOLD: 0.5 のみ対応しています")
        if not 1 <= self.mqtt_port <= 65535:
            raise ValueError("MQTT_PORT: 1〜65535 を指定してください")
        for name, value in (
            ("OFFLINE_TIMEOUT_SECONDS", self.offline_timeout_seconds),
            ("BUFFER_MIN_GAP_SECONDS", self.buffer_min_gap_seconds),
            ("BUFFER_MAX_GAP_SECONDS", self.buffer_max_gap_seconds),
            ("BUFFER_MAX_SAMPLE_AGE_SECONDS", self.buffer_max_sample_age_seconds),
            ("BUFFER_MAX_FUTURE_SKEW_SECONDS", self.buffer_max_future_skew_seconds),
        ):
            if value is not None and (not isfinite(value) or value <= 0):
                raise ValueError(f"{name}: 正の秒数を指定してください")
        if (
            self.buffer_min_gap_seconds is not None
            and self.buffer_max_gap_seconds is not None
            and self.buffer_min_gap_seconds > self.buffer_max_gap_seconds
        ):
            raise ValueError(
                "BUFFER_MIN_GAP_SECONDS: BUFFER_MAX_GAP_SECONDS以下にしてください"
            )
        # 公称サンプル間隔を異常扱いする設定では毎点resetされWindowが出なくなる。
        nominal_interval = 1.0 / self.sampling_rate
        if (
            self.buffer_min_gap_seconds is not None
            and self.buffer_min_gap_seconds >= nominal_interval
        ):
            raise ValueError(
                "BUFFER_MIN_GAP_SECONDS: サンプル間隔(1/SAMPLING_RATE)未満にしてください"
            )
        if (
            self.buffer_max_gap_seconds is not None
            and self.buffer_max_gap_seconds <= nominal_interval
        ):
            raise ValueError(
                "BUFFER_MAX_GAP_SECONDS: サンプル間隔(1/SAMPLING_RATE)より大きくしてください"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """プロセス環境から取得する。.env の自動読込や設定値のログ出力はしない。"""
        source = os.environ if env is None else env

        def number(name: str, default: str, convert: type[Number]) -> Number:
            try:
                return convert(source.get(name, default))
            except (ValueError, TypeError):
                raise ValueError(f"{name}: 数値形式が不正です") from None

        tls = source.get("MQTT_TLS", "false").lower()
        if tls not in ("true", "false"):
            raise ValueError("MQTT_TLS: true / false を指定してください")

        def optional_number(name: str, convert: type[Number]) -> Number | None:
            value = source.get(name, "")
            if value == "":
                return None
            return number(name, value, convert)

        offline_timeout_seconds = optional_number("OFFLINE_TIMEOUT_SECONDS", float)

        return cls(
            window_size=number("WINDOW_SIZE", "100", int),
            window_step=number("WINDOW_STEP", "50", int),
            sampling_rate=number("SAMPLING_RATE", "50", float),
            inference_threshold=number("INFERENCE_THRESHOLD", "0.5", float),
            mqtt_host=source.get("MQTT_HOST", "127.0.0.1"),
            mqtt_port=number("MQTT_PORT", "1883", int),
            mqtt_client_id=source.get("MQTT_CLIENT_ID", "ccc-ai-input"),
            mqtt_tls=tls == "true",
            mqtt_ca_file=source.get("MQTT_CA_FILE", ""),
            mqtt_keepalive=number("MQTT_KEEPALIVE", "60", int),
            mqtt_qos=number("MQTT_QOS", "0", int),
            mqtt_username=source.get("MQTT_USERNAME", ""),
            mqtt_password=source.get("MQTT_PASSWORD", ""),
            device_api_url=source.get("DEVICE_API_URL", ""),
            device_api_token=source.get("DEVICE_API_TOKEN", ""),
            model_path=source.get("MODEL_PATH", ""),
            scaler_path=source.get("SCALER_PATH", ""),
            model_version=source.get("MODEL_VERSION", ""),
            offline_timeout_seconds=offline_timeout_seconds,
            buffer_min_gap_seconds=optional_number("BUFFER_MIN_GAP_SECONDS", float),
            buffer_max_gap_seconds=optional_number("BUFFER_MAX_GAP_SECONDS", float),
            buffer_max_sample_age_seconds=optional_number(
                "BUFFER_MAX_SAMPLE_AGE_SECONDS", float
            ),
            buffer_max_future_skew_seconds=optional_number(
                "BUFFER_MAX_FUTURE_SKEW_SECONDS", float
            ),
        )
