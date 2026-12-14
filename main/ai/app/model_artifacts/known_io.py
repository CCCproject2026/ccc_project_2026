"""提供者の known_io fixture を、AI Server の実際の推論経路で照合する。

使い方（main/ai で実行。配置先と同じruntimeで行う）:
  uv run python -m app.model_artifacts.known_io artifacts/fixtures/known_io.json

照合するのは各Windowの Scaler後の値・logit・確率・判定。モデルとScalerは
起動時と同じ InferenceEngine.load（manifest検証・SHA-256照合）で読む。
manifest は変更しない。全件一致しても reproduced=true はレビュー付きで人が設定する。

終了コード: 0=全件一致 / 1=不一致 / 2=fixtureが不完全・形式不正
"""

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np
import torch

from app.core.config import Settings
from app.processing.inference import MANIFEST_PATH, InferenceEngine

FORMAT_VERSION = 1


class FixtureError(Exception):
    """fixture自体の不備。照合結果の不一致とは区別する。"""


def _tolerance(fixture: dict) -> tuple[float, float]:
    atol, rtol = fixture.get("atol"), fixture.get("rtol")
    for name, value in (("atol", atol), ("rtol", rtol)):
        if (
            not isinstance(value, int | float)
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value < 0
        ):
            # 許容誤差は提供者が根拠とともに決める。こちらで既定値を補わない。
            raise FixtureError(f"{name}_missing_or_invalid")
    return float(atol), float(rtol)


def _array(value, shape: tuple[int, ...], name: str) -> np.ndarray:
    try:
        array = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError):
        raise FixtureError(f"{name}_shape_or_value") from None
    if array.shape != shape or not np.isfinite(array).all():
        raise FixtureError(f"{name}_shape_or_value")
    return array


def _diff(actual: np.ndarray, expected: np.ndarray, atol: float, rtol: float):
    ok = bool(np.allclose(actual, expected, atol=atol, rtol=rtol))
    return ok, float(np.max(np.abs(actual - expected)))


def verify(fixture: dict, engine: InferenceEngine, manifest: dict) -> bool:
    if not isinstance(fixture, dict):
        raise FixtureError("fixture_not_object")
    if fixture.get("format_version") != FORMAT_VERSION:
        raise FixtureError("format_version")
    artifacts = manifest["artifacts"]
    if fixture.get("model_sha256") != artifacts["model"]["sha256"]:
        raise FixtureError("model_sha256_not_this_artifact")
    if fixture.get("scaler_sha256") != artifacts["scaler"]["sha256"]:
        raise FixtureError("scaler_sha256_not_this_artifact")
    if fixture.get("threshold") != manifest["output"]["threshold"]:
        raise FixtureError("threshold")
    atol, rtol = _tolerance(fixture)
    cases = fixture.get("cases")
    if not isinstance(cases, list) or not cases:
        raise FixtureError("cases_missing")

    all_ok = True
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise FixtureError(f"case{index}_not_object")
        name = case.get("name", f"case{index}")
        window = _array(case.get("window"), (100, 6), "window").astype(np.float32)
        expected_scaled = _array(
            case.get("expected_scaled_window"), (100, 6), "expected_scaled_window"
        )
        expected_logit = _array(case.get("expected_logit"), (), "expected_logit")
        expected_p = _array(case.get("expected_p_fall"), (), "expected_p_fall")
        expected_result = case.get("expected_result")
        if expected_result not in ("fall", "normal"):
            raise FixtureError("expected_result")

        # 段階ごとに照合し、ずれた場所で原因を絞れるようにする。
        tensor = engine.preprocessor.transform(window)
        scaled = tensor[0].numpy().T.astype(np.float64)
        with torch.inference_mode():
            logit = np.float64(engine.model(tensor)[0, 0].item())
        prediction = engine.predict(window)

        checks = {
            "scaled": _diff(scaled, expected_scaled, atol, rtol),
            "logit": _diff(logit, expected_logit, atol, rtol),
            "p_fall": _diff(np.float64(prediction.p_fall), expected_p, atol, rtol),
        }
        result_ok = prediction.result == expected_result
        case_ok = result_ok and all(ok for ok, _ in checks.values())
        all_ok = all_ok and case_ok
        detail = " ".join(
            f"{stage}={'ok' if ok else 'NG'}(max_abs={diff:.3e})"
            for stage, (ok, diff) in checks.items()
        )
        print(
            f"[{'PASS' if case_ok else 'FAIL'}] {name}: {detail} "
            f"result={prediction.result}/{expected_result}"
        )
    return all_ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="known_io fixture を照合する")
    parser.add_argument("fixture", type=Path)
    args = parser.parse_args(argv)

    raw = args.fixture.read_bytes()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    engine = InferenceEngine.load(Settings.from_env())
    print(f"fixture sha256: {hashlib.sha256(raw).hexdigest()}")
    print(f"model_version: {engine.model_version}")
    print(
        "runtime: "
        f"python={sys.version.split()[0]} torch={torch.__version__} "
        f"numpy={np.__version__}"
    )
    try:
        try:
            fixture = json.loads(raw)
        except ValueError:
            raise FixtureError("json_invalid") from None
        ok = verify(fixture, engine, manifest)
    except FixtureError as error:
        print(f"[INCOMPLETE] fixture: {error}")
        return 2
    print("ALL PASS" if ok else "MISMATCH")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
