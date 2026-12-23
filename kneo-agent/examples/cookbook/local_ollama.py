"""
Cookbook — Local LLM via Ollama (or any OpenAI-compatible server)
=================================================================
Point Kneo Agent at an OpenAI-compatible HTTP endpoint to run an
agent fully on-prem. The same pattern works for vLLM, llama.cpp's
``llama-server``, LocalAI, or any other server that speaks the
OpenAI chat-completions API.

This uses the OpenAI Agents SDK runtime, where the SDK makes the model calls,
so a ``wrap_model_call`` middleware doesn't run. For every middleware hook on
the same kind of server, see ``bridge_openai_compatible.py`` (the Bridge
runtime through LangChain's ``ChatOpenAI``).

The SDK does not start a local server for you — bring up Ollama (or
your equivalent) yourself first::

    ollama pull llama3.1
    ollama serve

Real-world usage — one call::

    from kneo_agent import build_sync_agent

    agent = build_sync_agent(
        "openai",
        base_url="http://localhost:11434/v1",
        model="llama3.1",
        system_prompt="You are a concise assistant.",
    )
    print(agent.chat("What is 2 + 2?"))

Or against the explicit factory if you want fine-grained control::

    from kneo_agent import AgentBuilder
    from kneo_agent.patterns import NativeRuntimeFactory

    runtime = NativeRuntimeFactory.for_openai(
        base_url="http://localhost:11434/v1",
        model="llama3.1",
    )
    agent = (
        AgentBuilder()
        .with_name("Local LLM Agent")
        .with_system_prompt("You are a concise assistant.")
        .use_runtime(runtime)
        .build()
    )

Config-file / env-var alternative
---------------------------------
If you'd rather not pass ``base_url=`` in code, the underlying
``openai.AsyncOpenAI`` client honours the ``OPENAI_BASE_URL`` (and
``OPENAI_API_KEY``) environment variables. Construct the factory *without*
``base_url`` / ``api_key`` and export them in the environment instead::

    export OPENAI_BASE_URL=http://localhost:11434/v1
    export OPENAI_API_KEY=kneo-local-llm   # any non-empty value for most local servers

    import agents

    agents.set_default_openai_api("chat_completions")
    runtime = NativeRuntimeFactory.for_openai(model="llama3.1")  # picks up the env vars

The ``set_default_openai_api`` line matters. With ``base_url=``, kneo calls the
server's chat-completions API. Without it, the OpenAI Agents SDK picks the API,
and its default is ``/v1/responses``, which not every compatible server has.
(Passing ``base_url=`` to the factory takes precedence over the env var.)

This script uses a mock OpenAI-Agents runner so it runs offline in CI.
Replace the mock with no ``runner=`` argument to talk to your live
local server.

Run (needs the ``[openai]`` extra: ``pip install 'kneo-agent[openai]'``)::

    python examples/cookbook/local_ollama.py
"""

import asyncio
from types import SimpleNamespace

from kneo_agent import AgentBuilder
from kneo_agent.patterns import NativeRuntimeFactory


class _OfflineRunner:
    """Stand-in for the OpenAI Agents SDK runner so this example runs
    in CI without a live local model. In your own code you don't need
    this — drop the ``runner=`` argument and the SDK provides one."""

    async def run(self, starting_agent, input, max_turns=10):
        return SimpleNamespace(
            final_output="2 + 2 = 4.",
            new_items=[],
            raw_responses=[object()],
        )


async def main() -> None:
    runtime = NativeRuntimeFactory.for_openai(
        base_url="http://localhost:11434/v1",
        api_key="ollama",  # most local servers ignore this
        model="llama3.1",
        runner=_OfflineRunner(),
    )
    agent = (
        AgentBuilder()
        .with_name("Local LLM Agent")
        .with_system_prompt("You are a concise assistant.")
        .use_runtime(runtime)
        .build()
    )
    result = await agent.run("What is 2 + 2?")
    print(f"Runtime:   {agent.runtime_name}")
    print(f"Answer:    {result.final_message}")


if __name__ == "__main__":
    asyncio.run(main())
