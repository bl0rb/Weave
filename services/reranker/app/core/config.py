"""Runtime configuration for the reranker service, read from the process
environment (optionally via a local .env file) through pydantic-settings.

Every RERANKER_* variable here is deployment-level, not request-level -- a
setting a caller can influence per request (top_n, the `model` name a
HttpReranker-shaped caller happens to send, ...) lives in the request/
response schemas (app/schemas/rerank.py) instead.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_RERANKER_MODEL = 'onnx-community/gte-multilingual-reranker-base'
# Hugging Face commit SHA the default model is pinned to: the
# repo's `main` as of this pin and the snapshot this service has been
# loading (tokenizer.json and onnx/model_int8.onnx last changed 2024-08-15).
# Applies ONLY to DEFAULT_RERANKER_MODEL; see Settings.resolved_model_revision.
DEFAULT_RERANKER_MODEL_REVISION = 'ee64367e35a2db0da46bb6497e13a18f8bd585cb'


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    # --- Model identity & where its weights are cached on disk ------------
    # Hugging Face repo the ONNX graph and tokenizer.json are downloaded
    # from (app/services/model.py). The default is onnx-community's export
    # of Alibaba-NLP/gte-multilingual-reranker-base (Apache-2.0, 306M,
    # multilingual incl. German); the original repo ships no ONNX. Any
    # cross-encoder repo with a single-logit ONNX graph and a root
    # tokenizer.json works, e.g. onnx-community/bge-reranker-v2-m3-ONNX.
    reranker_model: str = DEFAULT_RERANKER_MODEL
    # Hugging Face revision (commit SHA, branch or tag) both files are
    # downloaded from. '' means: DEFAULT_RERANKER_MODEL_REVISION for the
    # default model, the repo's moving `main` branch for any other model
    # (a pinned SHA of one repo means nothing in another). Pin an
    # overridden model by setting its own commit SHA here. Changing the
    # revision re-downloads into a new cache snapshot.
    reranker_model_revision: str = ''
    # Path of the ONNX file inside that repo. The int8 export is ~341 MB
    # instead of ~1.26 GB (onnx/model.onnx) and several times faster on CPU.
    reranker_onnx_file: str = 'onnx/model_int8.onnx'
    reranker_cache_dir: str = './.cache'

    # --- Incoming request auth ---------------------------------------------
    # Fail-closed, same discipline as every other Weave service's own
    # static service token (Weave-Retrieval's RETRIEVAL_API_TOKEN,
    # Weave-Tools' TOOLS_API_TOKEN, ...): left empty, POST /rerank answers
    # 503 for every request rather than silently accepting any -- or no --
    # Authorization header as a match. GET /health is deliberately exempt
    # (see app/main.py) -- a liveness probe carries no bearer token.
    reranker_api_token: str = ''

    # --- CPU inference tuning -----------------------------------------------
    # Pairs per onnxruntime forward pass (app/services/model.py). Larger
    # batches amortize per-call overhead a little, but the model is
    # CPU-bound on the forward pass itself either way.
    reranker_batch_size: int = 16
    # onnxruntime intra_op_num_threads (app/services/model.py). Left well under
    # this host's full core count on purpose: one reranker process sharing
    # a box with other Weave services (or several reranker replicas on one
    # box) should not each claim every core for itself.
    reranker_threads: int = 4

    # --- The one guardrail that actually matters for a cross-encoder: it
    # scores query+document PAIRS one at a time, so cost is O(n) in the
    # document count with no way to batch it away like a bi-encoder
    # embedding call can (see README's measured-latency table).
    reranker_max_documents: int = 50

    # --- Concurrency and queue wait (app/api/rerank.py) -------------------
    # How many requests score at once. One: each scoring already uses
    # RERANKER_THREADS cores of one CPU-bound onnxruntime session.
    reranker_max_concurrent: int = Field(1, ge=1)
    # How long a request waits for a free scoring slot before 503 +
    # Retry-After. Must leave Weave-Retrieval's retry window: its
    # HttpReranker has 3.5 s per call and retries a 503 once after 0.2 s if
    # at least 1.0 s is left -- 1.5 + 0.2 + 1.0 fits. A wait longer than
    # the caller's budget only scores answers nobody receives.
    reranker_queue_wait_seconds: float = Field(1.5, gt=0)

    def resolved_model_revision(self) -> str | None:
        """Revision passed to hf_hub_download; None means its default, `main`."""
        if self.reranker_model_revision:
            return self.reranker_model_revision
        if self.reranker_model == DEFAULT_RERANKER_MODEL:
            return DEFAULT_RERANKER_MODEL_REVISION
        return None


settings = Settings()
