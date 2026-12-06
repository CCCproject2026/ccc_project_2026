"""Publish live mock sensor batches to the AI server for device testing.

The script generates 100-sample batches at 50 Hz on the fly, publishes them to
``fall/{device_id}/data``, and optionally prints the AI result received from
``fall/{device_id}/events``. It uses the same payload contract as the ESP32
firmware, so no JSONL file or local Python install is required.

Expected local Docker usage (from the repository root):

    docker compose run --rm -T --no-deps \
      -v "$PWD/main/iot/mock-data:/app/mock-data:ro" \
      --entrypoint python ai-server \
      /app/mock-data/send_live_sensor.py --device-id ESP32-001 --scenario normal

Scenarios (comma-separated values cycle per batch):

    normal / walk     walking-like signal (currently classified as normal)
    fall / impacts    periodic impacts (currently classified as fall)
    still             static device (currently classified as fall = false alarm)
    lying             face-down static (currently classified as fall)
    tilt              tilted static (currently classified as fall)
    zero              all zeros (currently classified as fall)
    noise             small sensor noise (result depends on the random seed)
    walk_strong       vigorous walking (currently classified as fall)
    mixed             alternate normal and fall
"""

import argparse
import json
import math
import os
import random
import re
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import uuid4

import paho.mqtt.client as mqtt

SAMPLE_COUNT = 100
SAMPLE_INTERVAL_MS = 20
LAST_SAMPLE_OFFSET_MS = (SAMPLE_COUNT - 1) * SAMPLE_INTERVAL_MS
MIN_BATCH_INTERVAL_SECONDS = SAMPLE_COUNT * SAMPLE_INTERVAL_MS / 1000
MAX_PAYLOAD_BYTES = 64 * 1024

SCENARIO_ALIASES = {
    "normal": "normal",
    "walk": "normal",
    "fall": "fall",
    "impacts": "fall",
    "still": "still",
    "false_alarm": "still",
    "false-alarm": "still",
    "lying": "lying",
    "tilt": "tilt",
    "zero": "zero",
    "noise": "noise",
    "walk_strong": "walk_strong",
    "walk-strong": "walk_strong",
}


def walking(t: int) -> tuple[float, float, float, float, float, float]:
    """A walking-like signal that the current model classifies as normal."""
    seconds = t / 1000.0
    return (
        0.35 * math.sin(2 * math.pi * 1.8 * seconds),
        0.25 * math.cos(2 * math.pi * 1.5 * seconds),
        1.0 + 0.18 * math.sin(2 * math.pi * 2.6 * seconds),
        20 * math.sin(2 * math.pi * 1.2 * seconds),
        15 * math.cos(2 * math.pi * 0.9 * seconds),
        10 * math.sin(2 * math.pi * 1.7 * seconds),
    )


def walking_strong(t: int) -> tuple[float, float, float, float, float, float]:
    """A vigorous walking-like signal that currently crosses the fall threshold."""
    seconds = t / 1000.0
    return (
        0.8 * math.sin(2 * math.pi * 2.0 * seconds),
        0.7 * math.cos(2 * math.pi * 1.6 * seconds),
        1.0 + 0.5 * math.sin(2 * math.pi * 3.0 * seconds),
        80 * math.sin(2 * math.pi * 1.3 * seconds),
        60 * math.cos(2 * math.pi * 1.1 * seconds),
        40 * math.sin(2 * math.pi * 2.2 * seconds),
    )


def impacts(t: int) -> tuple[float, float, float, float, float, float]:
    """Walk-like motion with periodic impact spikes; currently classified as fall."""
    seconds = t / 1000.0
    base = (
        0.2 * math.sin(2 * math.pi * 1.5 * seconds),
        0.2 * math.cos(2 * math.pi * 1.2 * seconds),
        1.0 + 0.15 * math.sin(2 * math.pi * 2.4 * seconds),
        10 * math.sin(2 * math.pi * 1.0 * seconds),
        10 * math.cos(2 * math.pi * 1.2 * seconds),
        5 * math.sin(2 * math.pi * 1.6 * seconds),
    )
    if (t // 200) % 5 == 0:
        return (base[0] + 0.3, base[1] - 0.2, base[2] + 0.9, 80.0, -50.0, 30.0)
    return base


def noise(
    rng: random.Random,
) -> tuple[float, float, float, float, float, float]:
    """Small noise around gravity; currently classified as normal."""
    return (
        0.05 * rng.gauss(0, 1),
        0.05 * rng.gauss(0, 1),
        1.0 + 0.05 * rng.gauss(0, 1),
        2 * rng.gauss(0, 1),
        2 * rng.gauss(0, 1),
        2 * rng.gauss(0, 1),
    )


def make_sample(
    scenario: str, t: int, rng: random.Random
) -> tuple[float, float, float, float, float, float]:
    if scenario == "normal":
        return walking(t)
    if scenario == "walk_strong":
        return walking_strong(t)
    if scenario == "fall":
        return impacts(t)
    if scenario == "noise":
        return noise(rng)
    if scenario == "still":
        return (0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
    if scenario == "lying":
        return (0.0, 0.0, -1.0, 0.0, 0.0, 0.0)
    if scenario == "tilt":
        return (0.7071, 0.0, 0.7071, 0.0, 0.0, 0.0)
    if scenario == "zero":
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    raise ValueError(f"unknown scenario: {scenario}")


def parse_scenarios(value: str) -> list[str]:
    scenarios: list[str] = []
    for raw in value.split(","):
        name = raw.strip().lower()
        if not name:
            continue
        if name == "mixed":
            scenarios.extend(("normal", "fall"))
            continue
        try:
            scenarios.append(SCENARIO_ALIASES[name])
        except KeyError:
            raise ValueError(f"unknown scenario: {name}") from None
    if not scenarios:
        raise ValueError("--scenario must not be empty")
    return scenarios


def make_batch(
    *,
    device_id: str,
    scenario: str,
    ts_ms: int,
    boot_ms: int,
    tz_offset_sec: int,
    seed: int | None,
    batch_index: int,
) -> dict:
    rng = random.Random(None if seed is None else seed + batch_index)
    zone = timezone(timedelta(seconds=tz_offset_sec))
    samples = []
    for index in range(SAMPLE_COUNT):
        t = index * SAMPLE_INTERVAL_MS
        values = tuple(round(value, 6) for value in make_sample(scenario, t, rng))
        samples.append(
            {
                "t": t,
                "ax": values[0],
                "ay": values[1],
                "az": values[2],
                "gx": values[3],
                "gy": values[4],
                "gz": values[5],
            }
        )
    return {
        "device_id": device_id,
        "ts": datetime.fromtimestamp(ts_ms / 1000, zone).isoformat(
            timespec="milliseconds"
        ),
        "ts_ms": ts_ms,
        "boot_ms": boot_ms,
        "tz_offset_sec": tz_offset_sec,
        "samples": samples,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--device-id",
        default="ESP32-001",
        help="device code used in the payload and topic (default: ESP32-001)",
    )
    parser.add_argument(
        "--scenario",
        default="normal",
        help="scenario or comma-separated scenarios (default: normal)",
    )
    parser.add_argument(
        "--batches",
        type=int,
        default=1,
        help="number of 100-sample batches to send; 0 = until Ctrl+C (default: 1)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="seconds between batch starts; must be >= 2.0 (default: 2.0)",
    )
    parser.add_argument(
        "--host", default=os.getenv("MQTT_HOST", "127.0.0.1"), help="MQTT host"
    )
    parser.add_argument(
        "--port",
        type=int,
        help="MQTT port (default: 8883 with --tls, otherwise 1883)",
    )
    parser.add_argument("--qos", type=int, choices=(0, 1), default=0)
    parser.add_argument("--seed", type=int, help="seed for the noise scenario")
    parser.add_argument(
        "--tz-offset-sec",
        type=int,
        default=0,
        help="timezone offset used in ts (default: 0)",
    )
    parser.add_argument(
        "--no-watch",
        action="store_true",
        help="do not subscribe to fall/{device_id}/events",
    )
    parser.add_argument(
        "--wait-after",
        type=float,
        default=2.0,
        help="seconds to keep listening for AI results after the last batch "
        "(default: 2.0; use 0 to exit immediately)",
    )
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--username", default=os.getenv("MQTT_USERNAME"))
    args = parser.parse_args()

    try:
        scenarios = parse_scenarios(args.scenario)
    except ValueError as error:
        parser.error(str(error))
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.device_id) is None:
        parser.error("--device-id must match [A-Za-z0-9_-]{1,64}")
    if args.batches < 0:
        parser.error("--batches must be >= 0")
    if args.wait_after < 0:
        parser.error("--wait-after must be >= 0")
    if args.interval < MIN_BATCH_INTERVAL_SECONDS:
        parser.error(
            f"--interval must be >= {MIN_BATCH_INTERVAL_SECONDS:.2f} "
            "to keep sample timestamps increasing"
        )
    if not -86400 < args.tz_offset_sec < 86400:
        parser.error("--tz-offset-sec must be between -86399 and 86399")
    port = args.port if args.port is not None else (8883 if args.tls else 1883)
    if not 1 <= port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.ca_file and not args.tls:
        parser.error("--ca-file requires --tls")
    password = os.getenv("MQTT_PASSWORD")
    if password and not args.username:
        parser.error("MQTT_PASSWORD requires --username or MQTT_USERNAME")

    topic = f"fall/{args.device_id}/data"
    event_topic = f"fall/{args.device_id}/events"

    connected = Event()
    connection_result = Event()
    disconnected = Event()
    subscribed = Event()

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"live-sim-{uuid4().hex[:12]}",
        clean_session=True,
        protocol=mqtt.MQTTv311,
        reconnect_on_failure=False,
    )
    client.connect_timeout = 5.0
    if args.username:
        client.username_pw_set(args.username, password)
    if args.tls:
        client.tls_set_context(
            ssl.create_default_context(
                cafile=str(args.ca_file) if args.ca_file else None
            )
        )

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            connection_result.set()
            return
        connected.set()
        if not args.no_watch:
            client.subscribe(event_topic, qos=1)
        connection_result.set()

    def on_connect_fail(client, userdata):
        connection_result.set()

    def on_disconnect(client, userdata, flags, reason_code, properties):
        disconnected.set()

    def on_subscribe(client, userdata, mid, reason_codes, properties):
        subscribed.set()

    def on_message(client, userdata, message):
        if message.topic != event_topic:
            return
        try:
            body = json.loads(message.payload)
        except ValueError:
            print(f"AI: unreadable payload on {event_topic}", flush=True)
            return
        score = body.get("score")
        score_text = f"{score:.4f}" if isinstance(score, (int, float)) else "?"
        print(
            "AI: "
            f"result={body.get('result')} score={score_text} "
            f"detected_at={body.get('detected_at')}",
            flush=True,
        )

    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.on_subscribe = on_subscribe
    client.on_message = on_message
    client.connect_async(args.host, port, keepalive=60)
    if client.loop_start() != mqtt.MQTT_ERR_SUCCESS:
        raise RuntimeError("could not start MQTT network loop")

    sent = 0
    last_sample_ms: int | None = None
    try:
        if not connection_result.wait(10) or not connected.is_set():
            raise RuntimeError("MQTT connection failed or timed out")
        if not args.no_watch and not subscribed.wait(5):
            raise RuntimeError("MQTT event subscription failed or timed out")

        total = "infinite" if args.batches == 0 else str(args.batches)
        print(
            f"Connected to {args.host}:{port}. Device={args.device_id} "
            f"scenarios={','.join(scenarios)} batches={total}",
            flush=True,
        )
        next_send = monotonic()
        batch_index = 0
        while args.batches == 0 or batch_index < args.batches:
            if disconnected.wait(max(0.0, next_send - monotonic())):
                raise RuntimeError(f"MQTT disconnected after {sent} batches")

            scenario = scenarios[batch_index % len(scenarios)]
            now_ms = int(time.time() * 1000)
            ts_ms = now_ms - LAST_SAMPLE_OFFSET_MS
            # 送信が予定より早く戻った場合でも、前バッチの最終サンプルより
            # 後の時刻になるようにする（同一時刻はAI側で重複として拒否される）。
            if last_sample_ms is not None and ts_ms <= last_sample_ms:
                ts_ms = last_sample_ms + SAMPLE_INTERVAL_MS
            last_sample_ms = ts_ms + LAST_SAMPLE_OFFSET_MS
            boot_ms = batch_index * int(SAMPLE_INTERVAL_MS * SAMPLE_COUNT)

            packet = make_batch(
                device_id=args.device_id,
                scenario=scenario,
                ts_ms=ts_ms,
                boot_ms=boot_ms,
                tz_offset_sec=args.tz_offset_sec,
                seed=args.seed,
                batch_index=batch_index,
            )
            payload = json.dumps(packet, separators=(",", ":"), allow_nan=False).encode(
                "utf-8"
            )
            if len(payload) > MAX_PAYLOAD_BYTES:
                raise ValueError("encoded payload exceeds 64 KiB")

            started = monotonic()
            info = client.publish(topic, payload, qos=args.qos, retain=False)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                raise RuntimeError(f"MQTT publish failed after {sent} batches")
            info.wait_for_publish(timeout=5.0)
            if not info.is_published():
                raise RuntimeError(f"MQTT publish timed out after {sent} batches")

            sent += 1
            print(
                f"Sent {sent}/{total} scenario={scenario} "
                f"topic={topic} samples={SAMPLE_COUNT} qos={args.qos}",
                flush=True,
            )
            batch_index += 1
            # 遅れた分をまとめて送らず、次回は少なくとも interval 後にする。
            next_send = max(started + args.interval, monotonic())

        # 最終バッチの推論結果は送信直後に届く。単発実行でも --watch の
        # 結果を確認できるよう、少しだけ購読を続ける。
        if not args.no_watch and args.wait_after > 0:
            print(f"Waiting {args.wait_after:.1f}s for AI results...", flush=True)
            time.sleep(args.wait_after)
        return 0
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        sys.exit(130)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Publish failed: {error}", file=sys.stderr)
        sys.exit(1)
