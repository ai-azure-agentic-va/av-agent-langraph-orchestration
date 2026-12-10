# Agent Orchestration

A LangGraph-based agent orchestration backend. It exposes a chat agent that can
reason over a knowledge base and delegate specialized work to task-focused
subagents, served through the LangGraph platform API.

## Features

- **Deep-agent orchestration** — a top-level agent plans and delegates to
  subagents, each with its own tools and prompt.
- **Knowledge-base retrieval** — grounded answers with cited sources.
- **Shared context** — the agents of a conversation keep files for each other in
  `/context/`, a folder stored in the platform's database per conversation:
  the ticket, run or table being worked on, read with the file tools when needed;
  a listing shows who last changed each file, when and for what task.
  The file tools write nowhere else.
- **Tool integrations** — subagents call external systems through a typed tool
  layer with mocked fixtures for local development.
- **Streaming** — token and progress events stream to the client, including
  subagent activity indicators.

## Getting started

Requires Python 3.11+ and [uv](https://github.com/astral-sh/uv).

```bash
uv sync --frozen        # install dependencies
# run the LangGraph server locally (graph: "chat")
uv run --with "langgraph-cli[inmem]==0.4.31" --with "langgraph-api==0.16.9" langgraph dev
```

The server entry points are declared in `langgraph.json`. `langgraph-cli` and
`langgraph-api` are development tools, not project dependencies: the deployed
image gets `langgraph-api` from its `langchain/langgraph-api` base image (see the
`Dockerfile`), so keep the `langgraph-api` version above in step with it.

## Configuration

All environment-specific settings — model endpoints, search indexes, auth, and
integration credentials — are supplied via environment variables, loaded from a
`.env` file at startup. No client- or environment-specific values are committed
to the source tree.

### Chat model: Azure OpenAI or Claude

The backend uses the Azure OpenAI deployment in `AZURE_OPENAI_CHAT_DEPLOYMENT` by
default. To run it on a Claude (Anthropic) model instead:

1. Deploy the Claude model (for example `claude-sonnet-5-5`) in the same Azure AI
   Foundry resource that `AZURE_OPENAI_ENDPOINT` points to. No API key is needed:
   the backend signs in with the identity it already uses for Azure OpenAI.
2. Make sure that identity has the **Cognitive Services User** role on the
   resource (the role Claude was verified with).
3. Set `AI_LLM_PROVIDER=anthropic` and `ANTHROPIC_MODEL=<the Claude deployment's name>`,
   then redeploy. Every model call (answers, summaries, the turn overview, the
   safety classifier) then goes to Claude.

To switch back, set `AI_LLM_PROVIDER=azure_openai` (the default) and redeploy.

### Upgrading to 3.14.0

- **Databricks:** `DATABRICKS_CONFIG` replaces `DATABRICKS_WORKSPACE_MAPPING` and the
  `DATABRICKS_SQL_*` / `DATABRICKS_JOBS_TIMEOUT_SECONDS` variables, which are no longer
  read. It is one JSON object: `auth_mode` (`obo` runs calls as the signed-in user,
  `app` as the backend's identity), `scope` (`2ff814a6-3304-4ab8-85cb-cd0e6f879c1d/.default`,
  the Azure Databricks resource) and `workspaces`, each with a `label`, a `host` and
  either a `sql_warehouse_id` or a `sql_cluster_id`; optional `sql` / `jobs` blocks set
  timeouts and row limits. Left unset, the Databricks agent stays off.
- **Access control:** grant the new Databricks tool `switch_workspace` in
  `config/access-control.<env>.json` to the groups that have the other Databricks
  tools (`make access-editor` lists it).
- **Claude** is optional; see above.

## Access control

Which subagents and tools each user gets is set per environment in a JSON file,
`config/access-control.<env>.json`, picked by `ACCESS_CONTROL_CONFIG_PATH`
(`config/access-control.example.json` shows the format). A user in several
configured groups gets the grant of their highest-priority group, whole; a user
in none gets nothing (the frontend lets only the groups' members sign in). Each
group can have an `alias`, a short name such as `INT` that the editor and the
logs show instead of its object id. Nothing is given unless the file grants it,
and a missing or invalid file stops the backend from starting.

To edit the files, run the local editor and open the page it prints:

```bash
make access-editor        # or: uv run python tools/access_editor/server.py
```

It checks each change with the backend's own validation and shows the diff
before saving. The file is baked into the image, so a saved change takes effect
with the environment's next deploy.

The editor lists the agents and tools the code has when it starts. A new tool or
subagent shows up after a restart and stays off for everyone until the file
grants it (a new subagent must also be switched on in `global.subagents`).

## Testing

Deterministic, offline test suites live under `src/`; run them with your Python
test runner, for example:

```bash
uv run pytest src
```

## Development workflow

Changes flow through a promotion pipeline:

```
feature/* → develop → stage → main
```

- **develop** — integration branch; every merge auto-deploys to the dev
  environment.
- **stage** — pre-release; the exact dev-built image is promoted (build once,
  deploy many).
- **main** — the versioned, release-ready source.

Every change lands via a pull request with a Conventional-Commit title and a
filled-in description.

## Releases

Public releases are cut as `release/X.Y.Z` branches with a matching `vX.Y.Z`
tag. Each release is a sanitized, versioned snapshot of the source.
Release branches are immutable: pushed once, never force-updated.

## License

See [LICENSE](LICENSE) if present; otherwise all rights reserved by the project
maintainers.
