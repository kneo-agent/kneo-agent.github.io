"""
Cookbook — The Bridge runtime on an OpenAI-compatible endpoint
==============================================================
Run an agent on any server that speaks the OpenAI chat-completions API (vLLM,
Ollama's ``/v1``, llama.cpp's ``llama-server``, LocalAI, LiteLLM, a corporate
gateway) through the **Bridge** runtime. Kneo then runs the agent loop itself,
so **every middleware hook runs**: ``wrap_run``, ``wrap_model_call`` (each model
request and response) and ``wrap_tool_call`` (each tool call).

Bridge or Native?
-----------------
``NativeRuntimeFactory.for_openai(base_url=...)`` (see ``local_ollama.py``) also
reaches an OpenAI-compatible server, but there the OpenAI Agents SDK runs the
loop: it makes the model calls, so ``wrap_model_call`` doesn't run, and it runs
the tools, so ``wrap_tool_call`` runs only with
``AgentBuilder.with_tool_middleware_on_native()``. A ``MiddlewareHookWarning``
names a hook that won't run (see the middleware guide). Use the Bridge when a
middleware must see or change each model call: redaction of what reaches the
model, a per-call budget, model-call audit, retries around one call.

Install
-------
The Bridge's LangChain implementation drives the endpoint through LangChain's
``ChatOpenAI``, from the ``langchain-openai`` package. **The ``[langchain]``
extra doesn't include it**, so install it yourself::

    pip install "kneo-agent[langchain]" langchain-openai

The usage, against a real endpoint::

    from langchain_openai import ChatOpenAI
    from kneo_agent import AgentBuilder
    from kneo_agent.patterns import BridgeAgentFactory

    chat_model = ChatOpenAI(
        base_url="http://localhost:8000/v1",   # your server's OpenAI-compatible root
        api_key="unused-or-your-key",          # most local servers accept any value
        model="your-served-model",
    )
    runtime = BridgeAgentFactory.for_langchain(chat_model, tool_registry=registry.handlers)
    agent = (
        AgentBuilder()
        .with_system_prompt("You are a helpful assistant.")
        .with_tool_registry(registry, skill_name="tools")
        .add_middleware(MyMiddleware())
        .use_bridge(runtime)
        .build()
    )

The server must support tool calling (OpenAI ``tools`` / ``tool_calls``) for
the agent to use tools; most current servers do for models that were trained
for it.

Run::

    python examples/cookbook/bridge_openai_compatible.py

With ``OPENAI_COMPATIBLE_BASE_URL`` (and optionally ``OPENAI_COMPATIBLE_MODEL``
and ``OPENAI_COMPATIBLE_API_KEY``) set, it talks to that server. Without, it
starts a tiny in-process OpenAI-compatible server, so it runs offline (in CI
too) while still going through ``langchain-openai``'s real HTTP client.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kneo_agent import AgentBuilder, BaseAgentMiddleware  # noqa: E402
from kneo_agent.patterns import BridgeAgentFactory  # noqa: E402
from kneo_agent.utils import ToolRegistry  # noqa: E402

# ── a tool ────────────────────────────────────────────────────────

registry = ToolRegistry()


@registry.tool(
    name="lookup_order",
    description="Look up an order's status by its id.",
    parameters={
        "type": "object",
        "properties": {"order_id": {"type": "string"}},
        "required": ["order_id"],
    },
)
def lookup_order(args: dict[str, Any]) -> str:
    return json.dumps({"order_id": args["order_id"], "status": "shipped"})


# ── a middleware that sees every hook ────────────────────────────


class SeeEveryHook(BaseAgentMiddleware):
    """Counts the hooks that run. On the Bridge, all three do."""

    def __init__(self) -> None:
        self.seen: dict[str, int] = {"wrap_run": 0, "wrap_model_call": 0, "wrap_tool_call": 0}

    async def wrap_run(self, context: Any, handler: Any) -> Any:
        self.seen["wrap_run"] += 1
        return await handler(context)

    async def wrap_model_call(self, context: Any, handler: Any) -> Any:
        self.seen["wrap_model_call"] += 1
        response = await handler(context)
        calls = [call.name for call in response.tool_calls]
        print(f"[model call {context.iteration}] tool calls: {calls or 'none'}")
        return response

    async def wrap_tool_call(self, context: Any, handler: Any) -> Any:
        self.seen["wrap_tool_call"] += 1
        print(f"[tool call] {context.tool_call.name}({context.tool_call.arguments})")
        return await handler(context)


# ── an offline OpenAI-compatible server, when none is configured ──


class _FakeOpenAI(BaseHTTPRequestHandler):
    """``POST /v1/chat/completions``: first asks for ``lookup_order``, then,
    with the tool's result in the conversation, answers in text."""

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tool_results = [m for m in request["messages"] if m.get("role") == "tool"]
        if tool_results:
            status = json.loads(tool_results[-1]["content"])["status"]
            message: dict[str, Any] = {"role": "assistant", "content": f"Order A-1 has {status}."}
            finish = "stop"
        else:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "lookup_order", "arguments": json.dumps({"order_id": "A-1"})},
            }]}
            finish = "tool_calls"
        body = json.dumps({
            "id": "chatcmpl-local", "object": "chat.completion", "created": 0, "model": request["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _endpoint() -> tuple[str, ThreadingHTTPServer | None]:
    configured = os.environ.get("OPENAI_COMPATIBLE_BASE_URL")
    if configured:
        return configured, None
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/v1", server


async def main() -> None:
    try:
        from langchain_openai import ChatOpenAI
    except ImportError:
        raise SystemExit(
            "This recipe needs langchain-openai, which the [langchain] extra doesn't "
            'include: pip install "kneo-agent[langchain]" langchain-openai'
        ) from None

    base_url, server = _endpoint()
    try:
        chat_model = ChatOpenAI(
            base_url=base_url,
            api_key=os.environ.get("OPENAI_COMPATIBLE_API_KEY", "unused"),
            model=os.environ.get("OPENAI_COMPATIBLE_MODEL", "local-model"),
        )
        runtime = BridgeAgentFactory.for_langchain(chat_model, tool_registry=registry.handlers)
        hooks = SeeEveryHook()
        agent = (
            AgentBuilder()
            .with_name("Order desk")
            .with_system_prompt("You are an order-desk assistant. Use the tools.")
            .with_tool_registry(registry, skill_name="orders")
            .add_middleware(hooks)
            .use_bridge(runtime)
            .build()
        )
        result = await agent.run("Where is order A-1?")
        print(f"Answer:  {result.final_message}")
        print(f"Runtime: {agent.runtime_name}")
        print(f"Hooks:   {hooks.seen}")
        if server is not None:  # the offline run checks itself
            assert hooks.seen == {"wrap_run": 1, "wrap_model_call": 2, "wrap_tool_call": 1}, hooks.seen
            assert result.final_message == "Order A-1 has shipped.", result.final_message
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
