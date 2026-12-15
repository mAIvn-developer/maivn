# Migrating to maivn 3.3

Use Python 3.11 or newer. Create a fresh virtual environment and reinstall
your dependencies. If you use Studio or Tools, upgrade them to 2.7.0 and
3.1.0 respectively. Regenerate your lockfile and check `python -m pip check`.
The SDK no longer installs `orjson`. If another dependency still needs it,
review that package separately.

# Migrating to maivn 3.0

maivn 3.0 removes every setting that was accepted and had no effect, and wires five settings to the controls they named. A removed name now raises `TypeError` (a keyword) or a pydantic `ValidationError` (a model field), and most messages say what to use instead. Nothing else about the platform API changes.

## Settings that now take effect

- `tool_execution_timeout` is sent as each tool's timeout. The default is 600 seconds (was 900, never sent; every tool already ran under 600); values above 600 are sent as 600. A short value ends a slow tool, and it also bounds how long a human-approval tool waits.
- `Agent.close()` and `Swarm.close()` release what the scope opened itself: an agent's MCP servers, and the connection pools of a client the scope created. A `Client` you passed in is never closed.
- Per-call `allow_private_in_system_tools` wins over the scope's value.
- `MemoryRetrievalConfig.insight_relevance_floor` is sent as the recall similarity floor (0 to 1). It needs a platform release with `memory.retrieval.minimum_similarity`.
- `max_cycles` (new; on `Agent`, `Swarm`, `RunOptions` and each run call) caps a run's model-loop cycles; the platform never runs more than 20. It needs a platform release with `RunConfig.max_cycles`.

Both new options are sent only when you set them, so code that does not use them works against any platform release.

## Removed settings

| Removed | Use instead |
| --- | --- |
| `max_results` (`Agent`, `RunOptions`) | No replacement. |
| `orchestration_config`, `SessionOrchestrationConfig`, `resolve_orchestration_config()`, `OrchestrationMode`, `FinalOutputMode`, `StopStrategy` | `max_cycles` for the cycle cap; `@depends_on_reevaluate` to re-run a tool. No replacement for the other fields. |
| `dependency_wait_timeout`, `total_execution_timeout` (`Client`, `ClientConfig`, builders, `RunOptions`, `Client` properties) and the matching `execution.*_seconds` fields | For a run time limit, run a hosted job with `HostedJobOptions(max_duration_seconds=...)`. |
| Per-call `metadata` on `invoke`, `ainvoke`, `stream`, `astream` | No replacement. |
| `SessionExecutionConfig`, `SwarmConfig`, `SwarmAgentConfig`, `StructuredOutputConfig`, `MemoryAssetsConfig`, `MemorySkillConfig`, `MemoryResourceConfig` | No replacement; the SDK never sent them. |
| `MemoryConfig.summarization_enabled`, `MemoryRetrievalConfig.candidate_limit`, `MemorySkillExtractionConfig.confidence_threshold`, extraction `sharing_scope` | No replacement. |
| `MemoryInsightExtractionConfig.min_relevance_score` | `retrieval.insight_relevance_floor` filters what recall returns. |
| `MaivnConfiguration`: `server.mock_base_url`, `server.max_retries`, `execution.pending_event_timeout_seconds`, `execution.enable_background_execution`, `execution.max_parallel_tools` | No replacement. |
| `server.deployment_timezone` | The `MAIVN_DEPLOYMENT_TIMEZONE` environment variable. |
| `execution.default_timeout_seconds` | `server.timeout_seconds`. |
| The `logging` section (`level`, `format_string`, `enable_timing_logs`) | `maivn.configure_logging()` or the standard `logging` module. |
| `MCPServer.tool_overrides`, `ToolOverride`, `resolve_tool_override()`, `raise_on_tool_error`, `soft_error_handling`, `MCPSoftErrorHandling` | No replacement. |
| `MCPAutoSetup.working_dir` | `MCPServer.working_dir`. |

## Positional arguments

`Agent` lost two dataclass fields, `max_results` and `orchestration_config`. Code that passes `Agent` fields after `timeout` by position must switch to keywords: `model` was the 9th positional argument and is now the 8th, and fields after `system_tools_config` move two places. `Swarm` lost `orchestration_config`; fields after `system_tools_config` move one place earlier. `max_cycles` is keyword-only on both.

## Unknown fields

`MaivnConfiguration` and its sections, `MCPServer` and `MCPAutoSetup` now refuse fields they do not know, where they used to ignore them.

## Hooks can block a tool call

A `before_execute` hook can now raise `maivn.ToolBlockedError('reason')` to refuse that one call; see the Tools guide. Existing hooks are unaffected: any other exception is still reported and the tool still runs. If you read `hook_fired` events, expect a third `status`, `'blocked'`, next to `'completed'` and `'failed'`. The hook's reason reaches the model only on a platform release that includes this change; on an earlier one the model still receives the refusal and its code, with generic text in place of your reason.

## Run starts and resumes wait at the concurrent-job limit

When your organization already has as many runs in progress as its plan allows, a new run start is refused with HTTP 429 and the code `concurrent_jobs_limit_reached`, and so is an answer that would resume a paused run (an approval, an interrupt response or a follow-up answer). The SDK now waits and sends the same request again, for up to 60 seconds in total, before it raises `maivn.ConcurrentJobsLimitError`. Set `concurrent_jobs_wait_seconds` on `Client` or `ClientConfig` to change that budget, or to `0` to get the error at once.

# Migrating from maivn 0.4.x to 2.0

maivn 2.0 is the SDK for mAIvn Platform v2. The 0.4.x line targeted the previous platform, which is retired, so this is a new major version rather than an in-place upgrade. This page covers the packaging facts; the platform documentation at https://developer.maivn.io covers the API.

## Install

```bash
pip install "maivn==2.0.0"
pip install "maivn[fastapi,otel,rich]==2.0.0"   # optional extras
pip install "maivn-tools==2.0.0"                # optional connectors, Python 3.12+
```

These pins describe the historical 2.0 release. Follow the current installation
instructions above for a new project.

## What changed in the package

| | 0.4.3 | 2.0.0 |
| --- | --- | --- |
| Contracts | `maivn-shared` | `maivn-contracts` (new package, 0.1.0) |
| Private data storage | not included | `private-data-vault` (new package, 0.1.0, Rust extension with abi3 wheels) |
| HTTP client and models | not declared | `httpx`, `pydantic` 2.13.5 or later, `pydantic-settings` |
| Terminal output | `rich` required | `rich` optional, via `maivn[rich]` |
| Removed dependencies | | `docstring-parser`, `prompt-toolkit`, `python-dotenv`, `tzlocal` |
| Console script | `maivn` | `maivn` (unchanged name) |

`maivn-shared`, `maivn-studio` and the 0.4.x releases stay on PyPI for the retired platform; they are not part of 2.0.

## Where to look next

- Changelog: `CHANGELOG.md` in this repository.
- The 0.4.3 source is preserved on the `v0.4.3` tag of this repository.
