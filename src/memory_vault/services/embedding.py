"""
Embedding service: sentence-transformers models run through onnxruntime.

The default model is all-MiniLM-L6-v2. It loads once on first call and stays in
memory. Runs locally on CPU — no API calls, no data leaving the machine.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from memory_vault.config import settings
from memory_vault.logging_config import error_words

if TYPE_CHECKING:
    from tokenizers import Tokenizer

logger = logging.getLogger(__name__)

MODEL_NAME = settings.embedding_model

_ONNX_FILE = "onnx/model.onnx"
_CONFIG_FILES = {"allow_patterns": ["*.json"], "ignore_patterns": ["onnx/*", "openvino/*"]}
_SUPPORTED_MODULES = {"Transformer", "Pooling", "Normalize"}
_TOKEN_EMBEDDINGS = ("last_hidden_state", "token_embeddings")


class UnsupportedEmbeddingModelError(RuntimeError):
    """EMBEDDING_MODEL names a model this service cannot run faithfully."""


def _model_dir(name: str) -> Path:
    """Local directory holding the model, downloaded first if it is not cached.

    `name` is what sentence-transformers accepts: a local directory, a full
    Hugging Face repo id, or a bare name from the sentence-transformers org.
    """
    from huggingface_hub import hf_hub_download, snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError, RemoteEntryNotFoundError

    if Path(name).is_dir():
        return Path(name)

    repo = name if "/" in name else f"sentence-transformers/{name}"
    try:
        # Cache first, so a model that is already here loads without the network.
        # Without the patterns, the files we never fetch make it count as incomplete.
        cached = Path(snapshot_download(repo, local_files_only=True, **_CONFIG_FILES))
        if (cached / _ONNX_FILE).is_file():
            return cached
    except LocalEntryNotFoundError:
        pass

    # Every file must come from one revision: weights from one and config from
    # another give different vectors without any error. The ONNX file goes last
    # because the check above reads its presence as "this snapshot is complete".
    try:
        snapshot = Path(snapshot_download(repo, **_CONFIG_FILES))
        hf_hub_download(repo, _ONNX_FILE, revision=snapshot.name)
    except RemoteEntryNotFoundError as exc:
        raise UnsupportedEmbeddingModelError(
            f"EMBEDDING_MODEL {name!r} has no {_ONNX_FILE}. Memory Vault runs embeddings "
            f"through onnxruntime and needs a model that ships an ONNX export."
        ) from exc
    except OSError as exc:  # Includes every Hugging Face HTTP and offline error.
        raise RuntimeError(f"Could not download EMBEDDING_MODEL {name!r} ({repo}): {exc}") from exc
    return snapshot


class _OnnxModel:
    """The part of SentenceTransformer this project uses, without torch.

    Reads the model's own sentence-transformers config, and refuses a model it
    would get wrong: a different pooling mode or a skipped prompt still returns
    vectors of the right size, so nothing downstream would notice.
    """

    def __init__(self, name: str) -> None:
        # Official onnxruntime builds send usage events to Microsoft by default.
        # This is read once, while the library loads; its Python switch comes too
        # late for the first event.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        import onnxruntime as ort

        self._name = name
        self._dir = _model_dir(name)

        modules = {m["type"].rsplit(".", 1)[-1]: m["path"] for m in self._config("modules.json")}
        unsupported = sorted(modules.keys() - _SUPPORTED_MODULES)
        if unsupported:
            raise self._unsupported(f"it uses modules this service does not run: {unsupported}")
        if "Pooling" not in modules:
            raise self._unsupported("it has no Pooling module")
        self._cls_pooling = self._pooling_mode(modules["Pooling"]) == "cls"

        extra = self._config("config_sentence_transformers.json", optional=True)
        if extra.get("default_prompt_name"):
            raise self._unsupported("it adds a default prompt to every text")

        # Truncation is a setting on the tokenizer itself, so splitting a query
        # into words needs one of its own or it would lose the end of a long one.
        self.tokenizer = self._load_tokenizer()
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        self._encoder = self._load_tokenizer()
        self._encoder.enable_truncation(self._max_length())
        padding = self._encoder.padding or {}
        self._encoder.enable_padding(
            pad_id=padding.get("pad_id", 0), pad_token=padding.get("pad_token", "[PAD]")
        )

        options = ort.SessionOptions()
        # The arena keeps its peak size for the life of the process, so one file
        # ingest would leave hundreds of MB resident.
        options.enable_cpu_mem_arena = False
        self._session = ort.InferenceSession(
            str(self._require(_ONNX_FILE)), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}
        outputs = [o.name for o in self._session.get_outputs()]
        self._output = next((o for o in _TOKEN_EMBEDDINGS if o in outputs), None)
        if self._output is None:
            raise self._unsupported(f"its ONNX outputs are {outputs}, not token embeddings")

    def _unsupported(self, reason: str) -> UnsupportedEmbeddingModelError:
        return UnsupportedEmbeddingModelError(
            f"EMBEDDING_MODEL {self._name!r} is not supported: {reason}."
        )

    def _require(self, filename: str) -> Path:
        path = self._dir / filename
        if not path.is_file():
            raise self._unsupported(f"it has no {filename}")
        return path

    def _config(self, filename: str, optional: bool = False):
        if optional and not (self._dir / filename).is_file():
            return {}
        return json.loads(self._require(filename).read_text(encoding="utf-8"))

    def _pooling_mode(self, path: str) -> str:
        config = self._config(f"{path}/config.json")
        # sentence-transformers 5 writes one name; older versions wrote a flag per mode.
        modes = config.get("pooling_mode") or [
            key.removeprefix("pooling_mode_").removesuffix("_tokens").removesuffix("_token")
            for key, on in config.items()
            if key.startswith("pooling_mode_") and on is True
        ]
        if isinstance(modes, str):
            modes = [modes]
        if list(modes) not in (["mean"], ["cls"]):
            raise self._unsupported(
                f"its pooling is {modes}, and only mean and cls are implemented"
            )
        return modes[0]

    def _max_length(self) -> int:
        """The same limit sentence-transformers would use.

        Not the truncation stored in tokenizer.json: for the default model that
        says 128, and the real limit is 256.
        """
        limit = self._config("sentence_bert_config.json", optional=True).get("max_seq_length")
        if limit:
            return limit
        tokenizer_limit = self._config("tokenizer_config.json", optional=True).get(
            "model_max_length"
        )
        positions = self._config("config.json", optional=True).get("max_position_embeddings")
        if not tokenizer_limit or not positions:
            raise self._unsupported("its config does not say how long a text can be")
        return int(min(tokenizer_limit, positions))

    def _load_tokenizer(self) -> Tokenizer:
        from tokenizers import Tokenizer
        from tokenizers.pre_tokenizers import Metaspace, Sequence, WhitespaceSplit

        tokenizer = Tokenizer.from_file(str(self._require("tokenizer.json")))
        # transformers splits on whitespace first for these models even when
        # tokenizer.json does not say so. Without it, a trailing newline becomes
        # an extra token and moves the vector.
        if type(tokenizer.model).__name__ == "Unigram" and isinstance(
            tokenizer.pre_tokenizer, Metaspace
        ):
            tokenizer.pre_tokenizer = Sequence([WhitespaceSplit(), tokenizer.pre_tokenizer])
        return tokenizer

    def encode(self, texts: list[str], batch_size: int) -> np.ndarray:
        """L2-normalized vectors, one row per text, in the order given."""
        # Longest first: texts of similar length share a batch, so short ones are
        # not padded out to the longest text in the whole list.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]), reverse=True)
        batches = [
            self._encode_batch([texts[i] for i in order[at : at + batch_size]])
            for at in range(0, len(order), batch_size)
        ]
        vectors = np.concatenate(batches)
        result = np.empty_like(vectors)
        result[order] = vectors
        return result

    def _encode_batch(self, texts: list[str]) -> np.ndarray:
        encodings = self._encoder.encode_batch(texts)
        ids = np.array([e.ids for e in encodings], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        feed = {k: v for k, v in feed.items() if k in self._inputs}
        hidden = self._session.run([self._output], feed)[0]

        if self._cls_pooling:
            pooled = hidden[:, 0]
        else:
            weights = mask[..., None].astype(hidden.dtype)
            pooled = (hidden * weights).sum(axis=1) / weights.sum(axis=1)
        return pooled / np.linalg.norm(pooled, axis=1, keepdims=True)


_model: _OnnxModel | None = None

# Guards construction of the model. Held only while loading, so callers that
# already have a model never queue behind a load.
_load_lock = threading.Lock()

# Held for the duration of every `encode` call. Embedding runs in a worker
# thread on the async paths, so concurrent requests reach the one shared model
# in parallel. onnxruntime allows that, but each run already uses every core, so
# running them side by side would only add memory and contention.
_encode_lock = threading.Lock()


def _get_model() -> _OnnxModel:
    """Load the model once, reuse on subsequent calls."""
    global _model
    # Fast path: no lock once the model exists, which is every call but the
    # first. The assignment below is atomic, so a reader either sees None or a
    # fully constructed model.
    if _model is not None:
        return _model

    with _load_lock:
        # Re-check under the lock: another thread may have loaded it while this
        # one waited, and constructing a second model wastes time and memory.
        if _model is None:
            logger.info("Loading embedding model: %s", settings.embedding_model)
            try:
                model = _OnnxModel(settings.embedding_model)
            except Exception as e:
                # The words stay, as for an error at start: they say what to
                # change in the settings, and loading takes no caller's text.
                logger.error(
                    "Failed to load embedding model %s: %s",
                    settings.embedding_model,
                    error_words(e),
                )
                raise
            logger.info("Model loaded — dimensions=%d", settings.embedding_dimensions)
            _model = model
        return _model


def tokenize(text: str) -> list[str]:
    """Split text into the model's subword tokens: no special tokens, no truncation."""
    return _get_model().tokenizer.encode(text, add_special_tokens=False).tokens


def embed(text: str) -> list[float]:
    """Embed a single text string. Returns a list of floats (384-d)."""
    return embed_batch([text])[0]


def embed_batch(
    texts: list[str],
    batch_size: int | None = None,
) -> list[list[float]]:
    """Embed a list of texts. Processes in chunks of batch_size."""
    if not texts:
        return []
    model = _get_model()
    with _encode_lock:
        vectors = model.encode(texts, batch_size or settings.embedding_batch_size)
    return vectors.tolist()
