"""known_io fixture を作る提供者用スクリプト（Kaggle等の学習側環境で実行する）。

受領済みの best_1dcnn_pytorch.pth / scaler.pkl を読み、Windowごとに
Scaler後の値・logit・確率・判定を記録する。AI Server のコードは import しない。
同じ計算を別の実装で行うことが照合の意味になるため、ここでは学習コード
（Issue #189 の preprocessing / training）の手順をそのまま書き下ろしている。

再学習・Scalerの再fitはしない。許容誤差（atol/rtol）は値を推測で埋めず、
提供者が根拠とともに引数で渡す。未指定ならnullのまま出力する。

例:
  python generate_known_io.py \
    --model best_1dcnn_pytorch.pth --scaler scaler.pkl \
    --expected-model-sha256 <manifestの値> --expected-scaler-sha256 <manifestの値> \
    --sisfall-file .../SA01/D01_SA01_R01.txt \
    --sisfall-file .../SA01/F01_SA01_R01.txt \
    --output known_io.json
"""

import argparse
import hashlib
import json
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

import joblib
import numpy as np
import sklearn
import torch
import torch.nn as nn

FORMAT_VERSION = 1
WINDOW_SIZE = 100
THRESHOLD = 0.5
# 学習コードの換算係数（SisFall生値 → g / deg/s）と 200Hz → 50Hz の4点平均。
ADXL345_CONV = np.float32((2 * 16) / (2**13))
ITG3200_CONV = np.float32((2 * 2000) / (2**16))
DOWNSAMPLE = 4


class Conv1DNet(nn.Module):
    """Issue #189 training の定義と同じ層・順序（state_dict互換）。"""

    def __init__(self):
        super().__init__()
        self.features = nn.Sequential(
            nn.Conv1d(in_channels=6, out_channels=32, kernel_size=3, padding=1),
            nn.BatchNorm1d(32),
            nn.ReLU(),
            nn.MaxPool1d(kernel_size=2),
            nn.Conv1d(in_channels=32, out_channels=64, kernel_size=3, padding=1),
            nn.BatchNorm1d(64),
            nn.ReLU(),
            nn.MaxPool1d(kernel_size=2),
            nn.Conv1d(in_channels=64, out_channels=128, kernel_size=3, padding=1),
            nn.BatchNorm1d(128),
            nn.ReLU(),
            nn.AdaptiveAvgPool1d(1),
        )
        self.classifier = nn.Sequential(
            nn.Flatten(),
            nn.Linear(128, 64),
            nn.BatchNorm1d(64),
            nn.ReLU(),
            nn.Dropout(0.3),
            nn.Linear(64, 1),
        )

    def forward(self, x):
        return self.classifier(self.features(x))


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load_sisfall_50hz(path: Path) -> np.ndarray:
    """SisFallの1ファイルを、学習時と同じ物理単位・50Hzの (N, 6) にする。"""
    rows = []
    for line in path.read_text(encoding="ascii", errors="replace").splitlines():
        parts = line.strip().rstrip(";").split(",")
        if len(parts) < 6:
            continue
        try:
            rows.append([float(p) for p in parts[:6]])
        except ValueError:
            continue  # 学習コードと同じく、数値にならない行は捨てる
    data = np.asarray(rows, dtype=np.float32).reshape(-1, 6)
    data[:, 0:3] *= ADXL345_CONV
    data[:, 3:6] *= ITG3200_CONV
    n = (data.shape[0] // DOWNSAMPLE) * DOWNSAMPLE
    return data[:n].reshape(-1, DOWNSAMPLE, 6).mean(axis=1)


def pick_start(signal: np.ndarray, is_fall: bool, start: int | None) -> int:
    """指定がなければ、Fallは加速度ノルム最大点を中央に、ADLは先頭を選ぶ。"""
    limit = signal.shape[0] - WINDOW_SIZE
    if limit < 0:
        raise ValueError("signal shorter than one window")
    if start is None:
        if not is_fall:
            return 0
        peak = int(np.argmax(np.linalg.norm(signal[:, 0:3], axis=1)))
        start = peak - WINDOW_SIZE // 2
    return min(max(start, 0), limit)


def static_window() -> np.ndarray:
    """データ不要の参照ケース。静止・重力が+z（1g）の姿勢。"""
    window = np.zeros((WINDOW_SIZE, 6), dtype=np.float32)
    window[:, 2] = 1.0
    return window


def run_model(model, scaler, window: np.ndarray, device: torch.device):
    """学習コードと同じ順序: transform → float32 → 転置 → batch軸 → logit → sigmoid。"""
    scaled = scaler.transform(window).astype(np.float32)
    tensor = torch.from_numpy(np.ascontiguousarray(scaled.T)).unsqueeze(0)
    with torch.no_grad():
        logit = model(tensor.to(device)).float().cpu()
    if tuple(logit.shape) != (1, 1) or not torch.isfinite(logit).all():
        raise ValueError("unexpected model output")
    p_fall = float(torch.sigmoid(logit)[0, 0])
    return scaled, float(logit[0, 0]), p_fall


def floats(array: np.ndarray) -> list:
    # float32 → float64 は正確に表現でき、jsonは往復で値を変えない。
    return np.asarray(array, dtype=np.float32).astype(np.float64).tolist()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--scaler", type=Path, required=True)
    parser.add_argument("--expected-model-sha256", required=True)
    parser.add_argument("--expected-scaler-sha256", required=True)
    parser.add_argument(
        "--sisfall-file",
        action="append",
        default=[],
        help="FILE または FILE:START（50Hz換算後の開始行）。複数指定可",
    )
    parser.add_argument("--atol", type=float, default=None)
    parser.add_argument("--rtol", type=float, default=None)
    parser.add_argument("--tolerance-rationale", default=None)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    model_sha = sha256(args.model)
    scaler_sha = sha256(args.scaler)
    if model_sha != args.expected_model_sha256:
        raise SystemExit(f"model sha256 mismatch: {model_sha}")
    if scaler_sha != args.expected_scaler_sha256:
        raise SystemExit(f"scaler sha256 mismatch: {scaler_sha}")
    if (args.atol is None) != (args.rtol is None):
        raise SystemExit("--atol と --rtol は両方指定するか、両方省略する")

    scaler = joblib.load(args.scaler)
    state = torch.load(args.model, map_location="cpu", weights_only=True)
    models = {}
    devices = [torch.device("cpu")]
    if torch.cuda.is_available():
        devices.append(torch.device("cuda:0"))
    for device in devices:
        model = Conv1DNet().to(device)
        model.load_state_dict(state, strict=True)
        model.eval()
        models[device.type] = (model, device)

    inputs = [("static_gravity_plus_z", {"kind": "synthetic"}, static_window())]
    for spec in args.sisfall_file:
        # 末尾の ":数字" だけを開始行とみなす（Windowsの "C:\..." を壊さない）。
        path_text, sep, start_text = spec.rpartition(":")
        if not sep or not start_text.isdigit():
            path_text, start_text = spec, ""
        path = Path(path_text)
        signal = load_sisfall_50hz(path)
        is_fall = path.name.startswith("F")
        start = pick_start(signal, is_fall, int(start_text) if start_text else None)
        source = {"kind": "sisfall", "file": path.name, "start_row_50hz": start}
        window = signal[start : start + WINDOW_SIZE]
        inputs.append((path.stem, source, window))

    cases = []
    # Scalerは常にCPU(NumPy)で計算するので、差が出るのはモデル部分だけ。
    max_cpu_cuda_diff = {"logit": 0.0, "p_fall": 0.0}
    for name, source, window in inputs:
        window = np.asarray(window, dtype=np.float32)
        if window.shape != (WINDOW_SIZE, 6) or not np.isfinite(window).all():
            raise SystemExit(f"{name}: invalid window")
        model, device = models["cpu"]
        scaled, logit, p_fall = run_model(model, scaler, window, device)
        if "cuda" in models:
            # CPUとGPUの差を記録し、許容誤差を決める根拠にする。
            cuda_model, cuda_device = models["cuda"]
            _, cuda_logit, cuda_p = run_model(cuda_model, scaler, window, cuda_device)
            max_cpu_cuda_diff["logit"] = max(
                max_cpu_cuda_diff["logit"], abs(logit - cuda_logit)
            )
            max_cpu_cuda_diff["p_fall"] = max(
                max_cpu_cuda_diff["p_fall"], abs(p_fall - cuda_p)
            )
        cases.append(
            {
                "name": name,
                "source": source,
                "window": floats(window),
                "expected_scaled_window": floats(scaled),
                "expected_logit": logit,
                "expected_p_fall": p_fall,
                "expected_result": "fall" if p_fall >= THRESHOLD else "normal",
            }
        )

    fixture = {
        "format_version": FORMAT_VERSION,
        "status": "provider_generated",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model_sha256": model_sha,
        "scaler_sha256": scaler_sha,
        "window_shape": [WINDOW_SIZE, 6],
        "feature_order": ["ax", "ay", "az", "gx", "gy", "gz"],
        "units": ["g", "g", "g", "deg/s", "deg/s", "deg/s"],
        "reference_device": "cpu",
        "threshold": THRESHOLD,
        "atol": args.atol,
        "rtol": args.rtol,
        "tolerance_rationale": args.tolerance_rationale,
        "cpu_cuda_max_abs_diff": max_cpu_cuda_diff if "cuda" in models else None,
        "provider_runtime": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "torch": torch.__version__,
            "numpy": np.__version__,
            "scikit_learn": sklearn.__version__,
            "joblib": joblib.__version__,
            "cuda_device": (
                torch.cuda.get_device_name(0) if "cuda" in models else None
            ),
        },
        "cases": cases,
    }
    args.output.write_text(json.dumps(fixture, indent=1) + "\n", encoding="utf-8")
    for case in cases:
        print(
            f"{case['name']}: logit={case['expected_logit']:.6f} "
            f"p_fall={case['expected_p_fall']:.6f} result={case['expected_result']}"
        )
    print(f"wrote {args.output} ({len(cases)} cases)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
