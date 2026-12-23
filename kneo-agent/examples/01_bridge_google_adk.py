"""
Example 01 — Bridge pattern with Google ADK
============================================
Demonstrates how to use three different loop strategies (simple, react,
plan-act) against a single runner object.

Deprecated since 2.3.0: ``BridgeAgentFactory.for_google_adk`` and
``GoogleADKImpl`` are removed in 3.0, and running this example prints their
``DeprecationWarning``. New code should use
``AdapterAgentFactory.for_google_adk`` (example 04) to run a real ADK agent,
or the LangChain Bridge, ``BridgeAgentFactory.for_langchain()`` (example 03),
to keep a Kneo loop strategy. ``examples/cookbook/bridge_openai_compatible.py``
shows that Bridge on an OpenAI-compatible endpoint.

Note: ``BridgeAgentFactory.for_google_adk`` is a Kneo compatibility bridge
over ADK-shaped payloads (Kneo owns the loop). The runner it takes is an
object of your own with ``async run(session_id, payload) -> dict`` (a Gemini
``generateContent``-shaped request and response), like ``MockADKRunner``
below. No google-adk runner class provides that: an ``InMemoryRunner``
raises ``TypeError``. To run a real ADK agent, use
``AdapterAgentFactory.for_google_adk`` (see example 04). This example
deliberately demonstrates the Bridge path.

Run::

    python examples/01_bridge_google_adk.py
"""

import asyncio

from kneo_agent import AgentBuilder
from kneo_agent.patterns import BridgeAgentFactory
from kneo_agent.utils import ToolRegistry

# The registry keeps each tool's definition with its handler, so the agent
# gets both (``with_tool_registry`` below).
registry = ToolRegistry()


@registry.tool(
    name="get_weather",
    description="Return current weather for a city.",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
)
def get_weather(args: dict) -> str:
    return f"22 °C and sunny in {args['city']}."


class MockADKRunner:
    """The Bridge's runner contract: ``async run(session_id, payload) -> dict``.

    Yours would send the payload to Gemini's ``generateContent``. (This is
    not ``google.adk``'s ``InMemoryRunner``, whose ``run`` differs.)"""

    async def run(self, session_id: str, payload: dict) -> dict:
        return {
            "candidates": [{
                "content": {
                    "parts": [{"text": "The weather in Tokyo is 22 °C and sunny."}]
                }
            }]
        }


async def main() -> None:
    runner = MockADKRunner()

    # ── Simple strategy: one-shot, no loop (so no tools) ──────
    simple_runtime = BridgeAgentFactory.for_google_adk(runner, "s-001", strategy="simple")
    agent = (
        AgentBuilder()
        .with_name("ADK Simple Agent")
        .with_system_prompt("You are a helpful weather assistant.")
        .use_bridge(simple_runtime)
        .build()
    )
    result = await agent.run("What is the weather in Tokyo?")
    print(f"[{agent.runtime_name}]  {result.final_message}")

    # ── ReAct strategy: reason → act → observe loop ───────────
    react_runtime = BridgeAgentFactory.for_google_adk(runner, "s-002", strategy="react")
    agent2 = (
        AgentBuilder()
        .with_name("ADK ReAct Agent")
        .with_tool_registry(registry, skill_name="weather")
        .use_bridge(react_runtime)
        .build()
    )
    result2 = await agent2.run("What is the weather in Tokyo?")
    print(f"[{agent2.runtime_name}]  {result2.final_message}")

    # ── Plan-Act strategy: plan first, then execute ───────────
    plan_runtime = BridgeAgentFactory.for_google_adk(runner, "s-003", strategy="plan-act")
    agent3 = (
        AgentBuilder()
        .with_name("ADK PlanAct Agent")
        .with_tool_registry(registry, skill_name="weather")
        .use_bridge(plan_runtime)
        .build()
    )
    result3 = await agent3.run("What is the weather in Tokyo?")
    print(f"[{agent3.runtime_name}]  {result3.final_message}")
    if result3.metadata.get("plan"):
        print(f"  Plan used: {result3.metadata['plan'][:60]}…")

    # KEY INSIGHT: changing strategy requires ZERO changes to MockADKRunner.
    # Changing the runner requires ZERO changes to the loop strategies.
    print("\n✓ All three strategies ran against the same ADK runner.")


if __name__ == "__main__":
    asyncio.run(main())
