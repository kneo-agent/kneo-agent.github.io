"""
Cookbook — audit events for tool calls (2.3.0)
==============================================
Records, for every tool call an agent makes:

- **who** asked: the ``CallerContext`` passed as ``Agent.run(..., context=...)``;
- **what was decided**: allow, deny or rewrite, from a tool policy;
- **how it went**: the duration and a result summary, from a middleware;

to a sink your application supplies: a log pipeline, a queue or a table.

This is a recipe, not an SDK subsystem. What the sink guarantees (delivery,
retention, tamper evidence) is up to your application, and so is what a
"result summary" may contain. This one records a length and a hash, never
the content.

Two hooks, one record
---------------------
``AuditPolicy`` is a tool policy (``ToolPolicy``, **experimental**: its
interface may change in any release). It records every decision. kneo runs it
before every tool call it dispatches, on the Bridge, Native OpenAI and the
OpenAI Adapter. An outer agent's policy also checks the calls of every agent
nested inside it, through workflows and ``as_tool()`` / ``add_agent()``. A
policy runs before the tool, so it can't see how the call went.

``AuditOutcome`` is a ``wrap_tool_call`` middleware. It adds the duration and a
result summary for each call the policy let through, joined to the decision by
the tool call id. Where it fires:

- **Bridge agents:** always. An outer agent's middleware also reaches agents
  nested in a workflow.
- **Native OpenAI / the OpenAI Adapter:** only with
  ``AgentBuilder.with_tool_middleware_on_native()``.
- **Inside an ``as_tool()`` / ``add_agent()`` agent:** only if that agent
  carries ``AuditOutcome`` too, as the billing agent below does. An outer
  agent's middleware stops at that boundary. A nested agent's own
  ``wrap_tool_call`` fires without the future-defaults switch; only its
  run-level ``wrap_run`` / ``wrap_stream`` need it.

The report never drops an allowed call silently. If no outcome arrived for
it, the report says "outcome not observed".

Not covered: the pass-through Google ADK and LangChain adapters run their own
tools, so a run carrying a tool policy raises ``ConfigurationError`` there.
An ``AgentRuntime`` of your own runs its own tools, outside the policy.

This example drives the real Bridge ``LangChainImpl`` with a scripted chat
model, so it needs no network or provider extra.

Run::

    python examples/cookbook/audit_events.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from kneo_agent import (
    AgentBuilder,
    BaseAgentMiddleware,
    CallerContext,
    ToolCall,
    ToolCallContext,
    ToolDecision,
    ToolDefinition,
    ToolResult,
)
from kneo_agent.patterns import BridgeAgentFactory
from kneo_agent.utils import ToolRegistry

# ── the audit record ────────────────────────────────────────────────


@dataclass(frozen=True)
class AuditEvent:
    kind: str  # "decision" or "outcome"
    call_id: str
    tool: str
    at: float  # wall-clock seconds (time.time())
    principal: str | None = None
    tenant: str | None = None
    request_id: str | None = None
    decision: str | None = None  # "allow" | "deny" | "rewrite"
    reason: str | None = None
    duration_ms: float | None = None
    status: str | None = None  # "ok", or the exception's type name
    result_summary: str | None = None


class AuditSink(Protocol):
    def emit(self, event: AuditEvent) -> None: ...


class JsonLinesSink:
    """A stand-in sink: keeps the events and prints one JSON line each.

    Swap in your log shipper, queue or table. ``emit`` runs on the tool
    path, so keep it fast. What happens when it fails is a choice; see
    ``AuditPolicy.check`` and ``AuditOutcome.wrap_tool_call``.
    """

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)
        fields = {k: v for k, v in asdict(event).items() if v is not None and k != "at"}
        print("  audit", json.dumps(fields))


def _who(caller: CallerContext | None) -> dict[str, Any]:
    """Identity fields from the caller context. ``principal`` is opaque to kneo;
    here the application passes a user id string."""
    if caller is None:
        return {}
    return {
        "principal": None if caller.principal is None else str(caller.principal),
        "tenant": caller.attributes.get("tenant"),
        "request_id": caller.request_id,
    }


# ── hook 1: the decision (a tool policy) ────────────────────────────

Rules = Callable[[ToolCall, CallerContext | None], ToolDecision]


class AuditPolicy:
    """A ``ToolPolicy`` that applies ``rules`` and records each decision.

    A sink that raises here denies the call, because kneo's tool policy fails
    closed: "no audit record, no action". To run the tool unaudited instead,
    catch the sink's error here.
    """

    def __init__(self, rules: Rules, sink: AuditSink) -> None:
        self._rules = rules
        self._sink = sink

    async def check(self, call: ToolCall, caller: CallerContext | None) -> ToolDecision:
        decision = self._rules(call, caller)
        self._sink.emit(AuditEvent(
            kind="decision", call_id=call.id, tool=call.name, at=time.time(),
            decision=decision.action, reason=decision.reason, **_who(caller),
        ))
        return decision


# ── hook 2: the outcome (a wrap_tool_call middleware) ───────────────


def _summarize(text: str) -> str:
    digest = hashlib.sha256(text.encode()).hexdigest()[:12]
    return f"{len(text)} chars, sha256:{digest}"


class AuditOutcome(BaseAgentMiddleware):
    """Records the duration and a result summary of each call that ran.

    Register it first (outermost) so the duration covers retries inside the
    chain. A sink that raises here replaces the tool's result with an error.
    On the Bridge, the model is then told the tool failed.
    """

    def __init__(self, sink: AuditSink) -> None:
        self._sink = sink

    async def wrap_tool_call(
        self,
        context: ToolCallContext,
        handler: Callable[[ToolCallContext], Awaitable[ToolResult]],
    ) -> ToolResult:
        started = time.perf_counter()
        status, summary = "ok", None
        try:
            result = await handler(context)
            summary = _summarize(result.result)
            return result
        except BaseException as exc:  # a cancellation is recorded too, then re-raised
            status = type(exc).__name__
            raise
        finally:
            self._sink.emit(AuditEvent(
                kind="outcome", call_id=context.tool_call.id, tool=context.tool_call.name,
                at=time.time(), duration_ms=round((time.perf_counter() - started) * 1000, 2),
                status=status, result_summary=summary, **_who(context.caller),
            ))


def report(events: list[AuditEvent]) -> list[str]:
    """One line per decision, joined to its outcome.

    The key is (request id, call id, tool). Provider call ids are unique within
    a run, and the request id separates runs that share one sink.
    """
    def key(e: AuditEvent) -> tuple[Any, ...]:
        return (e.request_id, e.call_id, e.tool)

    outcomes = {key(e): e for e in events if e.kind == "outcome"}
    lines = []
    for d in (e for e in events if e.kind == "decision"):
        o = outcomes.get(key(d))
        if d.decision == "deny":
            tail = f"not run (denied: {d.reason})"
        elif o is None:
            tail = "outcome not observed"
        else:
            tail = f"{o.status}, {o.duration_ms} ms, {o.result_summary}"
        lines.append(f"{d.principal}@{d.tenant} {d.tool} [{d.call_id}]: {d.decision} -> {tail}")
    return lines


# ── the demo: a support agent with a billing agent as a tool ────────


def rules(call: ToolCall, caller: CallerContext | None) -> ToolDecision:
    """The application's rules. Refunds need a manager; everything else is allowed."""
    role = caller.attributes.get("role") if caller else None
    if call.name == "refund_order" and role != "manager":
        return ToolDecision.deny("refunds need a manager")
    return ToolDecision.allow()


class ScriptedChatModel:
    """Stands in for a LangChain chat model: asks for ``calls`` once, then answers."""

    def __init__(self, calls: list[dict[str, Any]], answer: str) -> None:
        self._calls, self._answer = calls, answer

    async def ainvoke(self, messages: Any, **kwargs: Any) -> Any:
        calls, self._calls = self._calls, []
        return type("Resp", (), {"content": "" if calls else self._answer, "tool_calls": calls})()


def _tool(name: str, **props: str) -> ToolDefinition:
    return ToolDefinition(name=name, description=name.replace("_", " "), parameters={
        "type": "object", "properties": {p: {"type": t} for p, t in props.items()},
        "required": list(props)})


def build(sink: JsonLinesSink, *, audit_billing_outcomes: bool) -> Any:
    billing_tools = ToolRegistry()
    billing_tools.register(_tool("invoice_total", order_id="string"),
                           lambda args: json.dumps({"order_id": args["order_id"], "total": 42.5}))
    billing = (
        AgentBuilder().with_name("billing")
        .with_tool_registry(billing_tools)
        .use_bridge(BridgeAgentFactory.for_langchain(
            ScriptedChatModel([{"id": "b-1", "name": "invoice_total", "args": {"order_id": "A7"}}],
                              "Order A7 totals 42.50."),
            tool_registry=billing_tools.handlers))
    )
    if audit_billing_outcomes:
        billing = billing.add_middleware(AuditOutcome(sink))

    support_tools = ToolRegistry()
    support_tools.register(_tool("lookup_order", order_id="string"),
                           lambda args: json.dumps({"order_id": args["order_id"], "status": "shipped"}))
    support_tools.register(_tool("refund_order", order_id="string"),
                           lambda args: json.dumps({"refunded": args["order_id"]}))
    support_tools.add_agent(billing.build(), name="ask_billing")
    model = ScriptedChatModel([
        {"id": "s-1", "name": "lookup_order", "args": {"order_id": "A7"}},
        {"id": "s-2", "name": "refund_order", "args": {"order_id": "A7"}},
        {"id": "s-3", "name": "ask_billing", "args": {"input": "What does order A7 total?"}},
    ], "A7 has shipped and totals 42.50. A refund needs a manager.")
    return (
        AgentBuilder().with_name("support")
        .with_tool_registry(support_tools)
        .with_tool_policy(AuditPolicy(rules, sink))  # checks billing's calls too
        .add_middleware(AuditOutcome(sink))  # doesn't cross into billing (as_tool)
        .use_bridge(BridgeAgentFactory.for_langchain(model, tool_registry=support_tools.handlers))
        .build()
    )


async def main() -> None:
    alice = CallerContext(principal="alice", request_id="req-1",
                          attributes={"tenant": "acme", "role": "analyst"})

    print("Run 1: the billing agent carries AuditOutcome too")
    sink = JsonLinesSink()
    result = await build(sink, audit_billing_outcomes=True).run("Refund order A7", context=alice)
    print(f"  answer: {result.final_message}")
    lines = report(sink.events)
    print("  report:")
    for line in lines:
        print(f"    {line}")
    assert len(lines) == 4  # lookup, refund, ask_billing, and billing's invoice_total
    assert any("refund_order" in line and "not run (denied" in line for line in lines)
    assert all("not observed" not in line for line in lines)

    print("\nRun 2: without it, billing's tool call has a decision but no outcome")
    sink = JsonLinesSink()
    await build(sink, audit_billing_outcomes=False).run(
        "Refund order A7", context=CallerContext(principal="alice", request_id="req-2",
                                                 attributes={"tenant": "acme", "role": "analyst"}))
    lines = report(sink.events)
    for line in lines:
        print(f"    {line}")
    assert any("invoice_total" in line and "outcome not observed" in line for line in lines)


if __name__ == "__main__":
    asyncio.run(main())
