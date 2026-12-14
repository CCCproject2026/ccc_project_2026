# AI-04 モデル・Scaler受領契約

対象: [Issue #189](https://github.com/CCCproject2026/ccc_project_2026/issues/189)。更新日: 2026-11-06。

提供者のコードと、ユーザーが配置した `sisfall_model/best_1dcnn_pytorch.pth` / `scaler.pkl` を受領済み。
SHA-256・保存形式のメタデータを取得し、manifestへ記録した。学習・推論・テストは実行していない。
既知入出力・許容誤差・学習runtimeの全versionは未受領のため、**AI-04の再現性確認は未完了**。

## 実装済みの読込・推論経路

`core/lifespan.py` → `InferenceEngine.load()` → manifest検証 → モデル/Scalerのhash照合・ロード → MQTT受付開始。
モデル・Scalerのロード失敗は起動失敗とし、`MODEL_LOAD_FAILED` を記録する。
起動時の生成物は `Runtime.inference` が所有する。HTTPの推論Endpointは追加しない。

後続の単一Workerから呼ぶ処理は `Runtime.inference.predict(window_values)`。
`processing/preprocessing.py` で100×6・数値型・有限性を確認し、float32化、既存Scalerのtransform、
contiguousな `(1,6,100)` Tensor化を行う。`processing/inference.py` はinference_mode内でモデルを実行し、
float32の `(1,1)` logitを検証してsigmoidを1回適用する。0.5以上をfallとし、NaNや不正shapeをnormalに変換しない。
補間・再fit・重力除去・単位変換・再学習は行わない。

`predict` は単一Workerが、Device判定・Window連続性の検査を通ったWindowにだけ呼ぶ（`processing/pipeline.py`）。
起動時は合成Windowによる構造smoke test（shape・dtype・有限性・確率範囲）を行い、失敗すれば起動失敗にする。
これは意味的互換性の証明ではない。既知入力が未受領のため設計04の既知入力照合は未実施で、
manifestの `known_io.reproduced=false` の間、`/health/ready` は `model_compatibility_not_verified` で503を返す。
照合が完了したら、下記手順の結果とともに `known_io.reproduced=true` をレビュー付きで設定する。

## 追加したコードと成果物

- [Conv1DNet](../app/model_artifacts/conv1d.py): 提供クラスを抽出。層順・引数・forward・state_dictキーを維持し、importと書式のみ整理。学習ループは含まない。
- [CPU loader](../app/model_artifacts/loader.py): プロジェクト側の読込adapter。ユーザー配置ファイルから固定したSHA-256を必須とし、`map_location="cpu"`、`weights_only=True`、`strict=True`、`eval()`でロード。不一致時は例外とし、unsafe/非strict読込へfallbackしない。
- [model_manifest.json](model_manifest.json): 提供コードから確定できる仕様、成果物・ソースhash、未受領項目、後続の阻害条件を記録。
- [provider](provider/): Issueコメント原文の保存。`.txt`で保管し、自動実行しない。学習・評価コードは参照専用。
- [known_io.template.json](fixtures/known_io.template.json): 提供者が埋める入出力の形式。期待値は未受領のためnull。実fixtureではない。

loader成功だけでScalerとの対応や意味的互換性は証明できない。
今回のhashはユーザーが配置したファイルを固定するための値であり、提供者の別経路の署名・hash照合ではない。
model_versionは2ファイルのhashから作成したローカル識別子で、提供者のrelease名ではない。

scikit-learnはファイル内のversionに合わせ1.6.1へ固定。その他は導入候補環境を `uv.lock` に固定した。
NumPyは2.x（2.3未満）、Linux/WindowsのPyTorchは公式CPU配布を使い、CUDA runtimeを導入しない。
学習環境との一致は未確認であり、version情報受領後に更新する。
[scikit-learnの保存形式と互換性](https://scikit-learn.org/stable/model_persistence.html)も参照。

## 提供コードから確認した推論契約

| 項目           | 契約と確認状態                                                                                      |
| -------------- | --------------------------------------------------------------------------------------------------- |
| モデル保存     | `torch.save(model.state_dict(), "best_1dcnn_pytorch.pth")`。ZIP内のstate_dictキー・cuda:0保存をメタデータで確認。ロード実行は未実施                  |
| Scaler保存     | 学習WindowだけでfitしたStandardScalerを `joblib.dump(..., "scaler.pkl")`。推論でfitし直さない       |
| Window         | 50Hz、100点、6列、Step50                                                                            |
| 特徴順         | 提供コードはCSV先頭6列。プロジェクトの `ax,ay,az,gx,gy,gz` との列・軸向き対応は提供者/IoTの確認待ち |
| 単位           | 先頭3列はg、後半3列はdeg/s。学習用SisFallの生値から換算する係数が示されている                       |
| 学習時の減速   | 200Hzの4点平均で50Hzへ変換。既に50Hz・物理単位のIoT入力へ係数や4点平均を二重適用しない              |
| 標準化とTensor | `(100,6)`にtransform → float32 → transpose → batch追加で `(1,6,100)`                                |
| モデル出力     | `(1,1)`の単一Fall logit。末尾にsigmoidなし、学習lossはBCEWithLogitsLoss                             |
| ラベル / index | Normal=0、Fall=1。出力要素indexは0。2クラス出力のindex=1ではない                                    |
| 確率 / 閾値    | sigmoidを1回だけ適用。`p_fall >= 0.5` でfall、未満でnormal                                          |
| 推論時         | evalでBatchNorm/Dropoutを推論動作にし、推論処理側でinference_modeを使う                             |

SisFallでの学習前処理が分かったことは、MPU6050実機の軸向きや学習分布との一致を保証しない。IoTとの照合が終わるまで互換性確認済みとはしない。

## known_io の生成と照合（ツール準備済み・提供者の実行待ち）

既知入出力は、**提供者の環境で計算した値**を、こちらの配置先runtimeで再現できるかを確かめるもの。
こちらで生成した値で照合しても自己採点になり互換性の証明にならないため、生成は提供者が行う。

| 役割 | ツール | 実行場所 |
| --- | --- | --- |
| 生成 | [scripts/known_io/generate_known_io.py](../scripts/known_io/generate_known_io.py) | 提供者（Kaggle等）。AI Serverのコードをimportせず、学習コードの手順を独立に書き下ろしている |
| 照合 | [app/model_artifacts/known_io.py](../app/model_artifacts/known_io.py) | こちら（配置先と同じruntime）。起動時と同じ `InferenceEngine.load` と前処理で計算する |

### 1. 提供者が生成する

受領済みの `best_1dcnn_pytorch.pth` / `scaler.pkl`（manifestのSHA-256と一致するもの）を使う。再学習・再fitはしない。
SisFallのADLとFallを最低1件ずつ渡す。合成の静止Window（重力+z）は自動で1件含まれる。

```sh
python generate_known_io.py \
  --model best_1dcnn_pytorch.pth --scaler scaler.pkl \
  --expected-model-sha256 a7d4589b1542302775eb6fe8734b39adb91e5da086985b000ca587d8d62f7c2f \
  --expected-scaler-sha256 8bc81b30acf398e26d32b4ea03a09e65cf8b7386f4565211ae96914afd4bd513 \
  --sisfall-file <SisFall>/SA01/D01_SA01_R01.txt \
  --sisfall-file <SisFall>/SA01/F01_SA01_R01.txt \
  --atol <値> --rtol <値> --tolerance-rationale "<根拠>" \
  --output known_io.json
```

- 既定はCPUで期待値を計算する。GPUがあればCPUとの差を `cpu_cuda_max_abs_diff` に記録するので、許容誤差の根拠に使う。
- `--atol/--rtol` は提供者が根拠とともに決める。省略するとnullで出力され、照合は「不完全」(終了コード2)になる。
- `FILE:START` で50Hz換算後の開始行を指定できる。省略時、Fallは加速度ノルム最大点を中央、ADLは先頭。

### 2. こちらで照合する

受け取った `known_io.json` を `artifacts/fixtures/` に置き、`main/ai` で実行する。

```sh
uv run python -m app.model_artifacts.known_io artifacts/fixtures/known_io.json
# docker（配置先runtime）で行う場合。fixturesはimageに含まれないためmountする
docker compose run --rm -T --no-deps -v "$PWD/main/ai/artifacts/fixtures:/work:ro" \
  --entrypoint python ai-server -m app.model_artifacts.known_io /work/known_io.json
```

Windowごとに Scaler後・logit・確率を許容誤差で、判定を完全一致で照合する。
終了コードは 0=全件一致、1=不一致、2=fixture不完全（hash違い・許容誤差なし・形式不正）。
不一致時は、ずれた最初の段階で原因を絞る（scaled→Scaler/特徴順、logit→重み/モデル定義、p_fall→後処理）。

### 3. 結果を記録する（人がレビュー付きで行う）

照合ツールはmanifestを変更しない。全件一致したら、PRで次を更新する。

1. manifest `known_io` の `path`・`sha256`（ツールが表示するfixture sha256）・`atol`・`rtol` を埋め、`reproduced: true` にする。
2. `receipt.known_io` と `runtime`（提供者runtime）を更新し、`blockers` から解消した項目を外す。
3. 照合の出力（各Windowの最大誤差・実行runtime）をPRに貼る。

`reproduced: true` で `/health/ready` の `model_compatibility_not_verified` は外れる。
ただしknown_ioが示すのは「提供者と同じ計算ができる」ことまでで、IoT実機の単位・軸が学習データと合うことは別に確認する
（manifest `iot_unit_and_axis_compatibility`）。

## 不足成果物と後続への影響

| 未受領・未確認               | 影響                                        |
| ---------------------------- | ------------------------------------------- |
| 受領済みpth・Scalerの学習run対応確認 | ファイル配置と同じ学習runの証明を区別する |
| 提供者のrelease識別子 | 現状は成果物組のhashによるローカルversionを使用 |
| 既知入出力と許容誤差         | 推論の再現性を確認できない                  |
| 互換runtime                  | 依存version・CPU互換性を固定できない        |
| 特徴列・軸向きと実機の照合   | IoT入力を学習時の入力契約と同一扱いできない |

モデル読込・前処理・推論コードは実装済み。本番の推論Ready化は残る契約・再現性確認とPipeline接続の完了まで行わない。
