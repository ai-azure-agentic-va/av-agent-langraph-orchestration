
from __future__ import annotations
import json
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any, Literal
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from v1.utils.helper import _split_csv
StringList = Annotated[list[str], BeforeValidator(_split_csv), NoDecode]


def _provider(value: Any) -> Any:
    """Any case; blank is the default, azure_openai."""
    if value is None or isinstance(value, str):
        return (value or "").strip().lower() or "azure_openai"
    return value


# "azure_openai" or "anthropic"; anything else fails startup.
LlmProvider = Annotated[Literal["azure_openai", "anthropic"], BeforeValidator(_provider)]


_DEV_AUTH_MODES = frozenset({"dev", "mock", "local"})


def dev_auth() -> bool:
    """Whether requests are authenticated in dev mode (``AGENT_AUTH_MODE`` dev/mock/local):
    there is no signed-in user's token to exchange."""

    return os.getenv("AGENT_AUTH_MODE", "jwt").strip().lower() in _DEV_AUTH_MODES


# --- The Databricks config (DATABRICKS_CONFIG) --------------------------------------------
# One JSON document in one env var. Limits apply by precedence: code default, the
# top-level sql/jobs, then the workspace's.

_BLOCKS = ("sql", "jobs")


class DatabricksConfigError(ValueError):
    """DATABRICKS_CONFIG is not JSON or does not fit the model."""


@dataclass(frozen=True)
class Limits:
    """The SQL and Jobs limits for one workspace, after precedence."""

    sql_timeout_seconds: float = 50.0
    sql_poll_interval_seconds: float = 1.0
    sql_max_rows_to_model: int = 50
    jobs_timeout_seconds: float = 30.0


class SqlBlock(BaseModel):
    """A ``sql`` block: every field optional; an unset one falls through to the next level."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    timeout_seconds: float | None = Field(default=None, gt=0)
    poll_interval_seconds: float | None = Field(default=None, gt=0)
    max_rows_to_model: int | None = Field(default=None, ge=1)


class JobsBlock(BaseModel):
    """A ``jobs`` block: every field optional; an unset one falls through to the next level."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    timeout_seconds: float | None = Field(default=None, gt=0)


def _limit_values(sql: SqlBlock, jobs: JobsBlock) -> dict[str, Any]:
    """The ``Limits`` fields the two blocks set."""

    values = {
        "sql_timeout_seconds": sql.timeout_seconds,
        "sql_poll_interval_seconds": sql.poll_interval_seconds,
        "sql_max_rows_to_model": sql.max_rows_to_model,
        "jobs_timeout_seconds": jobs.timeout_seconds,
    }
    return {name: value for name, value in values.items() if value is not None}


def _describe(exc: ValidationError) -> str:
    """Each error as ``location: message``, the location dotted (``workspaces.dev.sql``)."""

    parts = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        # A validator's own ValueError reads better without pydantic's "Value error, ".
        message = str(error["ctx"]["error"]) if error["type"] == "value_error" else error["msg"]
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)


class DatabricksConfig(BaseModel):
    """The whole document. ``auth_mode`` and ``scope`` are global; ``workspaces`` keeps
    its given order."""

    model_config = ConfigDict(extra="forbid")

    # "obo" (default): calls run as the signed-in user, via an on-behalf-of token exchange;
    # "app": calls run as the app's managed identity. Anything else fails startup.
    auth_mode: Annotated[
        Literal["obo", "app"],
        # Only strings are normalised (blank -> "obo"); anything else reaches the Literal.
        BeforeValidator(lambda v: (v.strip().lower() or "obo") if isinstance(v, str) else v),
    ] = "obo"
    scope: Annotated[str, BeforeValidator(lambda v: v.strip() if isinstance(v, str) else v)] = ""
    sql: SqlBlock = Field(default_factory=SqlBlock)
    jobs: JobsBlock = Field(default_factory=JobsBlock)
    workspaces: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_workspaces(self) -> DatabricksConfig:
        """Each workspace's ``sql``/``jobs`` fit the block models; a workspace needs a scope."""

        block_models = {"sql": SqlBlock, "jobs": JobsBlock}
        for alias, entry in self.workspaces.items():
            for block, model in block_models.items():
                if block not in entry:
                    continue
                try:
                    model.model_validate(entry[block])
                except ValidationError as exc:
                    inner = _describe(exc)
                    raise ValueError(
                        f"workspaces.{alias}.{block}" + (f".{inner}" if inner else "")
                    ) from None
        if self.workspaces and not self.scope:
            raise ValueError("scope is required (non-blank) when any workspace is configured")
        return self

    def _blocks(self, alias: str) -> tuple[SqlBlock, JobsBlock]:
        entry = self.workspaces[alias]
        return SqlBlock.model_validate(entry.get("sql") or {}), JobsBlock.model_validate(
            entry.get("jobs") or {}
        )

    def limits_for(self, alias: str) -> Limits:
        """The limits for ``alias``: code default, then the top level, then the workspace."""

        return Limits(
            **{**_limit_values(self.sql, self.jobs), **_limit_values(*self._blocks(alias))}
        )

    def entry_fields(self, alias: str) -> dict[str, Any]:
        """The workspace entry without its ``sql``/``jobs`` blocks (a copy)."""

        return {key: value for key, value in self.workspaces[alias].items() if key not in _BLOCKS}

    @property
    def limits(self) -> Limits:
        """The top-level limits: code default, then the top-level ``sql``/``jobs`` blocks."""

        return Limits(**_limit_values(self.sql, self.jobs))

    @property
    def longest_timeout_seconds(self) -> float:
        """The longest SQL or Jobs timeout any workspace can get."""

        limits = [self.limits, *(self.limits_for(alias) for alias in self.workspaces)]
        return max(max(item.sql_timeout_seconds, item.jobs_timeout_seconds) for item in limits)


def parse_databricks_config(raw: str | None) -> DatabricksConfig | None:
    """``raw`` (the DATABRICKS_CONFIG value) validated; unset or blank is None. Any
    problem raises ``DatabricksConfigError`` prefixed with the var name."""

    if raw is None or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DatabricksConfigError(f"DATABRICKS_CONFIG: not valid JSON: {exc}") from None
    try:
        return DatabricksConfig.model_validate(data)
    except ValidationError as exc:
        raise DatabricksConfigError(f"DATABRICKS_CONFIG: {_describe(exc)}") from None


class Settings(BaseSettings):
    """Runtime configuration for the demo backend."""
    postgress_url: str = Field(default="postgresql://postgres:postgres@localhost:5432/deepagent?sslmode=disable", alias="POSTGRESS_DATABASE_URL")
    persistence_backend: str = Field(default="memory", alias="PERSISTENCE_BACKEND")
    # hide_input_in_errors: a startup ValidationError names the field, not a repr of
    # every setting (secrets included).
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    agent_max_steps: int = Field(default=50, alias="AGENT_MAX_STEPS")

    access_control_config_path: str | None = Field(
        default=None,
        alias="ACCESS_CONTROL_CONFIG_PATH",
        description=(
            "Path to this environment's access-control JSON file "
            "(config/access-control.<env>.json): which subagents are on, the tools "
            "blocked for everyone and, per Entra group, the search index, starter "
            "prompts, subagents and each agent's tools (see "
            "v1.core.middlewares.access_control and config/access-control.example.json; "
            "`make access-editor` edits it). Required: unset, or a file that is missing "
            "or invalid, fails startup."
        ),
    )

    #Azure Data Factory Config
    adf_factory_mapping: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        alias="ADF_FACTORY_MAPPING",
        description=(
            "JSON object mapping a friendly factory alias to the coordinates of an "
            "Azure Data Factory the adf-agent may query, e.g. "
            '{"finance-dev": {"subscription_id": "...", "resource_group": "...", '
            '"factory_name": "..."}}. Empty (default) leaves the ADF subagent out '
            "even where the access-control file turns it on: it is not registered "
            "on the orchestrator, so its description, the only ADF routing text the "
            "orchestrator sees, is never offered."
        ),
    )
    adf_default_factory: str | None = Field(
        default=None,
        alias="ADF_DEFAULT_FACTORY",
        description=(
            "Alias (a key of ADF_FACTORY_MAPPING) of the factory the ADF tools use "
            "when the caller does not name one. When exactly one factory is mapped "
            "it is the implicit default and this can stay unset; with several "
            "factories and no default the tools ask the model to pass factory=<alias>."
        ),
    )
    adf_write_factory_allowlist: StringList = Field(
        default_factory=list,
        alias="ADF_WRITE_FACTORY_ALLOWLIST",
        description=(
            "Comma-separated ADF_FACTORY_MAPPING aliases on which the mutation tools "
            "(manage_trigger_states, rerun_failed_pipeline) may operate. Who gets those "
            "tools is the access-control file's grant; this names where they may write. "
            "An empty allowlist denies every write, so each writable factory must be "
            "named explicitly."
        ),
    )
    adf_inventory_cache_seconds: float = Field(
        default=600.0,
        alias="ADF_INVENTORY_CACHE_SECONDS",
        description=(
            "How long a factory's pipeline list is reused across ADF tool calls. "
            "Listing a factory with thousands of pipelines is slow, and without "
            "reuse every pipeline lookup by name lists every factory again. An answer "
            "that a pipeline does NOT exist is always checked against a list at most "
            "30 s old. 0 or less turns the reuse off."
        ),
    )
    # Azure Data Lake Storage (adls-agent)
    adls_account_mapping: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        alias="ADLS_ACCOUNT_MAPPING",
        description=(
            'Alias -> ADLS Gen2 account, e.g. {"lakedev": {"account_url": '
            '"https://acct.dfs.core.windows.net", "containers": {"lnd": ["loansys", "savings"]}}}. '
            'Paths can also be one comma-separated string; "*" allows the whole container. '
            'The older {"filesystem": "adls"} form uses ADLS_ALLOWED_PATH_PREFIXES. '
            "Empty (default) leaves the ADLS subagent out even where the access-control "
            "file turns it on."
        ),
    )
    adls_default_account: str | None = Field(
        default=None,
        alias="ADLS_DEFAULT_ACCOUNT",
        description=(
            "ADLS_ACCOUNT_MAPPING alias used when none is given; optional when only "
            "one account is mapped."
        ),
    )
    adls_allowed_path_prefixes: StringList = Field(
        default_factory=list,
        alias="ADLS_ALLOWED_PATH_PREFIXES",
        description=(
            "Comma-separated folder prefixes for accounts set up with \"filesystem\", "
            "e.g. 'lnd/'. Empty (default) refuses every path in them."
        ),
    )
    adls_business_timezone: str = Field(
        default="America/New_York",
        alias="ADLS_BUSINESS_TIMEZONE",
        description="IANA timezone that defines the business day for ADLS checks.",
    )
    adls_ignored_file_patterns: StringList = Field(
        default_factory=lambda: ["*.sig"],
        alias="ADLS_IGNORED_FILE_PATTERNS",
        description="Comma-separated file-name patterns the adls-agent never lists, e.g. '*.sig'.",
    )
    # Databricks (databricks-agent): auth mode, token scope, SQL/Jobs limits and
    # workspaces all come from one JSON value (see the Databricks config section above).
    databricks_config_json: str | None = Field(
        default=None,
        alias="DATABRICKS_CONFIG",
        description=(
            "This environment's Databricks config as one JSON object: auth_mode (obo|app), scope, "
            "sql/jobs limits and workspaces. Unset or blank leaves the databricks-agent out; "
            "a value that is not valid JSON or does not fit the model fails startup."
        ),
    )
    _databricks_config: DatabricksConfig | None = PrivateAttr(default=None)
    #Openai Config
    # Reasoning effort for gpt-5.x deployments. "none" turns the model into a
    # plain (non-reasoning) chat model — no hidden reasoning tokens — AND is what
    # re-enables `temperature`: with reasoning ON these deployments 400 on any
    # non-default temperature, but with reasoning_effort="none" a custom
    # temperature is accepted. Set to a real effort ("minimal"/"low"/"medium"/
    # "high") to bring reasoning back. Leave BLANK (`AI_LLM_REASONING_EFFORT=`)
    # to omit the param entirely — mandatory on a pre-reasoning deployment such
    # as gpt-4.1, which 400s on the argument itself, "none" included.
    ai_llm_reasoning_effort: str | None = Field(
        default="none", alias="AI_LLM_REASONING_EFFORT"
    )
    # Sampling temperature sent to the chat model. Only honoured alongside
    # reasoning_effort="none" (see above); a reasoning-enabled gpt-5.x deployment
    # 400s on any non-default temperature. Leave unset (None) to omit it and use
    # the model default.
    ai_llm_default_temperature: float | None = Field(
        default=0.2, alias="AI_LLM_DEFAULT_TEMPERATURE"
    )
    # Cap on the model's output (completion) tokens per call. Passed to the chat
    # client as `max_tokens`, which langchain-openai serialises as
    # `max_completion_tokens` — the field gpt-5 / reasoning deployments require.
    # Claude's thinking counts against it too.
    ai_llm_default_max_tokens: int = Field(
        default=50000, alias="AI_LLM_DEFAULT_MAX_TOKENS"
    )
    # Which model family answers the chat calls: "azure_openai" (the default) or
    # "anthropic" (the Claude deployment ANTHROPIC_MODEL, in the same Azure AI Foundry
    # resource as AZURE_OPENAI_ENDPOINT, signed in the same way: managed identity, or
    # the resource key). The other model settings are shared: the *_REASONING_EFFORT
    # values (a Claude model takes low/medium/high/xhigh/max; "none" runs it at
    # medium),
    # AI_LLM_DEFAULT_MAX_TOKENS and the summary/overview switches below.
    # AI_LLM_DEFAULT_TEMPERATURE is never sent to Claude. Embeddings and Prompt
    # Shields stay on the Azure OpenAI deployments.
    ai_llm_provider: LlmProvider = Field(default="azure_openai", alias="AI_LLM_PROVIDER")
    # The Claude deployment's name in that Foundry resource, for every chat call when
    # AI_LLM_PROVIDER=anthropic.
    anthropic_model: str = Field(default="claude-sonnet-5-5", alias="ANTHROPIC_MODEL")
    # The deployment that writes the short summary the UI shows first for a long
    # final answer (AnswerSummaryMiddleware). Blank or unset turns it off: no extra call.
    # On Claude it is only the switch: the summary runs on the ANTHROPIC_MODEL deployment.
    answer_summary_deployment: str | None = Field(default=None, alias="ANSWER_SUMMARY_DEPLOYMENT")
    # Its reasoning effort: 'none' is reasoning off, as the orchestrator runs. No
    # temperature is ever sent with it (a reasoning gpt-5.x deployment 400s on any but
    # the default); blank omits the param.
    answer_summary_reasoning_effort: str | None = Field(
        default="none", alias="ANSWER_SUMMARY_REASONING_EFFORT"
    )
    # The deployment that draws the overview of a complex turn for the UI's View details
    # panel (TurnOverviewMiddleware), in the background after the run. Blank or unset
    # turns it off: no call, no overview. Its reasoning effort as the summary's. On
    # Claude it too is only the switch.
    turn_overview_deployment: str | None = Field(default=None, alias="TURN_OVERVIEW_DEPLOYMENT")
    turn_overview_reasoning_effort: str | None = Field(
        default="none", alias="TURN_OVERVIEW_REASONING_EFFORT"
    )

    # --- Safety gate --------------------------------------------------------
    # Layer 2b of the input safety gate (SafetyGateMiddleware): after the narrow
    # deterministic phrase filters, an LLM classifier with its own system prompt
    # judges whether the user's latest message is a prompt-extraction / jailbreak
    # attempt and blocks it with a clean refusal. It adds one short model call
    # before the agent runs, so it can be turned off where that latency/cost is
    # not wanted. The classifier FAILS OPEN: any error allows the request through
    # (Layer 1 prompt + Layer 2a phrase filters still apply), so a classifier
    # outage never takes the assistant down.
    safety_llm_classifier_enabled: bool = Field(
        default=True,
        alias="SAFETY_LLM_CLASSIFIER_ENABLED",
        description=(
            "Enable the LLM-based prompt-injection/extraction classifier in "
            "SafetyGateMiddleware (Layer 2b). Set false to rely on the prompt "
            "hardening (Layer 1) and the deterministic phrase filters (Layer 2a) "
            "alone — e.g. to avoid the extra per-request model call."
        ),
    )
    safety_classifier_timeout_seconds: float = Field(
        default=6.0,
        alias="SAFETY_CLASSIFIER_TIMEOUT_SECONDS",
        description=(
            "Hard wall-clock cap on the Layer 2b classifier call. The classifier "
            "runs before every non-blocked turn, so without a cap a slow/hung "
            "chat endpoint would stall the first token of EVERY answer. On timeout "
            "the classifier fails open (allows the request)."
        ),
    )
    # Layer 3 — Azure AI Content Safety Prompt Shields. Runs FIRST in the gate
    # (before the 2a phrase filters and the 2b LLM classifier) as the first line
    # of defense. DISABLED by default: the shieldPrompt call is a Content Safety
    # data-plane action that requires the app's managed identity to hold the
    # "Cognitive Services User" role on the endpoint resource — the existing
    # "Cognitive Services OpenAI User" role does NOT cover it. Ship the code with
    # this off, then flip it on once that role is granted. Like 2b, it FAILS OPEN.
    safety_prompt_shields_enabled: bool = Field(
        default=False,
        alias="SAFETY_PROMPT_SHIELDS_ENABLED",
        description=(
            "Enable the Layer 3 Azure Content Safety Prompt Shields input gate. "
            "Requires the app identity to have the 'Cognitive Services User' role "
            "on the Content Safety endpoint. Fails open on any error/timeout."
        ),
    )
    content_safety_endpoint: str | None = Field(
        default=None,
        alias="AZURE_CONTENT_SAFETY_ENDPOINT",
        description=(
            "Azure AI Content Safety endpoint for Prompt Shields. When unset, "
            "falls back to the Azure OpenAI endpoint — a multi-service Azure AI "
            "Services resource serves Content Safety on the same host, so no "
            "separate endpoint is needed."
        ),
    )
    content_safety_api_key: str | None = Field(
        default=None,
        alias="AZURE_CONTENT_SAFETY_API_KEY",
        description=(
            "Static key for Content Safety, used only when managed identity is "
            "off. With managed identity on (the default) the app uses AAD instead."
        ),
    )
    safety_prompt_shields_timeout_seconds: float = Field(
        default=4.0,
        alias="SAFETY_PROMPT_SHIELDS_TIMEOUT_SECONDS",
        description=(
            "Wall-clock cap on the Layer 3 Prompt Shields call. On timeout it "
            "fails open (allows the request)."
        ),
    )

    # --- read_url tool ------------------------------------------------------
    url_reader_allowed_domains: StringList = Field(
        default_factory=list,
        alias="URL_READER_ALLOWED_DOMAINS",
        description=(
            "Optional comma-separated allowlist of domains read_url may fetch "
            "(suffix match, so 'example.com' also allows 'docs.example.com'). "
            "Empty = any PUBLIC host (the internal/private-IP screen still applies). "
            "Set this in locked-down environments to restrict egress."
        ),
    )
    url_reader_max_bytes: int = Field(
        default=2_000_000,
        alias="URL_READER_MAX_BYTES",
        description="Max bytes read_url downloads from a page before stopping.",
    )
    url_reader_max_chars: int = Field(
        default=20000,
        alias="URL_READER_MAX_CHARS",
        description="Max characters of Markdown read_url returns to the model (longer is truncated).",
    )
    url_reader_timeout_seconds: float = Field(
        default=10.0,
        alias="URL_READER_TIMEOUT_SECONDS",
        description="Per-request timeout for read_url fetches.",
    )
    url_reader_max_redirects: int = Field(
        default=3,
        alias="URL_READER_MAX_REDIRECTS",
        description="Max HTTP redirects read_url follows (each hop is re-screened for SSRF).",
    )
    url_reader_user_agent: str = Field(
        default="AgentURLReader/1.0",
        alias="URL_READER_USER_AGENT",
        description="User-Agent header read_url sends when fetching a page.",
    )

    # --- Long-conversation context controls -------------------------------
    # These knobs tune the layered defense that keeps long chats fast, cheap,
    # and within the model's context window. They only take effect because
    # ``v1.core.agent`` reads them and wires them into middleware — a value set
    # here (or in .env) is inert unless agent.py passes it through.
    context_edit_trigger_tokens: int = Field(
        default=120000,
        alias="CONTEXT_EDIT_TRIGGER_TOKENS",
        description=(
            "Selective retention. Once the request exceeds this many (approximate) "
            "tokens, ContextEditingMiddleware clears the bodies of OLDER tool results "
            "(ai_search grounding, ServiceNow detail cards) to a '[cleared]' placeholder "
            "in the model-facing view only — the persisted messages and their artifacts "
            "(e.g. citation 'Referenced Sources') are untouched. Set below the "
            "summarization trigger (~231k on gpt-5.1) so tool bloat is shed before a "
            "full compaction is paid for. The agent can re-query / re-fetch anything it "
            "still needs."
        ),
    )
    context_edit_keep_tool_results: int = Field(
        default=3,
        alias="CONTEXT_EDIT_KEEP_TOOL_RESULTS",
        description=(
            "How many of the most-recent tool results ContextEditingMiddleware keeps in "
            "full when it clears older ones. The live turn's fresh results are always "
            "preserved; only stale ones are cleared."
        ),
    )
    context_window_floor_fraction: float = Field(
        default=0.92,
        alias="CONTEXT_WINDOW_FLOOR_FRACTION",
        description=(
            "Sliding-window safety floor. The hard per-call ceiling, as a fraction of the "
            "model's max input tokens, that SlidingWindowFloorMiddleware enforces by "
            "trimming the OLDEST messages from the request view (never mutating state). "
            "Kept ABOVE the summarization trigger (0.85) so summarization normally fires "
            "first; the floor only catches mis-fires or a single oversized turn."
        ),
    )
    ai_llm_max_input_tokens: int | None = Field(
        default=None,
        alias="AI_LLM_MAX_INPUT_TOKENS",
        description=(
            "Absolute input-token budget used as the base for context_window_floor_fraction. "
            "Leave unset to derive it from the model profile (max_input_tokens, e.g. 272000 "
            "for gpt-5.1). Set it explicitly when the deployment name is custom and the "
            "profile does not resolve a limit — otherwise the floor would lose its base and "
            "silently degrade. INPUT tokens only; leave headroom for AI_LLM_DEFAULT_MAX_TOKENS "
            "completion output."
        ),
    )
    #Search Configs
    ai_search_default_top_k: int = 7
    ai_search_min_score: float = Field(
        default=0.0,
        alias="AI_SEARCH_MIN_SCORE",
        description=(
            "Minimum Azure AI Search relevance score (@search.score) a document must "
            "reach to be surfaced as a citation. Documents below this floor are dropped "
            "so 'no relevant info' answers do not show stray source chips. With hybrid "
            "(RRF) search these scores are small (~0.01-0.03); tune against real data. "
            "0.0 disables score-based gating. Ignored for a document when a semantic "
            "reranker score is available (see ai_search_min_reranker_score)."
        ),
    )
    ai_search_min_reranker_score: float = Field(
        default=0.0,
        alias="AI_SEARCH_MIN_RERANKER_SCORE",
        description=(
            "Minimum semantic reranker score (@search.reranker_score, range 0-4) a "
            "document must reach to be surfaced as a citation. Only applies when "
            "semantic ranking is enabled via ai_search_semantic_configuration. 0.0 "
            "disables reranker-based gating."
        ),
    )
    ai_search_semantic_configuration: str | None = Field(
        default=None,
        alias="AI_SEARCH_SEMANTIC_CONFIGURATION",
        description=(
            "Default semantic configuration name, used for indexes not listed in "
            "ai_search_index_semantic_config_mapping (typically the default index). "
            "When a semantic configuration applies, queries run with semantic ranking so "
            "@search.reranker_score is populated and ai_search_min_reranker_score can gate "
            "relevance. Leave unset to use plain hybrid (keyword + vector) search."
        ),
    )
    ai_search_index_semantic_config_mapping: dict[str, str] = Field(
        default_factory=dict,
        alias="INDEX_SEMANTIC_CONFIG_MAPPING",
        description=(
            "JSON object mapping an Azure AI Search index name to the semantic "
            'configuration defined ON that index, e.g. {"index-a": "config-a", '
            '"index-b": "config-b"}. The semantic config is a property of the index, so '
            "when groups are routed to different indexes (the access-control file) each "
            "index needs its own config name — sending one global name makes Azure 400 "
            "('Unknown semantic configuration') on any index that does not define it, which "
            "silently kills RAG for that group. The resolved index is looked up here first; "
            "an unmapped index falls back to ai_search_semantic_configuration."
        ),
    )
    #Azure Search Config
    azure_search_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
        "AZURE_AI_SEARCH_ENDPOINT",
        "AZURE_SEARCH_ENDPOINT",
        ),
        description="The endpoint URL for the Azure Search service, e.g., https://my-search.search.windows.net",
    )
    azure_search_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
        "AZURE_AI_SEARCH_API_KEY",
        "AZURE_SEARCH_API_KEY",
        ),
        description="The API key for the Azure Search service."
    )
    #TODO fix
    azure_vector_field_name: str = Field(
        default="content_vector",
        alias="AZURE_VECTOR_FIELD_NAME",
        description=(
            "The name of the vector field in your Azure Search index. This should match the field you used to store the document embeddings. The default is 'content_vector', which is a common choice"
            " but you may have named it differently when setting up your index."
        )
    )
    azure_search_select_fields: StringList = Field(
        default_factory=lambda: [
        "id",
        "document_title",
        "file_name",
        "source_url",
        "breadcrumb",
        "chunk_content",
        "page_number",
        "source_type",
        "last_modified",
        ],
        alias="AZURE_SEARCH_SELECT_FIELDS",
        description=(
            "Fields to select in Azure Search queries, matching the index schema. "
            "Every field listed here must exist in the target index or Azure Search "
            "rejects the query. Override when pointing at an index with a different schema."
        ),
    )
    azure_search_timeout_seconds: float = Field(
        default=30.0,
        alias="AZURE_SEARCH_TIMEOUT_SECONDS",
        description=(
            "Per-request connect and read timeout (seconds) for Azure AI Search "
            "calls. Caps how long a blocking search can pin its worker thread; the "
            "azure-core SDK default is 300s, long enough to look like a hang."
        ),
    )

    #Azure Openai Config
    endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
        "AZURE_OPENAI_ENDPOINT",
        "API_ENDPOINT",
        ),
        description="The base URL for the Azure OpenAI resource, e.g., https://my-resource.openai.azure.com/",
    )
    api_key: str | None = Field(
        default=None,
        alias="AZURE_OPENAI_API_KEY",
        description="The API key for authenticating with Azure OpenAI. Required if API_ENDPOINT is set.",
    )
    api_version: str = Field(
        default="2026-05-05",
        alias="AZURE_OPENAI_API_VERSION",
        description="The API version to use for Azure OpenAI requests.",
    )
    embedding_deployment: str | None = Field(
        default="text-embedding-3-large",
        validation_alias=AliasChoices(
            "AZURE_OPENAI_EMBEDDING_DEPLOYMENT",
            "AZURE_OPENAI_EMBEDDINGS_DEPLOYMENT",
            "AZURE_OPENAI_EMBEDDING_DEPLOYMENT_NAME"
        ),
        description="The deployment name for the embedding model.",
    )
    chat_deployment: str | None = Field(
        default="gpt-chat-latest",
        validation_alias=AliasChoices(
            "AZURE_OPENAI_CHAT_DEPLOYMENT",
            "AZURE_OPENAI_CHAT_DEPLOYMENT_NAME"
        ),
        description="The deployment name for the chat model.",
    )
    
    use_managed_identity: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "AZURE_USE_MANAGED_IDENTITY",
            "AZURE_OPENAI_USE_MANAGED_IDENTITY",
        ),
        description=(
            "Whether to authenticate to Azure OpenAI and Azure AI Search with a "
            "managed identity (DefaultAzureCredential) instead of static API keys."
        ),
    )
    azure_openai_scope: str = Field(
        default="https://cognitiveservices.azure.com/.default",
        alias="AZURE_OPENAI_SCOPE",
        description="The scope to use for Azure OpenAI authentication. Typically, this should not need to be changed unless you have a custom Azure setup.",
    )
    azure_openai_embedding_version: str = Field(
        default="2024-02-01",
        alias="AZURE_OPENAI_EMBEDDING_API_VERSION",
        description="The API version to use for Azure OpenAI embedding requests.",
    )

    # --- Subagent resources ------------------------------------------------
    # The access-control file turns each subagent on or off. One that needs a
    # resource is registered (``v1.core.agent``) only where its setting below is
    # set too: the orchestrator learns of a subagent only from its description,
    # so it is never told about one whose resource is missing (which would
    # surface as a delegation that fails at tool-call time).

    @property
    def adf_configured(self) -> bool:
        """Whether ADF_FACTORY_MAPPING gives the adf-agent a factory to talk to."""

        return bool(self.adf_factory_mapping)

    @property
    def adls_configured(self) -> bool:
        """Whether ADLS_ACCOUNT_MAPPING gives the adls-agent an account to read."""

        return bool(self.adls_account_mapping)

    @model_validator(mode="after")
    def _parse_databricks_config(self) -> Settings:
        """Parses DATABRICKS_CONFIG; a ``DatabricksConfigError`` fails ``Settings()``."""

        self._databricks_config = parse_databricks_config(self.databricks_config_json)
        return self

    @property
    def databricks_config(self) -> DatabricksConfig | None:
        """The parsed DATABRICKS_CONFIG, or None when it is unset or blank."""

        return self._databricks_config

    @property
    def databricks_auth_mode(self) -> str:
        """'obo' (default): calls run as the signed-in user (on-behalf-of); 'app': as the app's
        managed identity."""

        return self._databricks_config.auth_mode if self._databricks_config else "obo"

    @property
    def databricks_scope(self) -> str:
        """Entra scope of Databricks tokens; the config requires it with a workspace."""

        return self._databricks_config.scope if self._databricks_config else ""

    @property
    def databricks_longest_timeout_seconds(self) -> float:
        """The longest SQL or Jobs timeout any workspace can get (code defaults with no
        config)."""

        return (self._databricks_config or DatabricksConfig()).longest_timeout_seconds

    @property
    def _databricks_workspace_set(self) -> bool:
        return bool(self._databricks_config and self._databricks_config.workspaces)

    @property
    def databricks_obo_mode(self) -> bool:
        """Whether Databricks calls run as the signed-in user with a kept token: a
        workspace in the config, JWT auth (dev auth uses ``az login``) and OBO mode."""

        return (
            self._databricks_workspace_set
            and not dev_auth()
            and self.databricks_auth_mode == "obo"
        )

    @property
    def databricks_auth_missing(self) -> list[str]:
        """What OBO mode still needs: the OBO credentials. Empty otherwise (the config
        itself requires the scope)."""

        if not self.databricks_obo_mode:
            return []
        from v1.utils.graph_groups import obo_credentials_missing

        return obo_credentials_missing()

    @property
    def databricks_configured(self) -> bool:
        """Whether the databricks-agent can run: DATABRICKS_CONFIG has a workspace, and
        (JWT auth) nothing in :attr:`databricks_auth_missing` is missing."""

        return self._databricks_workspace_set and not self.databricks_auth_missing

    @property
    def anthropic_enabled(self) -> bool:
        """Whether Claude (AI_LLM_PROVIDER=anthropic) answers the chat calls."""

        return self.ai_llm_provider == "anthropic"


@lru_cache
def get_settings() -> Settings:
    return Settings()
