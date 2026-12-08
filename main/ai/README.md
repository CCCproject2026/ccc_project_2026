# AI Server

MQTT Brokerから最大100点のセンサーバッチを受信し、JSON検証・UTC時刻変換・Topic照合、
Device利用可否の確認、連続Window生成、Scaler変換、CPU推論、結果Publishまで接続しています。
Device APIを設定しない場合は入力検証と推論だけを行います。

学習済み重み・Scalerは `artifacts/sisfall_model/` から起動時に一度ロードします。
`processing/preprocessing.py` に標準化、`processing/inference.py` にCPU推論を実装済みです。
既知入出力による互換性確認と、IoT実機との単位・軸の最終合意は未完了です。
[モデル受領状況・manifest・再現手順](artifacts/README.md)を参照してください。

Device APIの実装契約・キャッシュ状態表・応答例は
[AI-03 Device API・キャッシュ契約](../../docs/contracts/device-api/README.md)を参照してください。
Webの検索API・AIクライアント・キャッシュ・Worker接続は実装済みです。実通信と担当者間の合意は未確認です。

## 起動

Docker Composeを使う場合、リポジトリ直下から実行します。

事前に `artifacts/sisfall_model/best_1dcnn_pytorch.pth` と `scaler.pkl` を配置してください。
両ファイルはGit管理外です。Dockerにも同じファイルとmanifestをコピーします。
欠落・hash不一致・ロード失敗時はMQTT受付前に起動を中止します。

```sh
docker compose up -d --build ai-server
docker compose logs -f ai-server
```

依存する `mqtt-broker` も起動します。Compose内の接続先は `mqtt-broker:1883`。
`.env.example` はローカル開発用で、TLSなし・匿名の既存Brokerへ接続します。
本番はTLS、必要なCA、認証、Broker ACLを設定してください。

ホストから単体起動する場合:

```sh
cd main/ai
uv sync --locked
uv run --locked --env-file .env.example uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

`.env.example` は `127.0.0.1:1883` を使用します。ComposeのAIが同時起動中なら停止するか、
HTTPポートと `MQTT_CLIENT_ID` を別の値にしてください。同じclient IDは接続を奪い合います。
複数プロセスによる二重購読を避けるため1 worker・reloadなしで起動します。
独自設定はGit管理外の `.env` に保存して `--env-file .env` で読み込みます。

## 処理経路とコードを読む順序

```text
main.py → core/lifespan.py が依存関係を組み立てる
  → processing/inference.py: InferenceEngine.load()
    → manifest・hash確認 → CPUモデル・Scalerを一度ロード
  → processing/pipeline.py: InputPipeline.start()
    → integrations/mqtt_client.py: MqttConnection.start()
      → CONNACK → fall/+/data をsubscribe → SUBACK
      → on_message → MqttSensorInput.receive() → 有限Queue
    → 単一Worker → MqttSensorInput.process()
      → integrations/sensor_json.py: decode_batch()
      → application/sensor_input.py: accept()
      → integrations/device.py: Cache / HTTPS照会（設定時のみ）
      → processing/buffer.py: Device別100点WindowをStep境界で生成
      → processing/inference.py: 標準化・CPU推論・閾値0.5判定
      → processing/result.py: event_id・UTC時刻・結果JSONを生成
      → integrations/mqtt_client.py: fall/{device_code}/events と ai/server/logs へPublish
```

| モジュール | 責務 |
|---|---|
| `main.py` | HTTP healthのみ。センサー用HTTP POSTは設けない |
| `core/config.py` | 環境設定の読込・検証 |
| `core/lifespan.py` | 全体の組立て、起動と停止の所有 |
| `integrations/mqtt_client.py` | Paho接続・購読・再接続、結果/ログPublish |
| `integrations/sensor_json.py` | 外部JSONの検証と内部型への変換 |
| `application/sensor_input.py` | Topicとcodeの照合、注入したconsumeの呼出し |
| `domain/sensor.py` | 不変のSensorBatch / SensorSample |
| `processing/buffer.py` | Device別Buffer、連続性検査、100点Window生成 |
| `processing/preprocessing.py` | 学習済みScalerによる標準化とNCL Tensor変換 |
| `processing/inference.py` | CPU推論、sigmoid、閾値0.5判定 |
| `processing/result.py` | 結果イベントと送信JSONの生成 |
| `processing/pipeline.py` | 単一Worker、Queue掃除、推論・結果送信の組立て |

依存は外部アダプターからapplication/domainへ向けます。domainはPahoやFastAPIに依存しません。
`processing/pipeline.py` は受信・Buffer・推論・送信を組み立てる側です。
データ型は `domain/sensor.py` から直接importします。未使用の再公開用 `core/schemas.py` は削除しました。

## 接続と障害時の動作

- Paho 2.1.0、Callback API v2、MQTT 3.1.1、clean sessionを使用。
- `fall/+/data` を購読。既定QoS=0はローカル用設定で、環境変数で0/1を選択可能。
- 初回接続不能・一時切断は1〜30秒のbackoffで再接続。再接続ごとに再購読。
- 認証/CONNACK拒否・SUBACK拒否・証明書検証エラーは切断して受信不可にする。設定修正後に再起動する。
- callbackは受信サイズ/Retain判定と非ブロッキングQueue投入のみ。JSON解析はWorker側。
- 最大64KiB/メッセージ、16バッチのQueue。payload自体は最大1MiB（オブジェクト分は別）。
- 切断・満杯時に全体の連続性欠落を通知する。再購読前には旧Queueと通知を消し込み、新着を保護する。
  満杯時の掃除は保守的な全Queue破棄。不正JSON・サイズ超過・Retain等は当該入力だけを拒否する。
- 接続世代をdecode前と受理直前に照合し、処理中の切断にも対応する。
- BufferはDevice別に保持し、順序の逆行・重複・設定された時系列断絶で対象Deviceだけをresetする。
  切断・Queue満杯時は全Bufferをresetする。復帰後は新規100点からWindowを作る。
- 各Windowの推論結果は `fall/{device_code}/events` へQoS1・Retainなしで送る。
  `fall` と `normal` の両方を送り、`event_id`、UTCの `detected_at`、`score` を含める。
  送達状態は `ACCEPTED_BY_CLIENT → ACKED`、受付拒否は `FAILED`、ACK待ち5秒（`[TBD]`）超過や
  QoS1でPahoのQueueに残る受付失敗（`NO_CONN`等）は `DELIVERY_UNKNOWN` とする。
  Workerは待機せず定期的に完了を確認し、アプリ側の無条件再送はしない。件数は `/health/input` の `result_delivery`。
  `BUFFER_MAX_SAMPLE_AGE_SECONDS` 設定時は、送信直前にWindow終端がそれより古い結果を送らない。
- 推論の運用ログは `ai/server/logs` へQoS0・Retainなしでbest effort送信する。
  誤検知の調査用に、Windowごとの `result`・`score`・`duration_ms` を含める。
  生の100点Window、認証情報、例外文字列はログへ出さない。
- stdoutは `core/logging_setup.py` で1行1JSON（`logged_at`・`level`・`event`・`server_run_id` ほか）。
  アプリのログは `"EVENT key=value"` 形式で書き、`SAFE_FIELDS` にないkeyは出力しない。例外はクラス名だけ。
  外部ライブラリの自由文は `LIBRARY_LOG` として本文を出さない。WARNING以上の反復は
  event/理由コード単位で初回＋60秒ごとの件数（`aggregated: true`）に集約する（key数上限64）。
- 運用ログMQTT転送は `MqttLogForwarder`（logging handler）が担う。対象eventは `FORWARDED_EVENTS`
  （INFERENCE_SUCCESS / INFERENCE_ERROR / PUBLISH_ERROR / RESULT_DROPPED）。ログを出したスレッドでは
  有限Queue（100件）へ入れるだけで、専用スレッドがpublishする（`state_lock` 保持中のログでもデッドロックしない）。
  転送中のログは転送しない（再帰防止）。結果の未ACKが10件以上の間はログ転送を破棄し結果送信を優先する。
  件数は `/health/input` の `log_forwarding`。アプリのfieldは `extra={"fields": {...}}` で型を保って渡す。
- 満杯時の全破棄は暫定方針であり、1台のバーストが他端末にも影響する。
  端末間の連続性を共有する要件は現実装にはないため、端末単位の欠落通知・Buffer resetと、
  満杯時は新着だけを拒否する方式への見直しを検討する。公平性が必要なら端末別Queue・上限も検討する。
  切断時の世代失効とは分けて設計し、方針決定までは現在の全破棄動作を維持する。
- 正常な入力は `SENSOR_BATCH_ACCEPTED samples=100`、不正入力は安全な理由コードを記録。
  生payload・認証情報はログへ出さない。今回のカウンターは再起動で0に戻り、DB保存はしない。
- 終了時は受付停止→MQTT停止→Worker終了待ち→残りQueue破棄。MQTT/Workerの待機予算は合計5秒。MQTTの待機は最大4.5秒とし、Queue待機中のWorkerが終了するために0.5秒を予約する。超過は異常終了として報告する。Pythonの稼働中スレッドを強制終了する保証はない。未処理データは再送・復元しない。
- Envelopeは受信UTCに加えてmonotonic時刻を持つ。待機時間の計測用であり、未合意の鮮度閾値はまだ適用しない。

## Health

| Endpoint | 200の条件 |
|---|---|
| `/health/live` | アプリ起動中、入力Workerが生存し、10秒以内に進捗している（Broker切断だけでは落とさない） |
| `/health/input` | Broker接続・SUBACK成功・入力Worker生存。受理/拒否件数、結果送信件数、`sample_outcomes`（重複・逆行・断絶・古さ・未来の点の件数）も返す |
| `/health/ready` | 起動済み・致命障害なし・モデル互換性確認済み（manifestの `known_io.reproduced=true`）・MQTT接続/購読済み・Device APIが正常。未達の理由を `reasons` で返す |

判定は `core/health.py` に集約し、HTTPと1秒ごとの監視タスクが同じ判定を使います。
known_io未受領の現在は、構造smoke testが通っても `model_compatibility_not_verified` で503のままです。

- 起動: `SERVER_START` → モデル・Scaler読込 → 構造smoke test（shape・dtype・有限性・確率範囲）→ MQTT開始。
  失敗は `MODEL_LOAD_FAILED` で起動失敗。Ready/非Readyの遷移は `SERVER_READY` / `SERVER_NOT_READY`。
- 致命障害（Worker停止・10秒無進捗・モデル障害）は `SERVER_FATAL` を記録し、SIGTERMで上限付き停止後に終了コード1で終了する。
  正常停止しない場合は15秒後に強制終了。readinessの503だけでは終了しない。
  モデル障害は、出力shape/dtype不一致は即時、forward例外・非有限出力等は3回連続で判定（入力Window不良は数えない）。
  再起動は運用側に委ねる（現在のdocker-composeは `restart: "no"`）。
- 停止: 新着受付停止 → Worker終了 → 結果のACK待ち → ログ転送終了 → MQTT切断を、全体5秒以内で行う。
  未ACKの結果は送達不明として `RESULT_UNDELIVERED_AT_SHUTDOWN count=…` に残す。

受信できることと、転倒推論できることを分けて表示します。
`rejected_batches` はWorkerの拒否とQueue投入前の拒否の合計です。
`receive_rejections` はQueue投入前の拒否を `retained_sensor` / `empty_payload` /
`payload_too_large` / `queue_full` 別に集計します。同じ理由コードをWARNINGログにも記録します。
Queueから掃除した未処理データは `discarded_batches` に別集計し、`rejected_batches` には含めません。
`queue_discards` は掃除の契機別の件数です。`continuity_reset` は満杯・切断による欠落通知をWorkerが
処理した場合、`reconnect` は再購読前、`shutdown` は終了時の掃除を表します。
欠落通知は共有Eventのため、`continuity_reset` だけでは満杯と切断を区別できません。
実際に取り除いた件数を `SENSOR_QUEUE_DISCARDED reason=... batches=...` のWARNINGログにも記録します。
Queue投入を拒否した新着やWorkerが取り出し済みのバッチは、この破棄件数に二重計上しません。
拒否・破棄の合計は `rejected_batches + discarded_batches` で確認できます。
200 `receiving` は受信準備状態を表し、拒否がないことは保証しません。
Broker切断だけではliveを落とさず、inputを503にします。

## 設定

| 設定 | ローカル既定値 / 用途 |
|---|---|
| `MQTT_HOST`, `MQTT_PORT` | `127.0.0.1`, `1883`。Composeはhostを上書き |
| `MQTT_CLIENT_ID` | `ccc-ai-input`。並行起動時は別ID |
| `MQTT_KEEPALIVE` | 60秒 |
| `MQTT_QOS` | 0（0/1対応） |
| `MQTT_TLS` | false。TLS利用時はtrue、通常port=8883 |
| `MQTT_CA_FILE` | 空ならOS標準CA。指定時はTLS必須 |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | 空。認証利用時に設定 |
| `OFFLINE_TIMEOUT_SECONDS` | 未設定ならOFFLINE削除を行わない。合意した正の秒数を設定すると、Workerが期限切れ連続Bufferを破棄する |
| `DEVICE_API_URL` | WebのHTTPS origin。`/api`は含めない |
| `DEVICE_API_TOKEN` | Webと共通の32文字以上の専用参照トークン |

Device APIの両設定が空の場合は入力検証専用です。片方だけ・HTTP URL・不正tokenは起動エラー。
設定時はACTIVEだけを受理し、INACTIVE/NOT_FOUND/UNKNOWNは拒否件数へ加算します。
キャッシュはACTIVE/INACTIVEが30秒、404が5秒、最大128件。失敗時は共通5秒cooldownと
Retry-Afterを適用し、401/403では再起動まで要求を停止します。
`/health/input` と `/health/ready` の `device_api` で設定有無・障害・認証停止・要求数・hit数を確認できます。
API障害でも入力Workerが生存していれば `/health/input` のHTTP statusは200のままです。

`MODEL_PATH` / `SCALER_PATH` / `MODEL_VERSION` が空の場合はmanifestの値を使います。
相対pathは作業ディレクトリによらず `main/ai` 基準です。上書きpathもmanifestのhashと照合します。
Window設定は後続接続用。未合意のStepや鮮度許容を今回の受信処理へ適用していません。

## 確認結果と開発ツール

2026-10-29、ローカルMosquittoと別ポート18080の新実装で、既存IoT生成器由来の100点を送信。
受理100点→不正JSON拒否1件→正常データを再受理し累計200点、input/live=200、ready=503を確認。
テストファイルは追加せず、一時的なコマンドで実通信を確認しました。TLS/認証付きBrokerは未検証です。

依存は `pyproject.toml` と `uv.lock` で管理し、変更時は `uv lock` を実行します。
Dockerは `uv sync --locked` で不整合を拒否します。
既存の整形・静的チェックは `make -C main/ai fix` / `make -C main/ai check` を利用できます。

入力項目の詳細: [バッチ入力設計](../../docs/detailed_design/ai-server/07_Batch_Input実装.md)

設計レビュー後、正常・不正・正常を連続送信して正常200点/不正1件を確認。停止所要約0.15秒。停止待ち上限と証明書エラー分類は一時的な異常再現でも確認した。Worker異常時のプロセス終了・自動復旧、ログ集約、鮮度検査は後続タスクであり、全設計実装済みとは扱わない。

### PR #220 追加レビュー対応（2026-11-06）

- `ts` と `ts_ms` はUTCで比較し、差の絶対値1ms以下を許容する。1ms超の不一致とtimezone不一致は引き続き拒否する。各サンプルの時刻は `ts_ms + t` で生成する。
- 終了時は合計5秒の待機予算内でWorker用に0.5秒を予約し、MQTT停止だけで予算を使い切ることを防ぐ。
- 確認: Ruff check / format --check（AI・IoT全16ファイル）、git diff --checkを通過。一時コマンドで±1msの受理・±1.001msの拒否、timezone不一致の拒否、ts_ms基準の維持、待機中Workerの終了を確認。MQTT停止をタイムアウトさせる代替処理でも約4.5秒でWorkerが終了し、MQTT側の例外が保持されることを確認した。テストファイルは追加していない。実機IoT・実Brokerでの再確認は未実施。

E2E・異常復旧・Web結合の確認手順と記録は [08 E2E・結合確認手順](../../docs/detailed_design/ai-server/08_E2E・結合確認手順.md) を参照。
