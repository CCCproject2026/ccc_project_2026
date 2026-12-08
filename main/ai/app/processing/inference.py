"""受領済みモデルのCPU推論。Device・時系列・送達の判定は呼出元が担う。"""

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch

from app.core.config import Settings
from app.model_artifacts.loader import load_model
from app.processing.preprocessing import FEATURE_ORDER, WindowPreprocessor

AI_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = AI_ROOT / "artifacts/model_manifest.json"


@dataclass(frozen=True, slots=True)
class Prediction:
    p_fall: float
    result: str
    model_version: str


class ModelFailure(Exception):
    """モデル側の障害。入力Windowの不良（ValueError）と区別して数える。

    structural=Trueは出力shape/dtype等の構造不一致で、即時に非Ready・終了の対象。
    """

    def __init__(self, code: str, *, structural: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.structural = structural


class InferenceEngine:
    def __init__(
        self,
        model,
        preprocessor: WindowPreprocessor,
        version: str,
        *,
        compatibility_verified: bool = False,
    ):
        self.model = model
        self.preprocessor = preprocessor
        self.model_version = version
        # known_ioによる意味的互換性の確認済みか。manifestで人が確定させる値。
        self.compatibility_verified = compatibility_verified

    @classmethod
    def load(cls, settings: Settings):
        """MQTT開始前に一度だけロード。不一致・欠落は起動失敗とする。"""
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        version = manifest["model_version"]
        if not isinstance(version, str) or not version:
            raise ValueError("model_version_missing")
        if settings.model_version and settings.model_version != version:
            raise ValueError("model_version_mismatch")
        inp, out = manifest["input"], manifest["output"]
        if (
            manifest["manifest_version"] != 1
            or inp["raw_window_shape"] != [100, 6]
            or inp["feature_order"] != list(FEATURE_ORDER)
            or inp["units_from_provider_code"] != ["g"] * 3 + ["deg/s"] * 3
            or inp["tensor_shape"] != [1, 6, 100]
            or inp["tensor_layout"] != "NCL"
            or inp["tensor_dtype"] != "float32"
            or inp["raw_dtype"] != "float32"
            or inp["sampling_rate_hz"] != settings.sampling_rate
            or inp["window_size"] != settings.window_size
            or out["shape"] != [1, 1]
            or out["kind"] != "binary_fall_logit"
            or out["dtype_expected"] != "float32"
            or out["labels"] != {"0": "normal", "1": "fall"}
            or out["fall_label"] != 1
            or out["fall_output_index"] != 0
            or out["probability_transform"] != "sigmoid_once"
            or out["threshold"] != settings.inference_threshold
            or out["comparison"] != ">="
        ):
            raise ValueError("model_contract_mismatch")
        if (
            manifest["artifacts"]["model"]["format_from_provider_code"]
            != "pytorch_state_dict"
            or manifest["artifacts"]["scaler"]["format_from_provider_code"] != "joblib"
            or manifest["artifacts"]["model_class"]["symbol"] != "Conv1DNet"
        ):
            raise ValueError("model_artifact_format")

        def artifact(name, override):
            entry = manifest["artifacts"][name]
            path = Path(override or entry["path"])
            if not path.is_absolute():
                path = AI_ROOT / path
            return path, entry["sha256"]

        model_path, model_hash = artifact("model", settings.model_path)
        scaler_path, scaler_hash = artifact("scaler", settings.scaler_path)
        model = load_model(model_path, expected_sha256=model_hash)
        preprocessor = WindowPreprocessor.load(scaler_path, expected_sha256=scaler_hash)
        known_io = manifest.get("known_io") or {}
        return cls(
            model,
            preprocessor,
            version,
            compatibility_verified=known_io.get("reproduced") is True,
        )

    def smoke_test(self) -> None:
        """起動時の構造確認（設計04 §3-7）。shape・dtype・有限性・確率範囲だけを見る。

        静止姿勢相当の合成Windowで最後まで通す。意味的互換性の証明ではない
        （それはknown_ioの照合で確認し、compatibility_verifiedで表す）。
        """
        window = np.zeros((100, 6), dtype=np.float32)
        window[:, 2] = 1.0  # az = 1g
        self.predict(window)

    def predict(self, values) -> Prediction:
        """検証済み50Hz・物理単位の100×6 Windowを受け取る。"""
        # 前処理の失敗は入力Windowの問題（ValueError）。モデル障害とは数えない。
        tensor = self.preprocessor.transform(values)
        with torch.inference_mode():
            try:
                output = self.model(tensor)
            except Exception:
                raise ModelFailure("model_forward_error") from None
            if (
                not isinstance(output, torch.Tensor)
                or tuple(output.shape) != (1, 1)
                or output.dtype != torch.float32
            ):
                raise ModelFailure("model_output_structure", structural=True)
            if not torch.isfinite(output).all().item():
                raise ModelFailure("model_output_nonfinite")
            probability = torch.sigmoid(output)[0, 0].item()
        if not 0.0 <= probability <= 1.0:
            raise ModelFailure("model_probability_invalid")
        return Prediction(
            p_fall=probability,
            result="fall" if probability >= 0.5 else "normal",
            model_version=self.model_version,
        )
