# ESP32 センサー端末 Firmware

Seeed Studio XIAO ESP32-C3 + MPU6050（GY-521）で加速度・角速度を取得し、MQTTでAIサーバーへ送る端末用Firmwareです。PlatformIO（Arduino framework）でビルドします。

送信データは転倒「リスク候補」の推論入力であり、端末側では転倒判定をしません。

## 構成

| パス | 内容 |
| --- | --- |
| `platformio.ini` | ボード `seeed_xiao_esp32c3` と依存ライブラリ |
| `src/main.cpp` | センサー取得、Wi-Fi/MQTT接続、100点バッチ送信、端末内Webサーバー |
| `src/config.example.h` | 設定テンプレート。`config.h` にコピーして使う（`config.h` はgit管理外） |
| `src/dashboard.h` | 端末内Webダッシュボード（`http://<端末IP>/`）のHTML |
| `tools/dashboard.html`, `tools/orientation.html` | PCのブラウザでBroker（WebSocket 9001）を購読する確認用ページ。接続先はファイル内の `ws://10.42.0.1:9001` を環境に合わせて書き換える |

## 配線

| MPU6050 | XIAO ESP32-C3 |
| --- | --- |
| VCC | 3V3 |
| GND | GND |
| SDA | D4 (GPIO6) |
| SCL | D5 (GPIO7) |
| AD0 | 未接続（I2Cアドレス 0x68） |

## セットアップと書き込み

```sh
cd main/iot/esp32
cp src/config.example.h src/config.h
# config.h の WIFI_NETWORKS / DEVICE_ID を編集する
pio run                 # ビルド
pio run -t upload       # USB接続した端末へ書き込み
pio device monitor      # シリアルログ（115200bps）
```

- ESP32-C3は2.4GHz帯のWi-Fiだけに対応します。
- `WIFI_NETWORKS` には、使うネットワークを `{SSID, パスワード, BrokerのIP}` の形で複数書けます（例：校内と自宅）。起動時は上から順に試し、切断後は再試行のたびに次のネットワークへ進みます。ステルスSSIDにも接続できます。
- BrokerのIPは、そのネットワークでBrokerを動かすPCのLAN IPです。PCのIPはネットワークごとに違い、DHCPで変わることもあります。空文字 `""` にしたネットワークでは、MQTTへの送信を行いません。
- 旧形式（`WIFI_SSID` / `WIFI_PASSWORD` / `MQTT_HOST`）の `config.h` も、そのままビルドできます。
- `DEVICE_ID` はWebのデバイス管理に登録済み（ACTIVE）の端末コードにします。AIに `DEVICE_API_URL` を設定している場合、未登録・非ACTIVEの端末はDevice APIで確認した時点でバッチごと拒否されます（未設定時は入力検証のみで推論されます）。既定の `ESP32-001` はWebのseedに存在します。

## Brokerを実機から接続できるようにする

`docker-compose.yml` のBrokerは、既定で `127.0.0.1` にだけ公開します。実機をLANやホットスポットから接続するときだけ、次のように起動します。

```sh
MQTT_BIND_ADDRESS=0.0.0.0 docker compose up -d mqtt-broker
```

開発用の `main/broker/mosquitto.conf` は匿名接続を許可しています。公開中は、同じネットワーク上の誰でもセンサーデータを読めるうえ、`fall/+/events` へ偽のアラートをpublishできます。信頼できるネットワーク以外では公開しないでください。

## 送信データ（AIとの契約）

| 項目 | 値 | 根拠 |
| --- | --- | --- |
| Topic | `fall/{DEVICE_ID}/data`（QoS0） | `config.example.h`、AIは `fall/+/data` を購読 |
| 状態Topic | `fall/{DEVICE_ID}/status`（`online` / LWT `offline`、retain） | AIは購読しない |
| 周期・点数 | 20ms間隔（50Hz）× 100点 = 2秒/バッチ | `SAMPLE_INTERVAL_MS`、`BATCH_SIZE` |
| root項目 | `device_id`, `ts`, `ts_ms`, `boot_ms`, `tz_offset_sec`, `samples` | `main/ai/app/integrations/sensor_json.py` |
| samples | `t`（バッチ先頭からのms、先頭は0）, `ax`, `ay`, `az`（g）, `gx`, `gy`, `gz`（deg/s） | 同上、`model_manifest.json` の単位 |
| 時刻 | `ts_ms` はバッチ先頭のUnix epoch ms（NTP）。`ts` は同時刻のローカル表記（オフセット無し、`tz_offset_sec` で解釈） | 同上 |

NTP同期前のバッチは `ts` / `ts_ms` が `null` になり、AIは不正バッチとして拒否します。学校などでNTP（`pool.ntp.org`）に届かない場合は、`NTP_SERVER` を到達できるサーバーへ変更してください。

## 未確認・要合意事項

- **端末側の平滑化**: 送信値はEMAフィルタ（`FILTER_ALPHA` = 0.1）を通した後の値です。学習データの前処理と一致するかは担当者間で未確認です。モデル側の前処理・Scalerは変更しないでください。
- **物理軸の向き**: MPU6050の取付向きとモデル学習時の軸の対応は未確認です（`tools/orientation.html` で向きを確認できます）。
- **送信失敗時の扱い**: Wi-Fi/MQTT切断中のバッチや、publishに失敗したバッチは再送せず破棄します。
- **端末内Web API**: `GET /api/sensor` は接続中のSSIDとIPを含みます。同じネットワーク上の誰でも参照できます。

## 実機なしで確認する場合

同じ形式の合成データは `main/iot/mock-data` から送れます。
