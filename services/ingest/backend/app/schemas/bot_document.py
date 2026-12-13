"""The portable bot document (contracts/bot-document.md) -- a field-for-field
mirror of Weave-Runtime's `BotConfig` and friends (services/runtime/backend/
app/schemas/bot.py), with the same class names, defaults, `Field` bounds,
validators and `extra='forbid'`.

The mirror exists so Weave-Ingest can validate an exported/imported bot
document (app/services/bot_document.py, the admin export/import routes in
app/api/managed_bots.py) without importing Runtime code. Its JSON Schema
must equal the committed contracts/bot-document.schema.json
(tests/test_bot_document_schema.py); any change starts in Runtime's
bot.py, is regenerated there into the contract, and is then repeated here.
Keep the classes free of docstrings: Runtime strips every `description`
from the committed schema, so a docstring here would be the one thing
that breaks parity. Rationale for each field lives in Runtime's bot.py.

`ManagedBot` itself keeps its flat columns; only the `agent` column has
always stored this shape verbatim (the `Agent*` names app/schemas/
managed_bots.py re-exports from here are aliases of the mirror classes).
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

SECRET_PLACEHOLDER = '${WEAVE_SECRET}'
SCHEMA_VERSION = 1

_SLUG_PATTERN = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')
# Range of Runtime's `BotConfig.answer_max_words` (also BotConfigExtras').
ANSWER_MAX_WORDS_MIN = 30
ANSWER_MAX_WORDS_MAX = 2000


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    provider: str = 'fake'
    model: str
    temperature: float | None = None
    supports_tools: bool | None = None
    endpoint: str | None = None
    endpoints: list[str] = Field(default_factory=list)


class N8nConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    webhook_url: str
    auth_token: SecretStr | None = None
    streaming: bool = False
    timeout_seconds: int = Field(default=120, ge=1, le=14400)


class RetrievalFilters(BaseModel):
    model_config = ConfigDict(extra='forbid')

    team: str | None = None
    department: str | None = None
    tags: list[str] | None = None
    source: str | None = None
    language: str | None = None
    document_type: str | None = None


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)
    top_k: int | None = None
    final_k: int | None = None
    rerank: bool = True
    memory: bool = True
    query_rewrite: bool | None = None
    collections: list[str] = Field(default_factory=list, max_length=1000)
    include_uncollected: bool = True


class SubagentLimits(BaseModel):
    model_config = ConfigDict(extra='forbid')

    max_searches: int = 3
    max_results: int = 5
    timeout_seconds: int = 60


# Mirrors Runtime's SUBAGENT_TOOLS: the only tool names a subagent may list.
SUBAGENT_TOOLS = ('search_knowledge', 'memory_lookup')


class SubagentConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str
    name: str
    description: str | None = None
    mission: str
    collections: list[str] = Field(default_factory=list, max_length=1000)
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)
    include_uncollected: bool = False
    tools: list[str] = Field(default_factory=lambda: list(SUBAGENT_TOOLS))
    model: ModelConfig | None = None
    endpoint: str | None = None
    limits: SubagentLimits = Field(default_factory=SubagentLimits)

    @field_validator('id')
    @classmethod
    def _id_must_be_a_slug(cls, value: str) -> str:
        if not _SLUG_PATTERN.match(value):
            raise ValueError(
                f"'{value}' is not a valid subagent id: expected a slug of lowercase letters, digits and "
                "hyphens (e.g. 'it-support')"
            )
        return value

    @field_validator('tools')
    @classmethod
    def _known_tools_only(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(SUBAGENT_TOOLS))
        if unknown:
            raise ValueError(f'unknown subagent tool(s) {unknown}: expected a subset of {list(SUBAGENT_TOOLS)}')
        return value

    @model_validator(mode='after')
    def _collections_or_uncollected(self) -> 'SubagentConfig':
        if not self.collections and not self.include_uncollected:
            raise ValueError(
                f"subagent {self.id!r} must set at least one collection, or include_uncollected: true for an "
                "Altbestand-only research profile -- a subagent's reach is never defaulted to 'everything'"
            )
        return self


class AgentLimits(BaseModel):
    model_config = ConfigDict(extra='forbid')

    max_parallel: int = 3
    max_followups: int = 1
    budget_searches: int = 9
    timeout_seconds: int = 120


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False
    subagents: list[SubagentConfig] = Field(default_factory=list, max_length=50)
    limits: AgentLimits = Field(default_factory=AgentLimits)

    @model_validator(mode='after')
    def _enabled_requires_subagents(self) -> 'AgentConfig':
        if self.enabled and not self.subagents:
            raise ValueError('agent.enabled is true but agent.subagents is empty -- at least one subagent is required')
        return self

    @model_validator(mode='after')
    def _unique_subagent_ids(self) -> 'AgentConfig':
        ids = [subagent.id for subagent in self.subagents]
        duplicates = sorted({sid for sid in ids if ids.count(sid) > 1})
        if duplicates:
            raise ValueError(f'agent.subagents ids must be unique -- duplicated: {duplicates}')
        return self

    # Runtime checks this on BotConfig (`_agent_mode_is_valid`, rule 2); a
    # managed bot's own model is always Runtime's tool-capable 'fake', so
    # the subagent half is the part Ingest can and must check at save time.
    @model_validator(mode='after')
    def validate_subagent_models_support_tools(self) -> 'AgentConfig':
        if not self.enabled:
            return self
        for subagent in self.subagents:
            model = subagent.model
            if model is not None and model.provider != 'fake' and not model.supports_tools:
                raise ValueError(
                    f"subagent {subagent.id!r}'s own model {model.provider!r}/{model.model!r} does not declare "
                    'tool-call support -- set supports_tools: true once the model actually supports tool calling'
                )
        return self


class PermissionsConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    teams: list[str] = Field(default_factory=list)
    users: list[str] = Field(default_factory=list)
    public: bool | None = None

    @property
    def is_public(self) -> bool:
        return self.public if self.public is not None else not (self.teams or self.users)


DEFAULT_NO_CONTEXT_REPLY = 'Ich habe dazu keine belegten Informationen gefunden.'
DEFAULT_CLARIFY_QUESTION = (
    'Ich bin mir nicht sicher, worauf sich deine Frage bezieht. Meinst du eines dieser Dokumente?'
)
DEFAULT_CLARIFY_AMBIGUOUS_QUESTION = (
    'Deine Frage passt zu mehreren Dokumenten: {documents}. Welches meinst du?'
)
DEFAULT_BLOCKED_TOPIC_REPLY = 'Zu diesem Thema kann ich keine Auskunft geben.'


class BlockedTopic(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    keywords: list[str] = Field(default_factory=list)

    @field_validator('keywords')
    @classmethod
    def _non_empty_keywords(cls, value: list[str]) -> list[str]:
        return [keyword.strip() for keyword in value if keyword.strip()]


class CollectionNotice(BaseModel):
    model_config = ConfigDict(extra='forbid')

    collection: str = Field(min_length=1, max_length=255)
    text: str = Field(min_length=1, max_length=300)


class GuardConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    require_sources: bool = True
    no_context_reply: str = DEFAULT_NO_CONTEXT_REPLY
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    clarify_below: float | None = Field(default=None, ge=0.0, le=1.0)
    clarify_max_options: int = Field(default=3, ge=1, le=5)
    clarify_question: str = DEFAULT_CLARIFY_QUESTION
    clarify_ambiguous_margin: float | None = Field(default=0.05, ge=0.0, le=1.0)
    clarify_ambiguous_question: str = DEFAULT_CLARIFY_AMBIGUOUS_QUESTION
    uncertainty_hint: bool = True
    weak_context_below: float | None = Field(default=None, ge=0.0, le=1.0)
    blocked_topics: list[BlockedTopic] = Field(default_factory=list)
    blocked_topic_reply: str = DEFAULT_BLOCKED_TOPIC_REPLY

    @model_validator(mode='after')
    def _unique_blocked_topic_names(self) -> 'GuardConfig':
        names = [topic.name for topic in self.blocked_topics]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f'guard.blocked_topics names must be unique -- duplicated: {duplicates}')
        return self


class IntakeConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    question: str = Field(min_length=1, max_length=500)
    options: list[str] = Field(default_factory=list, max_length=10)
    allow_free_text: bool = True
    label: str | None = Field(default=None, max_length=100)

    @field_validator('options')
    @classmethod
    def _non_empty_options(cls, value: list[str]) -> list[str]:
        return [option.strip() for option in value if option.strip()]

    @model_validator(mode='after')
    def _options_or_free_text(self) -> 'IntakeConfig':
        if not self.options and not self.allow_free_text:
            raise ValueError('intake.allow_free_text is false but intake.options is empty -- nothing could be answered')
        return self


class BotConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    schema_version: Literal[1] = 1
    id: str
    name: str
    description: str | None = None
    model: ModelConfig
    system_prompt: str
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    guard: GuardConfig = Field(default_factory=GuardConfig)
    n8n: N8nConfig | None = None
    agent: AgentConfig | None = None
    show_sources: bool = True
    disclaimer: str | None = Field(default=None, max_length=500)
    router_mode: Literal['rules', 'llm'] | None = None
    collection_notices: list[CollectionNotice] = Field(default_factory=list, max_length=50)
    intake: IntakeConfig | None = None
    suggestions: bool | None = None
    answer_max_words: int | None = Field(default=None, ge=ANSWER_MAX_WORDS_MIN, le=ANSWER_MAX_WORDS_MAX)

    @field_validator('id')
    @classmethod
    def _id_must_be_a_slug(cls, value: str) -> str:
        if not _SLUG_PATTERN.match(value):
            raise ValueError(
                f"'{value}' is not a valid bot id: expected a slug of lowercase letters, digits and "
                "hyphens (e.g. 'legal-support')"
            )
        return value

    @model_validator(mode='after')
    def _n8n_block_matches_provider(self) -> 'BotConfig':
        is_n8n_provider = self.model.provider == 'n8n'
        has_n8n_block = self.n8n is not None
        if is_n8n_provider and not has_n8n_block:
            raise ValueError(
                "model.provider is 'n8n' but no 'n8n:' block is configured (an 'n8n:' block with at least "
                "'webhook_url' is required whenever model.provider is 'n8n')"
            )
        if has_n8n_block and not is_n8n_provider:
            raise ValueError(
                f"an 'n8n:' block is configured but model.provider is {self.model.provider!r}, not 'n8n' -- "
                "either set model.provider to 'n8n' or remove the 'n8n:' block"
            )
        if is_n8n_provider and self.intake is not None:
            raise ValueError("an 'intake:' block is configured but model.provider is 'n8n' -- n8n bots run their own flow")
        return self

    @model_validator(mode='after')
    def _agent_mode_is_valid(self) -> 'BotConfig':
        if self.agent is None or not self.agent.enabled:
            return self
        if self.model.provider == 'n8n':
            raise ValueError("agent.enabled is true but model.provider is 'n8n' -- n8n bots run their own agent flow")
        provider_supports_tools = self.model.provider == 'fake' or bool(self.model.supports_tools)
        if not provider_supports_tools:
            raise ValueError(
                f"agent.enabled is true but model {self.model.provider!r}/{self.model.model!r} does not declare "
                "tool-call support -- set model.supports_tools: true once the configured model/deployment actually "
                "supports OpenAI-compatible tool calling"
            )
        return self


BotDocument = BotConfig
