"""The onnxruntime embedder reproduces sentence-transformers, or refuses.

`data/reference_embeddings.json` was generated with sentence-transformers and
torch, the versions named in the file. Stored embeddings came from that
implementation, so drifting from it would quietly degrade search on every
existing install.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from huggingface_hub.constants import HF_HOME

from memory_vault.services import embedding
from memory_vault.services.search import _extract_key_terms

_DATA = json.loads(
    (Path(__file__).parent / "data" / "reference_embeddings.json").read_text(encoding="utf-8")
)
REFERENCE = _DATA["cases"]
CLS_REFERENCE = _DATA["cls_pooling"]


def test_vectors_match_sentence_transformers():
    """One batch, so padding and the longest-first reordering are covered too."""
    got = np.array(embedding.embed_batch([c["text"] for c in REFERENCE], batch_size=2))
    want = np.array([c["vector"] for c in REFERENCE])
    np.testing.assert_allclose(got, want, atol=1e-5)


@pytest.mark.parametrize("case", REFERENCE, ids=range(len(REFERENCE)))
def test_tokens_match_sentence_transformers(case):
    assert embedding.tokenize(case["text"]) == case["tokens"]


def test_key_terms_survive_past_the_truncation_limit():
    assert "zebra" in _extract_key_terms("lorem " * 400 + "zebra")


@pytest.mark.skipif(sys.platform != "linux", reason="checks the Linux location")
def test_onnxruntime_telemetry_is_off(tmp_path):
    """With telemetry on, onnxruntime stores a device ID and an event queue here."""
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    env |= {"HF_HOME": HF_HOME, "HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "cache")}
    result = subprocess.run(
        [sys.executable, "-c", "from memory_vault.services.embedding import embed; embed('hello')"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.rglob("*onnxruntime*"))


def test_startup_and_embedding_do_not_import_torch():
    """spaCy imports torch whenever it is installed, so this stops before extraction."""
    code = (
        "import sys\n"
        "import memory_vault.mcp.server\n"
        "from memory_vault.services.embedding import embed\n"
        "embed('hello')\n"
        "heavy = {'torch', 'transformers', 'sentence_transformers'} & sys.modules.keys()\n"
        "assert not heavy, heavy\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def local_model(tmp_path):
    """A copy of the default model in a plain directory, free to be broken."""
    source = embedding._model_dir(embedding.MODEL_NAME)
    for filename in (
        "modules.json",
        "config.json",
        "1_Pooling/config.json",
        "sentence_bert_config.json",
        "tokenizer_config.json",
        "tokenizer.json",
    ):
        target = tmp_path / filename
        target.parent.mkdir(exist_ok=True)
        shutil.copy(source / filename, target)
    # Linked, not copied: it is 90 MB and no test edits it.
    (tmp_path / "onnx").mkdir()
    (tmp_path / "onnx" / "model.onnx").symlink_to((source / "onnx" / "model.onnx").resolve())
    return tmp_path


def _rewrite(path: Path, change) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def _use_cls_flags(config):
    config["pooling_mode_mean_tokens"] = False
    config["pooling_mode_cls_token"] = True


def _use_cls_name(config):
    """The format sentence-transformers 5 writes."""
    config.clear()
    config.update(embedding_dimension=384, pooling_mode="cls", include_prompt=True)


@pytest.mark.parametrize("change", [_use_cls_flags, _use_cls_name])
def test_cls_pooling_matches_sentence_transformers(local_model, change):
    _rewrite(local_model / "1_Pooling" / "config.json", change)
    vector = embedding._OnnxModel(str(local_model)).encode([CLS_REFERENCE["text"]], 1)[0]
    np.testing.assert_allclose(vector, CLS_REFERENCE["vector"], atol=1e-5)


def test_length_limit_falls_back_to_the_model_config(local_model):
    """sentence-transformers 5 no longer writes max_seq_length."""
    (local_model / "sentence_bert_config.json").unlink()
    _rewrite(local_model / "tokenizer_config.json", lambda c: c.update(model_max_length=300))
    assert embedding._OnnxModel(str(local_model))._encoder.truncation["max_length"] == 300


@pytest.mark.parametrize(
    ("filename", "change", "reason"),
    [
        ("1_Pooling/config.json", lambda c: c.update(pooling_mode_max_tokens=True), "pooling"),
        ("modules.json", lambda m: m.append({"path": "3_Dense", "type": "x.Dense"}), "Dense"),
        ("modules.json", lambda m: m.pop(1), "no Pooling"),
    ],
)
def test_a_model_it_would_get_wrong_is_refused(local_model, filename, change, reason):
    _rewrite(local_model / filename, change)
    with pytest.raises(embedding.UnsupportedEmbeddingModelError, match=reason):
        embedding._OnnxModel(str(local_model))


def test_a_default_prompt_is_refused(local_model):
    (local_model / "config_sentence_transformers.json").write_text(
        json.dumps({"prompts": {"passage": "passage: "}, "default_prompt_name": "passage"})
    )
    with pytest.raises(embedding.UnsupportedEmbeddingModelError, match="default prompt"):
        embedding._OnnxModel(str(local_model))


def test_a_local_model_without_an_onnx_file_is_refused(local_model):
    (local_model / "onnx" / "model.onnx").unlink()
    with pytest.raises(embedding.UnsupportedEmbeddingModelError, match="onnx/model.onnx"):
        embedding._OnnxModel(str(local_model))


def test_the_cached_model_loads_without_the_hub(monkeypatch):
    """huggingface_hub knows this cache is partial: the repo has files we never fetch."""
    import huggingface_hub
    from huggingface_hub.errors import CachedRepoTreeNotFoundError

    name = "sentence-transformers/all-MiniLM-L6-v2"
    cached = embedding._model_dir(name)
    try:
        listed = {f.path for f in huggingface_hub.get_cached_repo_tree(name)}
    except CachedRepoTreeNotFoundError:
        # A cache from an older huggingface_hub has no file list; this adds it.
        huggingface_hub.snapshot_download(name, allow_patterns=["*.json"])
        cached = embedding._model_dir(name)
        listed = {f.path for f in huggingface_hub.get_cached_repo_tree(name)}
    assert any(not (cached / path).exists() for path in listed)

    real, lookups = huggingface_hub.snapshot_download, []

    def snapshot_download(*args, **kwargs):
        lookups.append(kwargs.get("local_files_only", False))
        return real(*args, **kwargs)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    assert embedding._model_dir(name) == cached
    assert lookups == [True]


class TestDownloads:
    """The Hugging Face cache an upgraded install already has holds no ONNX file."""

    @pytest.fixture
    def hub(self, tmp_path, monkeypatch):
        """A fake hub: `old` is cached without weights, `new` is what main is now."""
        import huggingface_hub

        old, new = tmp_path / "old", tmp_path / "new"
        old.mkdir()
        new.mkdir()
        calls: list[tuple] = []

        def snapshot_download(repo, local_files_only=False, **kwargs):
            calls.append(("snapshot", repo, local_files_only))
            return str(old if local_files_only else new)

        def hf_hub_download(repo, filename, revision):
            calls.append(("file", filename, revision))
            (new / "onnx").mkdir()
            (new / filename).touch()

        monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
        monkeypatch.setattr(huggingface_hub, "hf_hub_download", hf_hub_download)
        return old, new, calls

    def test_a_cached_model_does_not_touch_the_network(self, hub):
        old, _, calls = hub
        (old / "onnx").mkdir()
        (old / "onnx" / "model.onnx").touch()
        assert embedding._model_dir("some-model") == old
        assert calls == [("snapshot", "sentence-transformers/some-model", True)]

    def test_weights_and_config_come_from_one_revision(self, hub):
        _, new, calls = hub
        assert embedding._model_dir("org/some-model") == new
        assert calls[-1] == ("file", "onnx/model.onnx", new.name)

    def test_a_repo_without_an_onnx_file_is_refused(self, hub, monkeypatch):
        import huggingface_hub
        from huggingface_hub.errors import RemoteEntryNotFoundError

        def not_found(*args, **kwargs):
            raise RemoteEntryNotFoundError.__new__(RemoteEntryNotFoundError)

        monkeypatch.setattr(huggingface_hub, "hf_hub_download", not_found)
        with pytest.raises(embedding.UnsupportedEmbeddingModelError, match="org/some-model"):
            embedding._model_dir("org/some-model")

    def test_being_offline_names_the_model_and_the_setting(self, hub, monkeypatch):
        import huggingface_hub
        from huggingface_hub.errors import LocalEntryNotFoundError

        def offline(*args, **kwargs):
            raise LocalEntryNotFoundError("cannot reach the hub")

        monkeypatch.setattr(huggingface_hub, "hf_hub_download", offline)
        with pytest.raises(RuntimeError, match="download EMBEDDING_MODEL 'org/some-model'"):
            embedding._model_dir("org/some-model")
