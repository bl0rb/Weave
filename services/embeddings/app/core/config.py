from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_EMBEDDINGS_MODEL = 'intfloat/multilingual-e5-small'
# Hugging Face commit SHA the default model is pinned to: the
# repo's `main` as of this pin. onnx/model.onnx and onnx/tokenizer.json were
# last changed on 2023-09-08 (commit ffdcc22a), so this loads the same bytes
# `main` has served since then -- already stored vectors stay compatible.
# Applies ONLY to DEFAULT_EMBEDDINGS_MODEL; see
# Settings.resolved_model_revision.
DEFAULT_EMBEDDINGS_MODEL_REVISION = '614241f622f53c4eeff9890bdc4f31cfecc418b3'


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    app_name: str = 'Weave Embeddings'

    # --- Model identity --------------------------------------------------
    # The USER-chosen embedding model, not fastembed's own name for it --
    # fastembed==0.8.0's TextEmbedding.list_supported_models() does not
    # list intfloat/multilingual-e5-small at all (only the larger
    # intfloat/multilingual-e5-large is present among the e5 family; see
    # this repo's README "Modellwahl" section for the full experiment).
    # app/services/encoder.py therefore never touches fastembed for this
    # model: it downloads THIS repo's own official ONNX export
    # (huggingface.co/intfloat/multilingual-e5-small, `onnx/model.onnx` +
    # `onnx/tokenizer.json`, authored by intfloat themselves) and runs it
    # directly through onnxruntime, replicating fastembed's own
    # mean-pooling-then-normalize recipe for BERT-family models by hand.
    # Swapping this to a DIFFERENT model only works if that model's HF repo
    # follows the same layout (a BERT-architecture encoder with a
    # `last_hidden_state` output under an `onnx/` subfolder, an
    # XLMRoberta/BERT-style tokenizer.json, and the same "query: "/
    # "passage: " prefix convention) -- e.g. intfloat/multilingual-e5-base
    # or -large. A structurally different model needs code changes in
    # app/services/encoder.py, not just this setting.
    embeddings_model: str = DEFAULT_EMBEDDINGS_MODEL

    # Hugging Face revision (commit SHA, branch or tag) both model files are
    # downloaded from. '' means: DEFAULT_EMBEDDINGS_MODEL_REVISION for the
    # default model, the repo's moving `main` branch for any other model
    # (a pinned SHA of one repo means nothing in another). Pin an
    # overridden model by setting its own commit SHA here. Changing the
    # revision re-downloads into a new cache snapshot.
    embeddings_model_revision: str = ''

    # --- Incoming service auth -------------------------------------------
    # Same fail-closed discipline as every other Weave service's own static
    # service token (Weave-Tools' TOOLS_API_TOKEN, Weave-Retrieval's
    # RETRIEVAL_API_TOKEN, Weave-Runtime's RUNTIME_API_TOKEN, ...): left
    # empty, app/core/auth.py's require_api_token answers 503 to every
    # request that would otherwise need it, rather than silently treating
    # an unset token as "auth disabled". Sent the same way any OpenAI
    # client already sends its own API key -- `Authorization: Bearer
    # <token>` -- so an off-the-shelf OpenAI SDK pointed at this service's
    # base_url needs no special-casing beyond the usual api_key parameter.
    embeddings_api_token: str = ''

    # --- Serving/runtime tuning -------------------------------------------
    # How many (prefixed) texts go into a single onnxruntime forward pass.
    # A request with more inputs than this is split into successive
    # internal batches of at most this size -- response order (by `index`)
    # is unaffected either way, see app/services/encoder.py:Embedder.encode.
    embeddings_batch_size: int = 32

    # onnxruntime intra-op thread count. 0 means "automatic": resolved at
    # load time to os.cpu_count() (see app/services/encoder.py's
    # resolve_thread_count), which is what onnxruntime itself would pick by
    # default -- resolving it ourselves (rather than leaving the ONNX
    # SessionOptions field unset) means /health can report the actual
    # number being used instead of a bare "0".
    embeddings_threads: int = 0

    # Where huggingface_hub caches downloaded model files. '' defers to
    # huggingface_hub's own default resolution (HF_HOME / ~/.cache/
    # huggingface) -- a real deployment should point this at a mounted
    # volume (see Dockerfile/README) so the ~470MB ONNX weights survive a
    # container recreation instead of re-downloading on every restart.
    embeddings_cache_dir: str = ''

    # Hard cap on how many texts a single /v1/embeddings request may carry
    # in its `input` list (a single string input is always exactly 1 and
    # never rejected by this limit). Exceeding it is a 413, not a 400 --
    # this is a size limit on the request, not a malformed request.
    embeddings_max_inputs: int = 256

    # Whether returned vectors are L2-normalized (norm 1) before being sent
    # back. The multilingual-e5 model card recommends normalizing before
    # computing cosine similarity/dot products; pgvector's own `<=>`
    # cosine-distance operator (what Weave-Retrieval's search actually
    # uses, see that repo's app/services/search.py) is scale-invariant and
    # would work either way, but normalized vectors keep a plain dot
    # product equivalent to cosine similarity too, which is the safer
    # default for any consumer that doesn't specifically use `<=>`.
    embeddings_normalize: bool = True

    # --- Concurrency bound (2026-09-22 OOM incident) ----------------------
    # How many /v1/embeddings requests may run encoder.encode() at once.
    # Before this, run_in_threadpool had no bound of its own (Starlette's
    # default pool is 40 threads) -- a burst of concurrent callers (e.g. a
    # Knowledge Celery worker fanning out many release batches at once)
    # could all encode in parallel and OOM this pod (cpu limit 2, memory
    # limit 2560Mi). Default 1 fully serializes encodes; see app/main.py's
    # `_encode_semaphore`.
    embeddings_max_concurrent_requests: int = 1

    # How long a request waits for a free concurrency slot before this
    # service gives up and answers 503 (with Retry-After) instead of
    # piling requests up behind an already-saturated encoder -- see
    # app/main.py's create_embeddings. Must stay below Knowledge's
    # EMBEDDING_REQUEST_TIMEOUT_SECONDS client read timeout.
    embeddings_queue_timeout_seconds: float = 90

    # --- Reserved query lane ----------------------------------------------
    # A search embeds one short query (input_type "query") and has a budget
    # of 2.5 s in Weave-Retrieval; behind a reindex's passage batches in the
    # shared queue above it would wait far longer and search fulltext only.
    # Up to this many small query requests encode beside the shared slots
    # instead. 0 turns the lane off (every request uses the shared queue).
    embeddings_query_max_concurrent: int = Field(1, ge=0)

    # A query request with more inputs than this uses the shared queue: the
    # lane is for searches, not for batches labelled "query".
    embeddings_query_lane_max_inputs: int = Field(8, ge=1)

    # How long a lane request waits for a free lane slot before 503 (with
    # Retry-After: 1). Short on purpose: Weave-Retrieval retries once after
    # 0.2 s within its 2.5 s budget, so two waits must fit into it.
    embeddings_query_queue_timeout_seconds: float = Field(1.0, gt=0)

    def resolved_model_revision(self) -> str | None:
        """Revision passed to hf_hub_download; None means its default, `main`."""
        if self.embeddings_model_revision:
            return self.embeddings_model_revision
        if self.embeddings_model == DEFAULT_EMBEDDINGS_MODEL:
            return DEFAULT_EMBEDDINGS_MODEL_REVISION
        return None


settings = Settings()
