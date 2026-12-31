"""Tiny real CPU model smoke; no pretrained weights, network, or API providers."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys


def test_model_dependency_compat(tmp_path):
    # A separate interpreter avoids inherited HF import-time state and the
    # endpoint-test fixture's SKIP_MODEL_LOAD=1. Never use for_testing().
    env = os.environ.copy()
    env.pop("SKIP_MODEL_LOAD", None)
    env.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        HF_HOME=str(tmp_path / "hf-cache"),
        TOKENIZERS_PARALLELISM="false",
        OMP_NUM_THREADS="1",
    )
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MODEL_COMPAT_OK" in result.stdout


def _run_fixture(root):
    import numpy as np
    import torch
    import transformers
    import sentence_transformers
    from sentence_transformers import CrossEncoder, SentenceTransformer  # noqa: F401
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import BertConfig, BertModel, PreTrainedTokenizerFast
    from transformers.utils import is_torch_available

    # Running this file directly puts tests/ first on sys.path, not BE/.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.domains.ingest.late_chunk import LateChunkEncoder

    assert is_torch_available(), (torch.__version__, transformers.__version__)
    assert torch.version.cuda is None, "Expected CPU-only torch wheel"
    torch.manual_seed(0)
    vocab = {"[PAD]": 0, "[UNK]": 1, "warmup": 2, "hello": 3, "world": 4}
    tokenizer = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    fast = PreTrainedTokenizerFast(
        tokenizer_object=tokenizer, pad_token="[PAD]", unk_token="[UNK]"
    )
    config = BertConfig(
        vocab_size=len(vocab), hidden_size=16, num_hidden_layers=1,
        num_attention_heads=2, intermediate_size=32, max_position_embeddings=32,
        pad_token_id=0,
    )
    valid = root / "tiny-model"
    valid.mkdir()
    BertModel(config).save_pretrained(valid, safe_serialization=True)
    fast.save_pretrained(valid)
    assert (valid / "model.safetensors").is_file()
    assert not (valid / "pytorch_model.bin").exists()

    encoder = LateChunkEncoder(str(valid), device="cpu", max_length=16, window_overlap=2)
    encoder.warmup()
    assert encoder._warmed and encoder.dim == 16
    vectors = encoder.encode(["hello", "world"])
    assert vectors.shape == (2, 16)
    assert np.isfinite(vectors).all()
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), [1., 1.], atol=1e-6)
    assert not np.allclose(vectors[0], vectors[1])
    spans = encoder.embed_document("hello world", [(0, 5), (6, 11)])
    assert spans.shape == (2, 16) and np.isfinite(spans).all()

    # Valid local config/tokenizer without weights must fail instead of
    # marking the encoder warmed. No pickle or remote fallback is provided.
    missing = root / "missing-weights"
    missing.mkdir()
    config.save_pretrained(missing)
    fast.save_pretrained(missing)
    invalid = LateChunkEncoder(str(missing), device="cpu", max_length=16, window_overlap=2)
    try:
        invalid.warmup()
    except (OSError, ValueError):
        assert not invalid._warmed
    else:
        raise AssertionError("Warmup unexpectedly passed without weights")

    print("MODEL_COMPAT_OK", torch.__version__, transformers.__version__,
          sentence_transformers.__version__, vectors.shape, spans.shape)


if __name__ == "__main__":
    _run_fixture(Path(sys.argv[1]))
