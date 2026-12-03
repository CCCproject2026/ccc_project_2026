# Mockセンサーデータの生成・MQTT送信

AIサーバーの受信・Window生成・推論・結果配信を、実機なしで確認するための送信ツールです。
次の2つがあります。

- `send_live_sensor.py`: 100点バッチをその場で生成して送信する。JSONL不要。シナリオ切替とAI結果の表示に対応
- `publish_telemetry.py`: 保存済みJSONL（`telemetry-3min.jsonl`）を2秒間隔で再生する

どちらもプロジェクトルートから実行します。Dockerを使う場合、Pythonや `paho-mqtt` をホストへインストールする必要はありません。

## ライブ送信（Docker・JSONL不要）

既定の `ESP32-001` はWebのseedに存在する端末コードです。ダッシュボードを開いた状態で送ると、利用者に紐づいたアラートとして確認できます。

```sh
# 正常（walk相当）を1バッチ。AIの判定結果も表示する
docker compose run --rm -T --no-deps \
  -v "$PWD/main/iot/mock-data:/app/mock-data:ro" \
  --entrypoint python ai-server \
  /app/mock-data/send_live_sensor.py \
  --device-id ESP32-001 --scenario normal --batches 1

# 転倒（impact相当）を1バッチ
docker compose run --rm -T --no-deps \
  -v "$PWD/main/iot/mock-data:/app/mock-data:ro" \
  --entrypoint python ai-server \
  /app/mock-data/send_live_sensor.py \
  --device-id ESP32-001 --scenario fall --batches 1

# 2秒間隔で10バッチ送り続ける（Ctrl+Cで停止）
docker compose run --rm -T --no-deps \
  -v "$PWD/main/iot/mock-data:/app/mock-data:ro" \
  --entrypoint python ai-server \
  /app/mock-data/send_live_sensor.py \
  --device-id ESP32-001 --scenario normal --batches 10

# normal と fall を交互に4バッチ
docker compose run --rm -T --no-deps \
  -v "$PWD/main/iot/mock-data:/app/mock-data:ro" \
  --entrypoint python ai-server \
  /app/mock-data/send_live_sensor.py \
  --device-id ESP32-001 --scenario mixed --batches 4
```

`docker compose run` は `ai-server` サービスと同じネットワーク・環境変数を使うため、Brokerは `mqtt-broker:1883` に自動で接続します。
`MQTT_HOST` を変えている場合を除き、`--host` の指定は不要です。

### シナリオ

| シナリオ | 内容 | 現行モデルの判定（目安） |
|---|---|---|
| `normal` / `walk` | 歩行風の周期的な加速度・ジャイロ | `normal` |
| `fall` / `impacts` | 歩行風に周期的な衝撃を加える | `fall` |
| `still` / `false_alarm` | 端末を静置（加速度は重力のみ） | `fall`（誤検知の確認用） |
| `lying` | 端末を伏せて静置 | `fall` |
| `tilt` | 端末を傾けて静置 | `fall` |
| `zero` | 全軸0 | `fall` |
| `noise` | 重力周辺の小さなランダムノイズ | シード次第 |
| `walk_strong` | 強い歩行風 | `fall` |
| `mixed` | `normal` と `fall` を交互に送る | 交互 |

判定は学習済みモデルに依存します。上表は現在のモデルで観測した目安であり、`normal` が必ず `normal` になることや、`still` が必ず誤検知になることを保証しません。
`normal` と `fall` をカンマ区切りで指定すると、バッチごとに順番に切り替わります（例: `--scenario normal,fall,still`）。

### 主なオプション

| オプション | 用途 |
|---|---|
| `--device-id CODE` | 本文 `device_id` とTopicの端末コード。既定は `ESP32-001` |
| `--scenario NAME[,NAME...]` | 送信シナリオ。既定は `normal` |
| `--batches N` | 送る100点バッチ数。`0` はCtrl+Cまで継続。既定は `1` |
| `--interval SEC` | バッチ開始の間隔。`2.0` 以上。既定は `2.0` |
| `--no-watch` | `fall/{device}/events` を購読せず、AI結果を表示しない |
| `--wait-after SEC` | 最終バッチ後にAI結果を待つ秒数。既定は `2.0` |
| `--seed N` | `noise` の乱数シード |
| `--host HOST --port PORT` | Broker接続先。port未指定ならTLSなし1883 / TLSあり8883 |
| `--qos 0` / `--qos 1` | 既定は0。1はBrokerのPUBACKまで待機 |
| `--tz-offset-sec SEC` | `ts` のタイムゾーン。既定は0（UTC） |
| `--tls` / `--ca-file PATH` | CA・hostname検証付きTLS |
| `--username NAME` | MQTTユーザー名。`MQTT_USERNAME` 環境変数も使用可 |

パスワードは `MQTT_PASSWORD` 環境変数から読みます。コマンド引数やログには出しません。
TLS検証を無効にするオプションはありません。client IDは送信ごとに生成し、AIのclient IDと競合させません。

送信側は各バッチの最終サンプルを送信直前の現在時刻に合わせます。バッチ間は前バッチの最終サンプルより後の時刻になるよう調整するため、`--interval` が2.0秒未満だとサンプル時刻が重複します。そのため2.0秒以上を必須にしています。
遅延した分をまとめて送る処理はありません。

### 表示される結果

`--watch`（既定）では、AIが `fall/{device}/events` へ出した結果を次の形式で表示します。

```text
AI: result=fall score=0.9999 detected_at=2026-12-03T15:14:16.688Z
```

Windowは50点ステップで生成されるため、シナリオを切り替えた直後は前のデータを含むWindowが1〜2件出ることがあります。

## 保存済みJSONLの再生

```sh
# Dockerで最初の3バッチだけ送信
docker compose run --rm -T --no-deps \
  -v "$PWD/main/iot/mock-data:/app/mock-data:ro" \
  --entrypoint python ai-server \
  /app/mock-data/publish_telemetry.py \
  --input /app/mock-data/telemetry-3min.jsonl --host mqtt-broker --limit 3
```

ホストにPython 3.11以上と `paho-mqtt==2.1.0` がある場合は、従来どおり `uv run` でも実行できます。

```sh
# JSONLを再生成する場合（標準ライブラリのみ）
python3 main/iot/mock-data/generate_telemetry.py

# 全90バッチを送信（約3分）
uv run --no-project --python 3.11 --with paho-mqtt==2.1.0 \
  main/iot/mock-data/publish_telemetry.py --host 127.0.0.1 --port 1883
```

`publish_telemetry.py` の既定送信先は `127.0.0.1:1883` です。生成ファイルの1行を1メッセージとし、2秒間隔、QoS 0、retain=falseで送ります。
Topicは各行の `device_id` から `fall/{device_id}/data` を作ります。
`--device-id` で本文とTopicを同じコードに上書きできます。

## 実機で試す場合

実機が送るTopicとpayloadは、シミュレーターと同じです。

- Topic: `fall/{device_code}/data`
- payload: `device_id`, `ts`, `ts_ms`, `boot_ms`, `tz_offset_sec`, `samples`（最大100点、`t` は0から20ms刻み）
- 結果Topic: `fall/{device_code}/events`（AIが送信。Webが購読）

現在の `docker-compose.yml` は、Brokerの1883/9001を `127.0.0.1` にだけ公開しています。
LAN上の実機から接続するには、ローカル用の `docker-compose.local.yml` にポート公開を追加し、
実機の接続先をDockerホストのLAN IPにします。

```yaml
# docker-compose.local.yml
services:
  mqtt-broker:
    ports:
      - "1883:1883"   # 実機から接続する場合。LANへ公開される
      - "9001:9001"   # 別PCのブラウザから見る場合
```

現在の `main/broker/mosquitto.conf` は開発用の匿名接続です。LANへ公開する前に、認証・ACL・TLSを設定してください。インターネットへ直接公開しないでください。

Webを別PCのブラウザから開く場合は、起動時に接続先をDockerホストのLAN IPへ差し替えます。

```sh
MQTT_BROWSER_WS_URL=ws://192.168.1.10:9001 \
  docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

`docker-compose.local.yml` は、ローカル検証に限り `ws://` と匿名接続を許可します
（`MQTT_BROWSER_ALLOW_INSECURE=true`）。本番は `wss://` と読み取り専用アカウントを使い、
このファイルを読み込まないでください。

実機の `device_code` をWebのDBへ登録すると、ダッシュボードに利用者名が表示されます。
未登録でも `fall` は未割当のアラートとして表示されますが、利用者との紐づけはされません。

## 確認するログ

- 送信側: `Sent N/...`。QoS 0では送信完了、QoS 1ではBrokerの応答完了を示します。
- 送信側: `AI: result=... score=...`。`--watch` を有効にした場合のAI判定結果です。
- AI側: `SENSOR_BATCH_ACCEPTED samples=100`、拒否時は `SENSOR_BATCH_REJECTED reason=...`、推論成功時は `INFERENCE_SUCCESS result=...`。
- AIの `/health/input`: `accepted_batches` / `rejected_batches` / `published_results` / `publish_failures` を確認できます。

接続は最大10秒、各Publishは最大5秒で待機を終了します。失敗・切断時は非ゼロ終了し、自動再接続や再送ループは行いません。
Ctrl+Cで停止できます。既存JSONL内の転倒風データは、学習済みモデルが `fall` と判定することを保証するfixtureではありません。
