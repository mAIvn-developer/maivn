# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.7.2] - 2027-01-01

### Fixed

- When a run continues on another server during a platform update, the client sends a finished tool result again until that server takes it, for up to 45 seconds. The tool itself is not run again.

## [3.7.1] - 2026-12-31

### Fixed

- A selected choice reaches the tool as the type its argument declares: `bool`, `int`, `float` or a `Literal` value. Before, the tool received the label as text. If a label does not fit the declared type, the call fails and the tool does not run. Declare the argument as `str` to receive the label itself.

## [3.7.0] - 2026-12-30

### Added

- `client.review_action()` and `client.areview_action()` show the pending action and its inputs. Use the review to approve or decline. Changing the inputs requires a new review.
- A tool can identify the one choice that approves an action with `approval_choice`. Related actions can share a review with `approval_group` and `approval_group_handler`.
- Your own document vault. When a project admin chooses in the Portal that private documents are kept in your own vault, `client.resources.upload` saves the original and its private values in an encrypted folder on your system, and the platform stores only the redacted copy. The file is sent to the platform once to have its private details removed; the original is not stored there. Tools that run in your process, and the answers your program reads, get the real values. Set `MAIVN_VAULT_DIRECTORY` and `MAIVN_VAULT_KEY`, or pass `LocalVaultConfig`, and back up both: nobody can bring the originals back without them.
- `client.resources.open_original()` and `aopen_original()` return the exact original of a document in your own vault.
- `MCPServer.allow_document_values`, off by default, says whether a tool server may receive private values from those documents.
- By default a tool that received private document values cannot send a generated file. The call fails with `sdk_document_file_refused` and the run continues. For a project using its own vault, `own_vault_generated_files=True` lets the client keep supported file originals locally.
- A tool that declares a value from such a document in `private_data` or `known_pii_values` is refused with `sdk_document_value_declared`, because declared values are sent to the platform. Use the value in the message text instead.

### Changed

- Action reviews require maivn-contracts 0.1.13 or later.
- `client.resources.upload` first asks the platform where the project keeps private documents, once per client.
- `local_vault` can be passed together with your own `private_data_store`. It is then used for documents only. Before, this raised `ValueError`.

### Fixed

- The client can wait for a pending review without resending an answer whose delivery is uncertain.
- A run no longer gets stuck when the model asks for more than 256 tool calls in one step. The results are sent in groups. If the platform refuses tool results, the run now ends at once with that error. Before, it waited until its time limit.

## [3.6.0] - 2026-12-25

**Read this before you upgrade: `approval_policy='ask'` now stops tools that ran without asking before.** Up to 3.5.0, `'ask'` and `'deny'` had no effect on an ordinary tool. Now a run pauses at every tool with `'ask'` until a person answers, and a tool with `'deny'` is refused.

- Look for tools that set `approval_policy`. Remove it, or set `'allow'`, where a tool should run without asking.
- Give every tool with `'ask'` an `approval_handler`. Without one, its calls are refused. In Studio you approve in the conversation, and no handler is needed.
- Worker and webhook tools with `'ask'` are now refused, because nobody can approve them yet.
- Tools that list `delete`, `import`, `admin` or `impersonate` as plain names, such as `permissions=['delete']`, now need an approval too.
- When a person says no, a trigger's answer is no longer sent.

The platform applies the approval rules to older SDK versions as well, so check your tools even if you do not upgrade.

### Added

- `InvokeResponse.output_withheld` says that a run's answer is held back from the trigger's output because a person did not approve a step. `InvokeResponse.refused_tools` names the tools, up to 20, and how each was refused: the person said no, nobody answered in time, or the tool raised `RunRefusedError`. A process that serves an agent also logs a warning that names the tools and links to how to send a message after a No.
- `RunRefusedError`: a tool raises it when the person it asked said no. The call fails with the code `tool_refused_by_person`. The run completes, and its answer is not delivered unless a later call to that tool succeeds or, when the refused tool is not a final tool, a later call to the agent's final tool does. A final tool the run is forced to call, or that the platform runs by itself, does not count. A model that calls the tool gets the code, not the reason.
- `Swarm.serve()` and `Swarm.serving()`, with the same arguments as on `Agent`, so triggers can start a swarm that runs in your process. `maivn serve` accepts a swarm too.

### Changed

- Needs `maivn-contracts` 0.1.12, which holds the rule for which tools need an approval.
- When a trigger's run fails in a process you serve, the platform is told the type of the error, not its message. The message stays in your process, where the listener and your own logs still show it.
- A process you serve sends a run's answer again when the platform asks for it. If the process stops first, the delivery shows as failed.
- A tool with `approval_policy='ask'` that a person does not approve follows the same rule. **This changes existing triggers**: an agent that explains a refusal in its answer no longer sends that explanation to the trigger's output. To keep sending one, give an agent you run or serve yourself a final tool that writes it, without `force_final_tool`.
- `approval_policy='ask'` and `approval_policy='deny'` now apply to every tool. **This changes existing agents**: before, an ordinary tool with either value ran without asking. Now `'ask'` waits for a person and `'deny'` refuses the call. Tools without a policy, or with `'allow'`, work as before. Worker and webhook tools cannot be approved yet: with `'ask'` they are refused without asking anyone, and privileged ones are still refused whatever their policy is, also with `'allow'`.
- `permissions` accepts a list, tuple or set of names, such as `['delete']`, and a `PermissionFlag`. **This changes existing agents**: before, those forms were ignored. A tool that declares `delete`, `import`, `admin` or `impersonate` this way now needs an approval. Permissions named in more than one place, such as `metadata` and `permissions`, all count. An unknown name or another type raises an error when you register the tool.
- A tool with `approval_policy='ask'` and no `approval_handler` is refused at once instead of waiting for an answer that cannot come. The SDK logs a warning that names the tool when you register it and when a call is refused.
- The approval prompt is now `Approve this tool call?`, and the message of a refused call is `This tool needs an approval it does not have, so it did not run.` The code `tool_authorization_required` is unchanged.
- These approval rules also hold for runs from an older version of the SDK, and an answer held back after a No is not sent from an older process either. An older version does not have `RunRefusedError` or the warnings. With `'ask'` and no `approval_handler`, its run waits up to 30 minutes for an answer before the call is refused.

### Fixed

- Approving a tool call in Studio lets the tool run. Before, the call was refused after a Yes.
- `permissions`, `destructive` and `metadata` (with `approval_policy`) that you set with `@maivn.toolify` on a plain function now apply when you give that function to an agent or a swarm. Before, only a toolset read them. A policy you pass at registration still wins; a function marked `destructive` stays destructive, and its permissions count together with those you pass.
- With `verbose=True`, a tool's own `approval_handler` decides. Before, the terminal asked instead.

## [3.5.0] - 2026-12-21

### Added

- Email connection management commands in the CLI (`connect`, `status`, `deliveries`, `folders`, `pause`, `resume`, `disconnect`) with diagnostics and setup-message privacy defaults.
- Optional email filter arguments on `on_email` and shared external-sender text marking for claimed email fires.

### Fixed

- Redaction previews show local originals for request-level attachments alongside a system prompt.
- Terminal reporter flushes each output line as it is written.

### Changed

- Requires `maivn-contracts>=0.1.11,<0.2`.

## [3.4.0] - 2026-12-16

### Added

- Publish signed trigger events for a specific connection and sign in to the
  selected connection during setup.
- See why an AI request was paused or a spending limit stopped a step,
  including when a response is streamed.

## [3.3.0] - 2026-12-13

### Fixed

- An explicit response model now stays pinned across SDK call paths, including
  when the model is set on the client. Auto requests still use automatic routing.

### Changed

- SDK 3.3.0 requires Python 3.11 or newer. Recreate older virtual environments
  before upgrading Studio and Tools alongside the SDK.

### Security

- The event bridge uses Python’s standard JSON encoder and no longer requires
  `orjson`. Non-finite numbers still become `null`, and unencodable events
  keep their identifiers so clients can resume a stream.

## [3.2.0] - 2026-12-05

### Added
- Pre-run document outline, skew, tilt, folded/torn corner, and unfolded crease rectification: `Client.adjust_documents` / `aadjust_documents`, `Agent.adjust_documents` / `aadjust_documents`, `Swarm.adjust_documents` / `aadjust_documents`, and `DocumentAdjustmentResponse` (`.adjusted_messages()`, `.adjusted_bytes()`, `AdjustedDocumentItem`, `AdjustedDocumentPage`). Enabled by default (`enabled=True`) with optional `enabled=False` opt-out.
- Integrated `auto_adjust_documents: bool = True` (default on, optional `False` opt-out) on `RedactedMessage` and `preview_redaction` / `apreview_redaction`, surfacing per-page `document_adjustments` metadata in redaction previews.
- OR and nested decision gates. `require=` on `Agent.decide`, `Swarm.decide`, the structured-output, event and follow-up builders, `DecisionInvocationBuilder.decide` and `DecisionStep` accepts one gate expression built with `match(question, value_or_values)`, `all_of(*gates)` and `any_of(*gates)` from `maivn.decisions` (type `DecisionGate`). A mapping value may also be a collection, meaning any of those values: `{'severity': {'high', 'critical'}}`. Gates stay fail-open: only an accepted primary answer counts, so a fallback, low-confidence or failed answer is unknown, and a stage skips only when its whole gate is definitely false (`any_of` of a false and an unknown part does not skip). Unknown questions, undeclared choices, empty `all_of()`/`any_of()` and gates on `at='after'` stages are rejected when declared. `DecisionInvocationResult.skipped_gate` and `DecisionCallResult.skipped_gate` name the part of the gate that was false. Plain `Mapping[str, str]` gates behave, send and record exactly as before, and nothing new crosses the wire.

### Changed
- Requires `maivn-contracts>=0.1.9`.

## [3.1.0] - 2026-11-27

Fixes found while rebuilding the tutorial series on 3.0. Two defaults change: `events()` no longer prints, and normalized streams give one completion per tool call.

### Added
- `BoundThread.time_travel(checkpoint_id, message, *, branch_from_message_id=None, options=None)` and `atime_travel` wait for the forked run, execute SDK-local tools as `invoke` does, and return an `InvokeResponse`. `time_travel_stream` and `atime_travel_stream` stream it.
- `client.skills.delete(skill_id)` and `adelete` delete a first-class skill (`Skill.memory_id`) and return `SkillDeleteResponse`.
- `batch` and `abatch` take `return_exceptions=False`. When true, a failing item returns its exception in place and the other results are kept. The return type stays `list[InvokeResponse]` unless `return_exceptions=True` is passed.
- `Agent.preview_redaction` / `apreview_redaction` (and on `Swarm`) preview exactly the messages the scope sends, including its system prompt, so the approved preview matches the run.
- `client.jobs.wait(session_id, *, timeout=None, poll_interval=2.0)` and `async_wait` poll a hosted job until it ends; they raise `TimeoutError` on timeout.
- `HostedJobLocalToolsError` (with `.tool_names`) for the platform's `hosted_job_local_tools_unsupported` refusal.
- Approval handlers that declare `tool_name`, `arguments` or `call_id` (or `**kwargs`) receive them. `arguments` is a read-only copy of the call's real arguments, private values as placeholders, which the platform sends only to the SDK process that started the run; stored checkpoints, thread history, Portal, Studio, run events and webhooks keep them empty. The approval is bound to those exact arguments, so approving one set does not let the same call run with another. It matches by call identity only where the platform binds arguments after approval (a deferred-interrupt placeholder, or a tool with an agent dependency), or when a platform that does not send approval arguments shows a tool with parameters with none.
- `client.memory.delete_user(user_id)` and `adelete_user` hard-delete one end user's memory (insights, conversational facts, learned skills and extraction receipts) and return `MemoryUserDeleteResponse` with the counts. The platform writes an audit record and needs migration 090.
- `RunOptions.agent_name`. Agents send their `agent_id` and name with delegated runs, so parent and child are labelled the same way in traces (needs `maivn-contracts` 0.1.8).
- `maivn connections webhook-secret` creates or rotates the signing secret an `on_webhook` trigger needs, and `maivn connections send-test` signs a sample delivery locally and posts it to the hosted receiver (generic, Stripe, GitHub and email-inbox connections; `--body-file` replays a saved body). The secret is never sent or printed.
- `maivn dev-tunnel` against a hosted platform prints that platform's own public receivers instead of forwarding.
- Verbose output shows a `Cycle n/m` marker at each cycle boundary when `max_cycles` is set; normalized streams carry it as an `enrichment` event with phase `cycle_started`.

### Changed
- Requires `maivn-contracts>=0.1.8`.
- `events()` on `Agent`, `Swarm` and decision builders defaults to `auto_verbose=False`. Pass `auto_verbose=True` for the previous terminal output.
- Normalized streams emit one `completed` tool event per call, carrying the result and the tool's real type (`func` for a local function, not `system`). Telemetry reports one `system_tool_complete` per local tool. A completion that carries the result is still reported after an earlier bare echo of the same call. Bridges keep sending a completed tool's result as `system_tool_complete`, as frontends expect.
- `batch` and `abatch` share one default concurrency, `min(32, os.cpu_count() + 4)` capped at the number of inputs. `abatch` previously started every input at once.
- When a final tool's Pydantic model is known, `response.result` is that model instance instead of a dict.
- `Swarm.invoke(force_final_tool=True)` raises `ValueError` locally when two members set `use_as_final_output`, as documented.
- Agent and swarm system prompts are sent turn-scoped on invoke paths, so thread history no longer repeats them each turn.
- Verbose output: a call blocked by a `before_execute` hook prints `Blocked <tool>: <reason>` and counts under `Tools Blocked`, not `Tools Executed`; a sub-agent's final answer is printed once; plain-tier swarm member output prints as whole lines prefixed `[Member]`; the session line shows the requested tier or model instead of always `model auto`.
- A stdio MCP server that dies at startup raises an error naming the server and exit code; its stderr tail is logged locally at WARNING on `maivn.mcp`, with secret values redacted, and never sent to the model.
- `VaultSetupError` names `InMemoryPrivateDataStore()` for offline tests; a bare 503 from redaction review explains the vault configuration it needs; `thread_user_mismatch` gets an explanatory message.
- `jobs.start` refuses SDK-local Python tools with a `ValueError` naming them.

### Fixed
- A tool that outruns `tool_execution_timeout` no longer loses the run's answer: a late result rejected with 409 `invoke_not_running` or 404 `unknown_tool_call` is logged and the stream continues.

## [3.0.0] - 2026-11-22

The next release is 3.0.0, a breaking release: the SDK no longer accepts any setting that has no effect. Five settings now reach real controls, and every other setting that did nothing was removed. A removed name fails, and most say what to use instead. See `MIGRATION.md` and the platform documentation's "Upgrading to SDK 3" page.

### Added
- `invoke`, `stream` and the other message inputs accept chat-style dictionaries such as `{'role': 'user', 'content': '...'}`. The role selects the message class (`user`, `assistant`, `system` or `tool`), and the other keys are the same fields that class takes.
- `max_cycles` on `Agent`, `Swarm`, `RunOptions` and each run call (`invoke`, `ainvoke`, `stream`, `astream` and the time-travel streams) caps a run's model-loop cycles, from 1 to 1000. The platform runs the smaller of this value and its own cap of 20. A per-call value beats `RunOptions`, which beats the scope. It replaces `orchestration_config.max_cycles` and needs a platform release that accepts `RunConfig.max_cycles`; it is not sent when unset.
- `MemoryRetrievalConfig.insight_relevance_floor` now takes effect: it is sent as the recall similarity floor (0 to 1) for broadly recalled skills, insights and unbound resources. It is not sent when unset, and it needs a platform release that accepts `memory.retrieval.minimum_similarity`.
- `ToolBlockedError(reason)` lets a `before_execute` hook refuse one tool call. The tool does not run, the model receives a refusal for that call with the code `tool_blocked_by_hook`, and the run continues. It works for per-tool hooks and for scope hooks in `hook_execution_mode='tool'`, on function, model and MCP tools. The `hook_fired` event reports the firing with `status='blocked'`. When the call could carry private data (private data on the run, a private-data dependency, or a private workspace), the reason is replaced with fixed text. The reason reaches the model only on a platform release that includes `tool_blocked_by_hook`; an earlier platform gives the model the code with generic text. Raised from an `after_execute` hook, a `'scope'` or swarm `'agent'` mode hook, or the tool itself, it is handled like any other exception. Any other exception from a hook still leaves the tool running, as before.
- When the platform refuses a run start because your organization already has as many runs in progress as its plan allows (HTTP 429, code `concurrent_jobs_limit_reached`), the SDK waits and sends the same start again. This covers `invoke`, `stream` and their async forms, `start_thread`, `post_thread_message`, the time-travel calls and `jobs.start`, on the sync and async paths. Answers that resume a paused run get the same refusal and are waited out the same way: `submit_approval` and `submit_interrupt_response` on `Client`, `submit_approval` on `Agent` and `Swarm`, their async forms, and the answers the SDK sends for you while a run streams (tool approvals and follow-up questions). The platform refuses an answer before it records it, so the identical answer is sent again. Each wait is the `retry_after` the platform sends, else the `Retry-After` header, else 5 seconds, kept between 1 and 30 seconds, and each wait is logged on the `maivn` logger. `concurrent_jobs_wait_seconds` on `Client`, `ClientConfig` and `ClientConfig.from_sources()` sets the total wait for each start or answer (default 60 seconds, `0` raises at once, at most 600). When the next wait would go past it, the SDK raises the new `ConcurrentJobsLimitError`, a `MaivnHTTPError` with `in_progress`, `limit` and `plan` (each `None` when the platform did not send it) and `retry_after`. It is not a `PlanLimitExceededError`. No other 429 or error is retried.
- `Agent.close()` stops the agent's own MCP servers and releases the connection pools of a client the agent created. `Swarm.close()` releases the pools of a client the swarm created. Neither closes a `Client` that was passed in, and both are safe to call twice.

### Changed
- `tool_execution_timeout` (on `Client`, `ClientConfig`, the builders, `MaivnConfiguration.execution.tool_execution_timeout_seconds` and `RunOptions`) is now sent as each SDK tool's timeout. A tool that runs longer ends with a timeout, and the value also bounds how long a human-approval tool waits. The default is 600 seconds (was 900, which was never sent; every tool already ran under the 600-second cap), values above 600 are sent as 600, and `ClientConfig.tool_execution_timeout` is now a `float`.
- Per-call `allow_private_in_system_tools` on `invoke`, `ainvoke`, `stream` and `astream` now takes effect and wins over the scope's value and over `system_tools_config.allow_private_data`.
- `MaivnConfiguration` and its sections, `MCPServer` and `MCPAutoSetup` refuse unknown fields instead of ignoring them.
- `Agent` loses two dataclass fields (`max_results` and `orchestration_config`), so every field after `timeout` moves one or two places earlier for callers that pass them by position. `Swarm` loses `orchestration_config`, moving the fields after `system_tools_config` one place earlier. `max_cycles` is keyword-only on both.

### Removed
- `max_results` on `Agent` and `RunOptions`: the platform has no tool-search result bound.
- `orchestration_config`, `SessionOrchestrationConfig`, `Agent.resolve_orchestration_config()`, `Swarm.resolve_orchestration_config()` and the type aliases `OrchestrationMode`, `FinalOutputMode` and `StopStrategy`. Use `max_cycles` for the cycle cap and `@depends_on_reevaluate` to re-run a tool; the other fields have no replacement.
- `dependency_wait_timeout` and `total_execution_timeout` on `Client`, `ClientConfig`, `ClientConfig.from_sources()`, `ConfigurationBuilder.from_environment()`, `ClientBuilder.from_environment()` and `RunOptions`, the matching `Client` properties, and `execution.dependency_wait_timeout_seconds` and `execution.total_execution_timeout_seconds` in `MaivnConfiguration`. For a run time limit, run the work as a hosted job with `HostedJobOptions(max_duration_seconds=...)`.
- Per-call `metadata` on `invoke`, `ainvoke`, `stream`, `astream` and the structured-output builder. It was never sent.
- `SessionExecutionConfig`, `SwarmConfig`, `SwarmAgentConfig`, `StructuredOutputConfig`, `MemoryAssetsConfig`, `MemorySkillConfig` and `MemoryResourceConfig`, which the SDK exported but never built or sent.
- `MemoryConfig.summarization_enabled`, `MemoryRetrievalConfig.candidate_limit`, `MemorySkillExtractionConfig.confidence_threshold`, `MemoryInsightExtractionConfig.min_relevance_score` and `sharing_scope` on both extraction configs.
- In `MaivnConfiguration`: `server.mock_base_url`, `server.max_retries`, `server.deployment_timezone` (set `MAIVN_DEPLOYMENT_TIMEZONE` instead), `execution.default_timeout_seconds` (use `server.timeout_seconds`), `execution.pending_event_timeout_seconds`, `execution.enable_background_execution`, `execution.max_parallel_tools`, and the whole `logging` section (`level`, `format_string`, `enable_timing_logs`); use `maivn.configure_logging()` or the standard `logging` module.
- `MCPServer.tool_overrides`, `MCPServer.resolve_tool_override()`, `ToolOverride`, `MCPServer.raise_on_tool_error`, `MCPServer.soft_error_handling`, `MCPSoftErrorHandling` and `MCPAutoSetup.working_dir` (use `MCPServer.working_dir`).

### Fixed
- A single message dictionary is one message. It used to be read key by key and sent as two user messages.
- A value that is not a message, or a dictionary without a known role, raises a `TypeError` that names what is accepted, in place of a list of content-type validation errors.
- Spaces and line breaks around an API key are trimmed, whether the key comes from `api_key=`, `MAIVN_API_KEY` or `ClientConfig`. A key with a space, line break or control character inside it raises `ConfigurationError` before any request, and the message does not repeat the key.

## [2.8.2] - 2026-11-20

### Changed
- Requires private-data-vault >=0.1.2,<0.2. Upgrading maivn now also upgrades an older private-data-vault, so reading a thread no longer fails on vault setup that was interrupted and left empty.

## [2.8.1] - 2026-11-19

### Changed
- Private values the platform's privacy shield finds during a run now come back to your process when the run ends. They are kept in that thread's local private-data store and sent back on later calls on the same thread; the platform keeps none of them after the run. `store.forget(thread_id)` deletes them. If the local store cannot keep them, the run's answer is unaffected and the next turn shows placeholders for those values.

### Fixed
- Verbose terminal output leaves provider attempt timing, token counts, and receipt IDs on the raw stream. The terminal still shows model selection, tool progress, errors, spend warnings, and the final response.
- Reading a thread no longer tries to open a local private-data vault whose setup was interrupted and left empty, with private-data-vault builds that can report it.

## [2.8.0] - 2026-11-17

### Added
- Reasoning levels `xhigh` and `max` for the deepest reasoning a model offers. A model that lacks the requested level runs at the nearest level it does offer (a weaker one when one exists). Higher levels use more tokens and take longer.

### Changed
- Requires maivn-contracts >=0.1.6,<0.2.

## [2.7.0] - 2026-11-10

### Added
- Task-list update events and normalized task-list snapshots.

### Changed
- Requires maivn-contracts >=0.1.5,<0.2.

### Fixed
- Reuse the verifying TLS context in default connection pools.
- Improve Studio installation guidance for project and uv environments.
- Attribute delegated child events and streamed text to the correct sub-agent.

## [2.6.0] - 2026-11-06

### Added
- Thread-bound redaction previews group equal normalized values across text and pictures. `review_redaction()` / `areview_redaction()` apply key-only merges, undo and releases; `approve_redaction()` / `aapprove_redaction()` retain the reviewed copy in configured private custody. Approved copies survive ticket expiry for the same thread and exact inputs.

### Changed
- Requires maivn-contracts 0.1.4 for thread-bound redaction review and approval.

### Fixed
- `maivn studio` names the Python interpreter missing Studio, points to an existing project environment with activation and `uv run` commands, and targets installation guidance to that interpreter or its uv tool environment. Interactive installation names its target before asking.
- Reuse the cached verifying TLS context in default connection pools instead of loading the certificate bundle again for each pool.
- `normalize_stream_event` and `normalize_stream` now attribute a delegated child run (a swarm member or delegated agent) to a named sub-agent. The child's `assignment_received` and `assignment_completed` become an `agent_assignment` whose id is the child session id, named from the child's `agent_id` (`case_law_analyst` reads as "Case law analyst"; names with spaces stay as written), and a child that ends with `status: "failure"` closes as `failed`. The child's streamed `assistant_chunk` text is keyed to that same id. Before, a child's text was projected like the run's own answer, so a UI built on `maivn.events` showed sub-agent text as the answer, and parallel swarm members overwrote each other. `NormalizedStreamState` gains `subagent_identities` to remember each child's name between its start and end; pass the same state for the whole stream.

## [2.5.0] - 2026-10-29

### Added
- Explicit per-tool `approval_policy='ask'` with a local `approval_handler`, plus `'deny'` and `'allow'` choices. Omitting the policy preserves privileged-tool refusal, and nested tools retain their owner's policy.
- The `agent.toolify()` builder's `depends_on_tool(...)` accepts `result_scope`, matching the `depends_on_tool` decorator.

### Changed
- Requires maivn-contracts 0.1.3 for the tool approval policy.
- An `Agent` or `Swarm` created with `agent_id=` now runs, binds its resources and authors its skills under that id, the same id `serve()` already announced. Before, all of these used `name`, so memory stored for the `agent_id` was never recalled. Scopes without `agent_id` are unchanged. If you set an `agent_id` that differs from `name`, memory and resources saved earlier under the name are not visible to the new runs.

### Fixed
- `depends_on_await_for` is now enforced. The SDK sends each declaration with the invocation, and the platform holds the waiting tool until the referenced tool has completed successfully in the same run. A waiting call requested in the same batch as the referenced tool runs after it; otherwise the call is refused with a retryable `tool_await_for_pending` error and never reaches your code. With `timing='before'` the referenced tool waits for the declaring tool. `instance_control` pairs the nth waiting call with the nth completion (`'each'`), needs one completion (`'first'`), needs the latest requested call to have succeeded (`'last'`), or needs every requested call finished with at least one success (`'all'`). A tool the platform schedules itself waits silently instead of being refused. Requires a platform release with await-for support; an older server rejects the request with a 422 whose message says it is too old for `depends_on_await_for`.
- `depends_on_reevaluate` with `timing='after'` and `instance_control='first'` or `'last'` now sets a boundary: after the first referenced call, or after the last one in the turn.
- `depends_on_await_for` and `depends_on_reevaluate` references by function, method or model now resolve to the tool's registered name, so a tool registered with a custom `name=` matches. A reference that matches no tool of the declaring agent raises `ConfigurationError` before anything is sent, and so does one that names another agent's tool: each agent's tools run in their own run, so a control must reference a tool of the same agent.
- Controls declared on a delegate agent's tools or a swarm member's tools are now sent and enforced in the child run that executes those tools.
- `MCPServer(max_calls_per_minute=..., max_calls_per_day=...)` now limits tool calls. Over the minute limit a call waits for a free slot; over the daily limit it raises `MCPRuntimeError` without contacting the server. Both values must be at least 1.
- `mount_events(app)` no longer breaks the host app's OpenAPI schema; `/docs` and `/openapi.json` work with the events route mounted.

## [2.4.0] - 2026-10-28

### Added
- `Client.preview_redaction(...)` shows exactly what a run would send to the model provider before you run it, including covered picture regions; it waits up to 300 seconds by default.
- `approved_messages()` and `RunOptions.redaction_preview_id` run on an approved redaction, so the provider receives the copy you reviewed.
- A client-level default customer id for trusted backends.

### Changed
- Every httpx client reuses the shared TLS context.
- Requires maivn-contracts 0.1.2 for the redaction preview models.

## [2.3.0] - 2026-10-23

### Added
- Explicit bounded hosted jobs with detached start, durable status, cancellation and expense ceilings.
- Customer-scoped memory, resource and skill management through trusted backend customer assertions.
- Decision image inputs, `DecisionApp`, and decision-only runs through `decision_run`.

### Fixed
- Hardened event privacy, streamed cleanup, tool authorization and request validation.
- Require maivn-contracts 0.1.1 so clean installations include the contracts used by these APIs and their canonical schema data.

## [2.2.0] - 2026-10-09

### Added
- Expanded the SDK README decision reference with request/result contracts, routing and fallback errors, ordered/native batches, invocation stages and streaming, typed arguments, managed function/tool dependencies, candidate matching, categorized usage and privacy guidance.
- `InvokeResponse.privacy_guidance` exposes advisory over-redaction suggestions from the final event, including the delivered value. Guidance never changes redaction or unhides model input. It is omitted from the response representation to avoid incidental diagnostic output, but remains present in model/JSON serialization; do not log or persist it.
- `maivn.decisions`: categorical decisions with a caller-owned fallback (`DecisionClient`, fluent `decide(...)` builders, decision arguments, dependencies and candidate matching). Every primary decision goes through the mAIvn platform (`POST /v1/decisions`) with your normal mAIvn API key and `MAIVN_BASE_URL`. The platform picks the decision model from its signed catalog, shields explicitly marked private values in each request, and bills the call to your project. Results carry the served model and the platform's token receipt. There is no decision-model key and no model name to configure. `DecisionClient(fallback=..., config=..., authorize=..., client=None)` approves each request locally before anything is sent; only requests declared `privacy='public'` are sent. Values you mark private with `DecisionRequest(private_data={key: value})` are shielded into placeholders by the platform before the decision model sees them, and a placeholder verdict is resolved back locally.

### Fixed
- Declared private values inside cyclic event payloads cannot escape through history, replay, SSE or packet observers. Plain cyclic payloads remain unchanged.

## [2.1.0] - 2026-10-03

### Added
- `Client.astream` and `Agent.astream` accept `cancel_on_close=False`. Opting in cancels the accepted root invocation when the stream closes before a root final or error, including an interrupt awaiting input. Cancellation cleanup waits at most two seconds; failures preserve the original stream failure. The default retains disconnect and replay behavior.

### Fixed
- `EventBridge` no longer sends the raw value of a `PrivateData` to clients. SSE frames, `get_history()`, replays and `on_packet` observers now receive `{"__private__": true, "label": ..., "pii_type": ...}` in its place, for both audiences and at any depth, including inside dataclasses and pydantic models. Your own objects are left unchanged.

## [2.0.0] - 2026-09-28

The 2.x line targets mAIvn Platform v2. It is not a drop-in upgrade from 0.4.x; the client, configuration and CLI changed with the platform.

### Changed
- Runtime contracts come from the maivn-contracts package. maivn-shared is no longer used.
- Encrypted local storage for private data uses the private-data-vault extension (abi3 wheels for Python 3.10 and later).
- Python 3.10 is the minimum for the SDK. maivn-tools needs 3.12.
- Migration notes: see MIGRATION.md in this repository.

### Removed
- Runtime dependencies on docstring-parser, prompt-toolkit, python-dotenv and tzlocal.
- rich is now the optional extra maivn[rich].

## 0.4.3 and earlier

The 0.x history lives on the `v0.4.3` tag of this repository.
