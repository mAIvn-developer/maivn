# mAIvn SDK for Python

Build AI agents from ordinary Python functions. mAIvn runs the models, coordinates the steps, asks for approval where you want it, and keeps a record of every run.

[Quickstart](https://developer.maivn.io/docs/getting-started) · [Documentation](https://developer.maivn.io/docs) · [Examples](https://github.com/mAIvn-developer/maivn-demos) · [Changelog](https://github.com/mAIvn-developer/maivn/blob/master/CHANGELOG.md)

## Install

```bash
pip install maivn
```

You need Python 3.11 or newer and an API key from the [Developer Portal](https://developer.maivn.io/signup). Set the key as `MAIVN_API_KEY`.

## Your first agent

```python
import os

from maivn import Agent


def get_weather(city: str) -> dict:
    """Get the current weather for a city."""
    return {"city": city, "temp_f": 72, "conditions": "sunny"}


agent = Agent(
    name="Weather Assistant",
    api_key=os.environ["MAIVN_API_KEY"],
    system_prompt="Answer weather questions. Use your tools when they help.",
    tools=[get_weather],
)

print(agent.invoke("What's the weather in Austin?").response)
```

The type hints and the docstring tell the agent what the tool does. The function runs in your process. A run calls the hosted platform and counts toward your plan.

## What you can build

| | Guide |
| --- | --- |
| Tools from functions, classes and models | [Tools](https://developer.maivn.io/docs/tools) |
| Answers in the shape your code expects | [Structured output](https://developer.maivn.io/docs/structured-output) |
| Steps that wait for a person | [Interrupts and approvals](https://developer.maivn.io/docs/interrupts) |
| Private fields kept out of model requests | [Private data](https://developer.maivn.io/docs/private-data) |
| Several agents on one job | [Multi-agent](https://developer.maivn.io/docs/multi-agent) |
| Conversations that remember | [Memory and recall](https://developer.maivn.io/docs/memory-and-recall) |
| Runs that start on a schedule or an event | [Scheduling](https://developer.maivn.io/docs/scheduled-invocation) and [connected triggers](https://developer.maivn.io/docs/connected-triggers) |
| Typed yes, no and multiple-choice decisions | [Decisions](https://developer.maivn.io/docs/decisions) |
| Tools from MCP servers | [MCP](https://developer.maivn.io/docs/mcp) |

## Work alongside it

- [**mAIvn Studio**](https://github.com/mAIvn-developer/maivn-studio) runs and inspects your agents on your own computer.
- [**maivn-tools**](https://github.com/mAIvn-developer/maivn-tools) adds more than 170 ready-made toolsets.
- [**maivn-demos**](https://github.com/mAIvn-developer/maivn-demos) has a runnable example for each lesson in the video series.

## Before you go to production

Limits, streaming, batches, encrypted local storage, hosted jobs and email connections are covered in the [detailed reference](https://github.com/mAIvn-developer/maivn/blob/master/REFERENCE.md). Read [Reliability](https://developer.maivn.io/docs/reliability) and [Best practices](https://developer.maivn.io/docs/best-practices) too.

Upgrading from an earlier major version? See [MIGRATION.md](https://github.com/mAIvn-developer/maivn/blob/master/MIGRATION.md).

## Help

Report a bug in [Issues](https://github.com/mAIvn-developer/maivn/issues). Leave API keys and customer data out of reports. For anything private, write to hello@maivn.io.

Apache 2.0. See [LICENSE](https://github.com/mAIvn-developer/maivn/blob/master/LICENSE).
