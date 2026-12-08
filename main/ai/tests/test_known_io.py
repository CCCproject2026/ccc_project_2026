"""AI-12/AI-13: 提供者の既知入出力（known_io）と実モデル・Scalerの一致確認。

fixtureは提供者が作成・提供するもので、このリポジトリ側で生成しない。
自分のモデル出力を期待値にすると循環し、互換性の証明にならないため。
未受領・成果物未配置の間はskipし、成功扱いにはしない。
"""

import hashlib
import json
import unittest

import numpy as np
import torch

from app.core.config import Settings
from app.processing.inference import AI_ROOT, MANIFEST_PATH, InferenceEngine

FIXTURE_PATH = AI_ROOT / "artifacts/fixtures/known_io.json"
REQUIRED_FIELDS = (
    "model_sha256",
    "scaler_sha256",
    "window",
    "expected_scaled_window",
    "expected_logit",
    "expected_p_fall",
    "expected_result",
    "atol",
    "rtol",
)


def sha256(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(FIXTURE_PATH.exists(), "known_io fixture not received (AI-04)")
class KnownIoReproductionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    def test_fixture_is_complete_and_bound_to_manifest_artifacts(self):
        missing = [k for k in REQUIRED_FIELDS if self.fixture.get(k) is None]
        self.assertEqual(missing, [], "provider fixture has unfilled fields")
        artifacts = self.manifest["artifacts"]
        self.assertEqual(self.fixture["model_sha256"], artifacts["model"]["sha256"])
        self.assertEqual(self.fixture["scaler_sha256"], artifacts["scaler"]["sha256"])

    def test_scaled_window_logit_probability_and_result_match(self):
        artifacts = self.manifest["artifacts"]
        for name in ("model", "scaler"):
            path = AI_ROOT / artifacts[name]["path"]
            if not path.exists():
                self.skipTest(f"{name} artifact is not placed locally")
            if sha256(path) != artifacts[name]["sha256"]:
                self.skipTest(f"local {name} artifact differs from manifest")

        engine = InferenceEngine.load(Settings())
        atol, rtol = self.fixture["atol"], self.fixture["rtol"]
        window = np.asarray(self.fixture["window"], dtype=np.float32)

        tensor = engine.preprocessor.transform(window)
        # 契約: (100,6) をtransform後に転置し (1,6,100)。比較は (100,6) に戻して行う。
        np.testing.assert_allclose(
            tensor[0].T.numpy(),
            np.asarray(self.fixture["expected_scaled_window"], dtype=np.float32),
            rtol=rtol,
            atol=atol,
        )
        with torch.inference_mode():
            logit = engine.model(tensor)[0, 0].item()
        np.testing.assert_allclose(
            logit, self.fixture["expected_logit"], rtol=rtol, atol=atol
        )
        prediction = engine.predict(window)
        np.testing.assert_allclose(
            prediction.p_fall, self.fixture["expected_p_fall"], rtol=rtol, atol=atol
        )
        self.assertEqual(prediction.result, self.fixture["expected_result"])


if __name__ == "__main__":
    unittest.main()
