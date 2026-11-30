from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RetrievalProviderAdminResponse(BaseModel):
    embedding_provider: str
    embedding_base_url: str
    embedding_model: str
    embedding_dimension: int
    embedding_batch_size: int
    embedding_has_api_key: bool
    embedding_key_source: str
    rerank_provider: str
    rerank_base_url: str
    rerank_model: str
    rerank_max_documents: int
    rerank_batch_size: int
    rerank_threads: int
    rerank_has_api_key: bool
    rerank_key_source: str
    semantic_weight: float
    lexical_weight: float
    search_top_k: int | None = None
    search_final_k: int | None = None
    updated_at: datetime | None
    reindex_started: bool = False
    # Saved, but the re-embedding did not start (Knowledge unreachable, or a
    # run already in progress): the guided flow offers to start it.
    reindex_error: str | None = None


class RetrievalProviderUpdateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    embedding_provider: str = Field(default='fake', max_length=32)
    embedding_base_url: str = Field(default='', max_length=1024)
    embedding_model: str = Field(default='fake-embed', max_length=255)
    embedding_dimension: int = Field(default=1536, ge=1, le=8192)
    embedding_batch_size: int = Field(default=64, ge=1, le=512)
    embedding_api_key: str | None = Field(default=None, max_length=8192)
    clear_embedding_api_key: bool = False
    rerank_provider: str = Field(default='none', max_length=32)
    rerank_base_url: str = Field(default='', max_length=1024)
    rerank_model: str = Field(default='', max_length=255)
    rerank_max_documents: int = Field(default=50, ge=1, le=500)
    rerank_batch_size: int = Field(default=16, ge=1, le=256)
    rerank_threads: int = Field(default=4, ge=1, le=64)
    rerank_api_key: str | None = Field(default=None, max_length=8192)
    clear_rerank_api_key: bool = False
    confirm_reindex: bool = False
    semantic_weight: float = Field(default=0.5, ge=0, le=1)
    lexical_weight: float = Field(default=0.5, ge=0, le=1)
    # None = Weave-Retrieval's own SEARCH_TOP_K / SEARCH_FINAL_K. Same bounds
    # as that service's SearchRequest.top_k / final_k.
    search_top_k: int | None = Field(default=None, ge=1, le=200)
    search_final_k: int | None = Field(default=None, ge=1, le=200)

    @model_validator(mode='after')
    def validate_weights(self) -> 'RetrievalProviderUpdateRequest':
        if abs((self.semantic_weight + self.lexical_weight) - 1.0) > 0.001:
            raise ValueError('semantic_weight and lexical_weight must add up to 1')
        if self.rerank_provider == 'api' and (not self.rerank_base_url.strip() or not self.rerank_model.strip()):
            raise ValueError('rerank_base_url and rerank_model are required when reranking is enabled')
        # final_k alone would be silently clamped by Retrieval to its env
        # SEARCH_TOP_K, which Ingest cannot see -- so it needs an explicit top_k.
        if self.search_final_k is not None and self.search_top_k is None:
            raise ValueError('search_final_k requires search_top_k')
        if self.search_top_k is not None and self.search_final_k is not None and self.search_final_k > self.search_top_k:
            raise ValueError('search_final_k must be less than or equal to search_top_k')
        return self


class ReindexStartRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # Only documents whose chunks or cards are not on the configured model yet.
    only_stale: bool = False


class ReindexStartResponse(BaseModel):
    started: bool
    task_id: str | None = None


class ReindexRun(BaseModel):
    # idle (never run), queued, running, stalled (orphaned, may be restarted) or done.
    phase: str = 'idle'
    only_stale: bool = False
    model: str | None = None
    requested_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    total: int = 0
    processed: int = 0
    failed: int = 0
    # What aborted the run, e.g. an unusable embedding provider.
    error: str | None = None


class ReindexStatusResponse(BaseModel):
    total: int
    by_status: dict[str, int]
    newest_updated_at: datetime | None = None
    # Counted by Weave-Knowledge from the data; None from an older Knowledge.
    model: str | None = None
    documents_stale: int | None = None
    chunks_total: int | None = None
    chunks_current: int | None = None
    cards_total: int | None = None
    cards_current: int | None = None
    cards_stale_by_collection: dict[str, int] = Field(default_factory=dict)
    # Whether the last complete full run used the configured provider,
    # endpoint and model; None = no such run recorded. Catches a provider
    # change under an unchanged model name, which the counts cannot see.
    full_run_current: bool | None = None
    run: ReindexRun | None = None


class RetrievalProviderInternalResponse(BaseModel):
    embedding_provider: str
    embedding_base_url: str
    embedding_model: str
    embedding_dimension: int
    embedding_batch_size: int
    embedding_api_key: str = ''
    rerank_provider: str
    rerank_base_url: str
    rerank_model: str
    rerank_max_documents: int
    rerank_batch_size: int
    rerank_threads: int
    rerank_api_key: str = ''
    semantic_weight: float
    lexical_weight: float
    search_top_k: int | None = None
    search_final_k: int | None = None
    updated_at: datetime | None
