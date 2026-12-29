from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore', hide_input_in_errors=True)

    app_name: str = 'Weave Runtime'
    runtime_chat_max_concurrent: int = Field(256, ge=1)

    # --- Incoming service auth (see app/core/auth.py). Bearer token every
    # caller of THIS service (Weave-API's gateway today) must present in
    # `Authorization: Bearer <...>` -- ADR-0002's "Bearer-Token (wie in
    # PaddleDoc)" pattern for machine callers, same fail-closed default as
    # Weave-Retrieval's RETRIEVAL_API_TOKEN: left empty, every
    # service-authenticated route answers 503 (misconfiguration) rather than
    # silently accepting an empty bearer token as a match (see auth.py's
    # docstring) -- a real deployment MUST set this.
    runtime_api_token: str = ''
    # Weave-Ingest's own token: accepted on GET /internal/bot-configs
    # only (app/core/auth.py `require_ingest_token`), where
    # runtime_api_token above is refused.
    ingest_runtime_token: str = ''

    # --- Outgoing call to Weave-Retrieval (app/services/retrieval_client.py).
    # Weave-Runtime is the CALLER here: retrieval_api_token is the token
    # THIS service presents to Weave-Retrieval (RUNTIME_RETRIEVAL_TOKEN
    # there: /search, /collections, /memory only),
    # a completely different credential from runtime_api_token above (that
    # one authenticates callers OF this service; this one authenticates this
    # service AS a caller of another). Default host:port matches
    # Weave-Retrieval's own conventional local-dev port.
    retrieval_base_url: str = 'http://localhost:8002'
    retrieval_api_token: str = ''
    retrieval_timeout_seconds: float = 10.0
    # Timeout of the combined knowledge-memory call (ADR-0009 §10d: ranking,
    # cards, focused search and possibly the plain fallback search in one
    # request, so up to about three searches). None = twice
    # retrieval_timeout_seconds. A timeout there is followed by a plain
    # search, so a too-tight value costs the user both waits.
    retrieval_memory_timeout_seconds: float | None = None
    # Runtime-wide fallback for `bot.guard.min_score` (app/schemas/bot.py):
    # the minimum rerank score a retrieved chunk needs to reach the LLM,
    # used for every bot that leaves its own `guard.min_score` unset. None
    # = no threshold. Meaningful only once Weave-Retrieval actually reranks
    # (RERANK_PROVIDER=api there); chunks without a rerank score always pass.
    guard_default_min_score: float | None = None
    # Runtime-wide default for `bot.retrieval.query_rewrite` (app/schemas/
    # bot.py): condense the latest message plus history into a standalone
    # search query before retrieval. Costs one small LLM call per turn
    # that HAS history. On by default so a follow-up ("Und welche
    # Ausnahmen gelten dafür?") searches for what it refers to; a bot opts
    # out with `retrieval.query_rewrite: false`.
    # `retrieval_query_rewrite_history_turns` caps how many of the most
    # recent turns the rewrite prompt sees.
    retrieval_query_rewrite_default: bool = True
    retrieval_query_rewrite_history_turns: int = 6
    # Runtime-wide default for `bot.suggestions` (app/schemas/bot.py): after
    # a sourced answer, one extra LLM call proposes follow-up questions whose
    # answer is in that turn's retrieved passages (ChatTrace.suggestions,
    # app/services/chat.py's `_suggestions`). Off by default: ungrounded
    # follow-ups often asked for what the knowledge base does not hold. A
    # bot opts in with `suggestions: true` (env CHAT_SUGGESTIONS_DEFAULT).
    chat_suggestions_default: bool = False
    # How long a turn waits for that call. The closing `trace`/`sources`/
    # `done` events wait for it, and Weave-API saves the answer only on
    # `done` -- so it stays far below `llm_timeout_seconds` and its retries.
    # A call still running at the deadline only drops the suggestions.
    # 12s rather than 8s: the prompt carries up to ~12k characters of
    # retrieved passages since the follow-ups are grounded in them.
    chat_suggestions_timeout_seconds: float = 12.0
    # Answer format guidance (app/services/chat.py's
    # `_ANSWER_FORMAT_INSTRUCTION`): short direct answer first, then short
    # paragraphs or Markdown lists, appended to every non-n8n bot's system
    # prompt. The bot's own prompt still wins where it says otherwise.
    # `bot.answer_max_words` is added independently of this switch (env
    # CHAT_ANSWER_FORMAT_DEFAULT).
    chat_answer_format_default: bool = True

    # --- LLM provider abstraction (app/services/llm.py). 'fake' is a
    # deterministic, dependency-free provider so local
    # dev and the pytest suite never need a real LLM API key or outbound
    # network access, exactly like every other Weave backend's 'fake'
    # embedding/rerank provider default (see e.g. Weave-Retrieval's
    # EMBEDDING_PROVIDER/RERANK_PROVIDER).
    llm_provider: str = 'fake'
    llm_base_url: str = ''
    llm_api_key: str = ''
    llm_default_model: str = ''
    # LLM generation is the slowest hop in the chat pipeline (an actual
    # model call, possibly with tool use), so it gets a much longer budget
    # than the retrieval call above.
    llm_timeout_seconds: float = 60.0
    llm_stream_include_usage: bool = True

    # Optional central control plane owned by Weave-Ingest. Both values must
    # be set together. When unset, the existing environment/bot-YAML provider
    # behavior remains available for isolated development.
    chat_config_base_url: str = ''
    chat_config_service_token: str = ''
    chat_config_timeout_seconds: float = 5.0

    # --- Streaming keepalive (see app/services/chat.py's
    # `_stream_deferred_n8n`, app/api/internal.py). How often, at most, an
    # otherwise-silent POST /internal/chat/stream response emits an SSE
    # comment line (`': keepalive\n\n'`, never a `ChatStreamEvent` -- see
    # `chat.Keepalive`'s own docstring) while a deferred n8n-provider bot
    # turn is still waiting for its next event from n8n. Exists because a
    # bot's own `n8n.timeout_seconds` (app/schemas/bot.py's N8nConfig,
    # default 120s, and per contracts/n8n-flow.md rateable up to hours for
    # a long agent run) is an IDLE budget for the n8n call itself, not a
    # promise that SOME byte crosses this response's own wire that often --
    # without a keepalive, every hop between here and an eventual browser
    # (this service's own reverse proxy, Weave-API's gateway, any load
    # balancer in front of either) is free to decide the connection is dead
    # and close it long before n8n's own flow actually finishes. Must stay
    # comfortably below the SHORTEST read timeout any such hop enforces on
    # this response -- Weave-API's own streaming client reads it with
    # chat_read_timeout_seconds (default 900s, see that service's own
    # app/core/config.py); the keepalive matters for proxies and load
    # balancers with shorter idle timeouts.
    stream_keepalive_seconds: float = 5.0

    # --- Intent router (app/services/router.py, used by bot_graph.py).
    # 'rules': a deterministic, dependency-free keyword/heuristic classifier.
    # 'llm': delegates the classification itself to llm_provider. Plain str
    # rather than a Literal/enum -- same looseness as the provider settings
    # above; an unrecognised value is that later stage's own concern to
    # reject, not something this settings object needs to gate.
    router_mode: str = 'rules'

    # --- Knowledge memory (ADR-0009). Shared with Weave-Knowledge through
    # weave.yaml; Runtime only asks "not 'off'": overview questions then get
    # the 'overview' intent and are answered from Weave-Retrieval's
    # /api/v1/memory, falling back to the regular chunk search.
    knowledge_memory_mode: str = 'off'

    # --- Delegation tokens (see app/services/delegation.py,
    # contracts/n8n-flow.md). How Weave-Runtime lends an external agent
    # (n8n today, any MCP client tomorrow) the EXACT read-scope of the human
    # who is currently asking a question, for a short, signed window -- see
    # that module's own docstring for the full token contract. Must be
    # IDENTICAL to Weave-Tools' own WEAVE_DELEGATION_SECRET (the verifier
    # side of this same shared secret) and is held by NO other party -- never
    # by n8n, see weave_n8n_webhook_secret below -- left empty, `mint_delegation_token`
    # refuses to issue a token at all (a hard failure, never a silently
    # unsigned one -- see that function's own docstring); there is no
    # request-time code path in this service that can turn an unconfigured
    # secret into a 503 the way `require_service_token` does for
    # RUNTIME_API_TOKEN, since minting only ever happens deep inside one
    # specific bot's n8n turn, not on every request.
    weave_delegation_secret: str = ''
    # Shared with Weave-Tools, which rejects tokens living longer (contract
    # v3). Bounded to 1..300 s; anything else refuses to start.
    delegation_token_ttl_seconds: int = Field(default=300, gt=0, le=300)

    @field_validator('weave_delegation_secret')
    @classmethod
    def _delegation_secret_strength(cls, value: str) -> str:
        # Empty stays a hard failure at minting time; a set value must be a
        # generated key (weave_config.py MIN_KEY_LENGTH), not a guessable one.
        if value and len(value.strip()) < 32:
            raise ValueError('WEAVE_DELEGATION_SECRET must be at least 32 characters (openssl rand -hex 32)')
        return value

    # --- n8n webhook signature key (signing key separation,
    # contracts/n8n-flow.md "Anfrage-Signatur"). Signs `X-Weave-Signature`
    # on every request to an n8n flow -- and nothing else. Held ONLY by this
    # service and by the receiving n8n flows; never by Weave-Tools. Must
    # DIFFER from WEAVE_DELEGATION_SECRET: whoever can verify the webhook
    # (every n8n flow) must not be able to mint a delegation token that
    # Weave-Tools accepts. Empty or equal to the delegation secret ->
    # `n8n_client._signature_headers` refuses to sign (DelegationConfigError, no
    # request is sent) -- no fallback to the delegation secret.
    weave_n8n_webhook_secret: str = ''

    # --- n8n bot provider (see app/services/n8n_client.py,
    # bots/n8n-agent.yaml.example, contracts/n8n-flow.md). A bot's
    # `n8n.webhook_url` (app/schemas/bot.py's N8nConfig) comes from a
    # hand-authored YAML file -- configuration, not attacker-controlled
    # end-user input -- but this service still must not become a means to
    # call an arbitrary network address just because some operator's bot
    # file says so. Every n8n-provider bot's `webhook_url` must start with
    # one of these base URLs or the bot fails to LOAD entirely
    # (app/services/botconfig.py raises BotConfigError, naming the file) --
    # checked once, at load time, deliberately never deferred to the first
    # actual call. Empty (the default) disables n8n bots outright: no base
    # URL can ever start-with-match against nothing, so every n8n-provider
    # bot fails to load until an operator sets this.
    #
    # JSON list env value (e.g. '["https://n8n.internal:5678/webhook/"]') --
    # same parsing convention as Weave-Ingest's own *_PRIVATE_HOST_ALLOWLIST
    # settings. Each entry's scheme/host/port is compared to a bot's own
    # `n8n.webhook_url` EXACTLY (via urllib.parse, never a raw
    # `str.startswith()` -- see app/services/botconfig.py's
    # `_base_url_matches`), with the path checked as a boundary-respecting
    # prefix only once scheme/host/port already agree. A trailing path
    # separator on an entry is no longer required for safety (it was, under
    # the old plain string-prefix check, where a bare "https://
    # n8n.internal:5678" would also match "https://
    # n8n.internal:56789.evil.example/" -- a completely different host that
    # merely shared a string prefix with the intended one); still harmless
    # to include one if an entry is itself a path prefix multiple distinct
    # webhook_urls should share.
    n8n_allowed_base_urls: list[str] = []

    # Base URL Weave-Tools is reachable at, for n8n's OWN outbound calls
    # (MCP or REST, once it holds a delegation token) -- forwarded verbatim
    # as `tools_base_url` in every n8n webhook request body
    # (app/services/n8n_client.py) so an n8n flow needs no separate
    # configuration of its own for where Weave-Tools lives.
    tools_base_url: str = ''

    # --- Bot configuration directory (see app/services/botconfig.py,
    # bots/*.yaml). Every route re-reads the YAML files under this directory
    # FRESH per call -- there is no in-process cache to invalidate when an
    # operator edits/adds a bot file (see that module's own docstring).
    # Relative to the process's current working directory: both local dev
    # (README's "Entwicklung" -- started from the repo root) and the
    # Dockerfile (WORKDIR /app, with `bots/` copied to /app/bots alongside
    # /app/app) run with `bots/` as a direct child of the CWD, so this
    # default resolves correctly unmodified in both cases; only a genuinely
    # custom layout needs to override it.
    bots_dir: str = './bots'

    otel_exporter_otlp_endpoint: str = ''
    otel_exporter_otlp_headers: str = ''
    otel_traces_sampler_arg: float = Field(1.0, ge=0.0, le=1.0)
    otel_deployment_environment: str = ''
    otel_sdk_disabled: bool = False


settings = Settings()
