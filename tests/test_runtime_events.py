# Copyright AGNTCY Contributors (https://github.com/agntcy)
# SPDX-License-Identifier: Apache-2.0

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest
from opentelemetry import trace
from opentelemetry import context as context_api
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.semconv_ai import SpanAttributes

from ioa_observe.sdk.client import kv_store
from ioa_observe.sdk.decorators import agent, graph, task, tool, workflow
from ioa_observe.sdk.instrumentations.a2a import (
    _emit_a2a_receive_topology_event,
    _emit_a2a_send_topology_event,
)
from ioa_observe.sdk.instrumentations.mcp import (
    _emit_mcp_receive_topology_event,
    _emit_mcp_send_topology_event,
)
from ioa_observe.sdk.instrumentations.slim import (
    _emit_slim_receive_topology_event,
    _emit_slim_send_topology_event,
)
from ioa_observe.sdk import Observe
from ioa_observe.sdk.tracing import (
    RuntimeEvent,
    RuntimeEventAttribute,
    RuntimeEventName,
    build_runtime_event_attributes,
    clear_runtime_event_listeners,
    register_runtime_event_listener,
    session_start,
    unregister_runtime_event_listener,
)
from ioa_observe.sdk.config import set_realtime_observability_enabled
from ioa_observe.sdk.tracing.runtime_events import (
    identify_runtime_event,
    span_correlation_attributes,
    validate_runtime_event_attributes,
)
from ioa_observe.sdk.tracing.topology import (
    clear_topology_listeners,
    record_session_completed,
    record_session_started,
)
from ioa_observe.sdk.tracing.tracing import TracerWrapper
from ioa_observe.sdk.utils.const import OBSERVE_AGENT_SPAN_ID, OBSERVE_AGENT_TRACE_ID


@pytest.fixture(autouse=True)
def reset_runtime_event_state():
    clear_runtime_event_listeners()
    clear_topology_listeners()
    set_realtime_observability_enabled(None)
    with kv_store._lock:
        kv_store.store.clear()
    yield
    clear_runtime_event_listeners()
    clear_topology_listeners()
    set_realtime_observability_enabled(None)
    with kv_store._lock:
        kv_store.store.clear()


@pytest.fixture
def runtime_events():
    events = []
    register_runtime_event_listener(events.append)
    yield events
    unregister_runtime_event_listener(events.append)


@pytest.mark.parametrize(
    ("app_name", "context_application_id", "expected"),
    [
        ("session-app", None, "session-app"),
        (None, None, "observe"),
        ("session-app", "context-app", "context-app"),
    ],
)
def test_session_events_retain_application_id(
    monkeypatch, runtime_events, app_name, context_application_id, expected, exporter
):
    from ioa_observe.sdk.tracing import runtime_event_emitter

    records = []
    monkeypatch.setattr(
        runtime_event_emitter, "_ensure_runtime_event_logger", lambda: None
    )
    monkeypatch.setattr(
        "opentelemetry._logs.get_logger",
        lambda name: SimpleNamespace(emit=records.append),
    )
    monkeypatch.setattr(TracerWrapper, "app_name", app_name)
    token = context_api.attach(
        context_api.set_value("application_id", context_application_id)
    )
    try:
        with session_start() as metadata:
            with trace.get_tracer(__name__).start_as_current_span(
                "different-application", attributes={"application_id": "other-app"}
            ):
                record_session_completed(metadata["executionID"])
    finally:
        context_api.detach(token)

    session_events = [
        event
        for event in runtime_events
        if event["event.name"]
        in {
            RuntimeEventName.TOPOLOGY_SESSION_STARTED.value,
            RuntimeEventName.TOPOLOGY_SESSION_COMPLETED.value,
        }
    ]
    assert len(session_events) == 3
    for event in session_events:
        assert event["application_id"] == expected
        assert event["event.id"] == identify_runtime_event(event)["event.id"]
    assert [dict(record.attributes) for record in records] == session_events
    TracerWrapper().flush()
    session_span = next(
        span
        for span in exporter.get_finished_spans()
        if span.name == "session.start"
        and span.attributes["session.id"] == metadata["executionID"]
    )
    assert session_span.attributes["application.id"] == (app_name or "observe")
    assert session_span.attributes["application_id"] == expected


def test_session_completion_retains_application_id_without_context_or_topology(
    monkeypatch, runtime_events
):
    monkeypatch.setenv("OBSERVE_REALTIME_MAX_SESSIONS", "1")
    record_session_started("session-a", application_id="app-a")
    record_session_started("session-b", application_id="app-b")

    with ThreadPoolExecutor(max_workers=1) as executor:
        for session_id in ("session-a", "session-b"):
            executor.submit(record_session_completed, session_id).result()

    assert [
        (event["session.id"], event["application_id"]) for event in runtime_events
    ] == [
        ("session-a", "app-a"),
        ("session-b", "app-b"),
        ("session-a", "app-a"),
        ("session-b", "app-b"),
    ]


def test_direct_session_start_captures_current_span_application_id(runtime_events):
    with trace.get_tracer(__name__).start_as_current_span(
        "application", attributes={"application_id": "span-app"}
    ):
        record_session_started("session-123")
    record_session_completed("session-123")

    assert [event["application_id"] for event in runtime_events] == [
        "span-app",
        "span-app",
    ]


@pytest.mark.parametrize("application_id", ["", 123])
def test_session_start_rejects_invalid_application_id(application_id, runtime_events):
    with pytest.raises(ValueError, match="application_id must be a non-empty string"):
        record_session_started("session-123", application_id=application_id)
    token = context_api.attach(context_api.set_value("application_id", application_id))
    try:
        with pytest.raises(
            ValueError, match="application_id must be a non-empty string"
        ):
            session_start()
    finally:
        context_api.detach(token)
    assert runtime_events == []


@agent(name="runtime_planner", description="Plans tasks")
def runtime_planner(payload: dict) -> dict:
    return {"planned": payload["task"]}


@agent(name="runtime_executor", description="Executes tasks")
def runtime_executor(payload: dict) -> dict:
    return {"result": payload["planned"]}


@tool(name="runtime_tool", description="Runs a tool")
def runtime_tool(payload: dict) -> dict:
    return {"tool_result": payload["task"]}


@tool(name="content_result_tool", description="Returns content-only tool results")
def content_result_tool(content: str) -> dict:
    return {"content": content}


def test_builds_session_started_runtime_event_attributes():
    attributes = build_runtime_event_attributes(
        RuntimeEventName.TOPOLOGY_SESSION_STARTED,
        session_id="session-123",
        snapshot_version=1,
    )

    assert attributes[RuntimeEventAttribute.EVENT_NAME.value] == (
        RuntimeEventName.TOPOLOGY_SESSION_STARTED.value
    )
    assert attributes[RuntimeEventAttribute.SESSION_ID.value] == "session-123"
    assert attributes[RuntimeEventAttribute.SNAPSHOT_VERSION.value] == 1
    assert RuntimeEventAttribute.EVENT_TIME.value in attributes


def test_event_identity_is_canonical_and_excludes_itself():
    attributes = {
        "event.name": "tool.started",
        "tool.input": "caf\u00e9",
        "sequence": 1,
    }
    expected = hashlib.sha256(
        b'{"event.name":"tool.started","sequence":1,"tool.input":"caf\\u00e9"}'
    ).hexdigest()
    identified = identify_runtime_event(attributes)
    assert identified["event.id"] == expected
    assert "event.id" not in attributes
    assert (
        identify_runtime_event(dict(reversed(list(attributes.items())))) == identified
    )
    assert identify_runtime_event({**attributes, "event.id": "stale"}) == identified
    assert identify_runtime_event(identified) == identified


@pytest.mark.parametrize(
    "field,value",
    [
        ("event.name", "tool.completed"),
        ("event.time", "2026-10-15T12:00:01+00:00"),
        ("session.id", "other-session"),
        ("snapshot.version", 2),
        ("tool.input", '{"x":2}'),
        ("trace.id", "other-trace"),
        ("span.id", "other-span"),
        ("sequence", "1"),
    ],
)
def test_event_identity_includes_final_attributes(field, value):
    attributes = {
        "event.name": "tool.started",
        "event.time": "2026-10-15T12:00:00+00:00",
        "session.id": "session-123",
        "snapshot.version": 1,
        "tool.input": '{"x":1}',
        "trace.id": "trace",
        "span.id": "span",
        "sequence": 1,
    }
    assert (
        identify_runtime_event(attributes)["event.id"]
        != identify_runtime_event({**attributes, field: value})["event.id"]
    )


@pytest.mark.parametrize("application_id", [None, "", 123])
def test_span_correlation_omits_unavailable_application_id(application_id):
    attributes = span_correlation_attributes({"application_id": application_id})

    assert RuntimeEventAttribute.APPLICATION_ID.value not in attributes
    assert RuntimeEventAttribute.APPLICATION_ID.value not in (
        span_correlation_attributes({})
    )


def test_builds_a2a_message_runtime_event_attributes():
    attributes = build_runtime_event_attributes(
        RuntimeEventName.A2A_MESSAGE_SENT,
        session_id="session-123",
        snapshot_version=2,
        **{
            RuntimeEventAttribute.SOURCE_AGENT.value: "planner",
            RuntimeEventAttribute.TARGET_AGENT.value: "executor",
            RuntimeEventAttribute.MESSAGE_ID.value: "msg-123",
            RuntimeEventAttribute.FORK_ID.value: "fork-1",
            RuntimeEventAttribute.SEQUENCE.value: 7,
        },
    )

    assert attributes[RuntimeEventAttribute.EVENT_NAME.value] == (
        RuntimeEventName.A2A_MESSAGE_SENT.value
    )
    assert attributes[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert attributes[RuntimeEventAttribute.TARGET_AGENT.value] == "executor"
    assert attributes[RuntimeEventAttribute.MESSAGE_ID.value] == "msg-123"
    assert attributes[RuntimeEventAttribute.FORK_ID.value] == "fork-1"
    assert attributes[RuntimeEventAttribute.SEQUENCE.value] == 7


def test_runtime_event_converts_non_otel_values_to_strings():
    event_time = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    deadline = datetime(2026, 6, 10, 12, 1, tzinfo=timezone.utc)
    event = RuntimeEvent(
        name=RuntimeEventName.TOPOLOGY_NODE_STARTED,
        session_id="session-123",
        snapshot_version=3,
        event_time=event_time,
        attributes={
            RuntimeEventAttribute.AGENT_NAME.value: "planner",
            "custom.deadline": deadline,
            "custom.tags": ["live", "topology"],
            "custom.none": None,
        },
    )

    attributes = event.to_otel_attributes()

    assert attributes[RuntimeEventAttribute.EVENT_TIME.value] == event_time.isoformat()
    assert attributes["custom.deadline"] == deadline.isoformat()
    assert attributes["custom.tags"] == "['live', 'topology']"
    assert "custom.none" not in attributes


def test_validation_rejects_missing_required_attributes():
    with pytest.raises(ValueError, match="source.agent"):
        validate_runtime_event_attributes(
            RuntimeEventName.TOPOLOGY_EDGE_UPDATED.value,
            {
                RuntimeEventAttribute.EVENT_NAME.value: (
                    RuntimeEventName.TOPOLOGY_EDGE_UPDATED.value
                ),
                RuntimeEventAttribute.EVENT_TIME.value: (
                    datetime.now(timezone.utc).isoformat()
                ),
                RuntimeEventAttribute.SESSION_ID.value: "session-123",
                RuntimeEventAttribute.SNAPSHOT_VERSION.value: 4,
            },
        )


def test_validation_rejects_unknown_runtime_event_name():
    with pytest.raises(ValueError, match="Unknown runtime event name"):
        validate_runtime_event_attributes(
            "unknown.event",
            {
                RuntimeEventAttribute.EVENT_NAME.value: "unknown.event",
                RuntimeEventAttribute.EVENT_TIME.value: (
                    datetime.now(timezone.utc).isoformat()
                ),
                RuntimeEventAttribute.SESSION_ID.value: "session-123",
                RuntimeEventAttribute.SNAPSHOT_VERSION.value: 1,
            },
        )


def test_runtime_event_logger_bootstraps_without_app_logging_enabled():
    from opentelemetry._logs import get_logger

    Observe.init(
        app_name="runtime-events-test",
        api_endpoint="http://localhost:4318",
        api_key="x",
    )
    with session_start():
        pass

    assert type(get_logger("ioa_observe.runtime_events")).__name__ == "Logger"


def test_session_start_pushes_runtime_event(runtime_events):
    with session_start() as metadata:
        session_id = metadata["executionID"]

    session_event = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.TOPOLOGY_SESSION_STARTED.value
    )

    assert session_event[RuntimeEventAttribute.SESSION_ID.value] == session_id
    assert session_event[RuntimeEventAttribute.SNAPSHOT_VERSION.value] >= 1


@pytest.mark.parametrize("capture_content", [True, False])
def test_agent_lifecycle_pushes_runtime_events(
    runtime_events, monkeypatch, capture_content
):
    monkeypatch.setenv("OBSERVE_TRACE_CONTENT", str(capture_content).lower())
    with session_start():
        plan = runtime_planner({"task": "draft"})
        result = runtime_executor(plan)

    assert result == {"result": "draft"}

    event_names = [
        event[RuntimeEventAttribute.EVENT_NAME.value] for event in runtime_events
    ]
    assert RuntimeEventName.TOPOLOGY_NODE_STARTED.value in event_names
    assert RuntimeEventName.TOPOLOGY_NODE_COMPLETED.value in event_names
    assert RuntimeEventName.TOPOLOGY_EDGE_UPDATED.value in event_names

    agent_names = {
        event.get(RuntimeEventAttribute.AGENT_NAME.value)
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        in {
            RuntimeEventName.TOPOLOGY_NODE_STARTED.value,
            RuntimeEventName.TOPOLOGY_NODE_COMPLETED.value,
        }
    }
    assert {"runtime_planner", "runtime_executor"}.issubset(agent_names)
    completed_events = {
        event[RuntimeEventAttribute.AGENT_NAME.value]: event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.TOPOLOGY_NODE_COMPLETED.value
    }
    if capture_content:
        assert json.loads(
            completed_events["runtime_planner"][
                RuntimeEventAttribute.AGENT_OUTPUT.value
            ]
        ) == {"planned": "draft"}
        assert json.loads(
            completed_events["runtime_executor"][
                RuntimeEventAttribute.AGENT_OUTPUT.value
            ]
        ) == {"result": "draft"}
    started_events = {
        event[RuntimeEventAttribute.AGENT_NAME.value]: event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.TOPOLOGY_NODE_STARTED.value
    }
    for name, event in completed_events.items():
        if capture_content:
            assert event["agent.input"] == started_events[name]["agent.input"]
        else:
            assert "agent.input" not in event
            assert "agent.output" not in event


def test_a2a_helpers_push_runtime_events(runtime_events):
    request = SimpleNamespace(
        params=SimpleNamespace(
            metadata={
                "observe": {
                    "session_id": "session-123",
                    "last_agent_name": "planner",
                    "agent_sequence": "2",
                    "fork_id": "fork-1",
                }
            },
            message=SimpleNamespace(messageId="msg-123"),
        )
    )
    client = SimpleNamespace(agent_card=SimpleNamespace(name="executor"))
    handler = SimpleNamespace(name="executor")

    _emit_a2a_send_topology_event(request, client, "send_message")
    _emit_a2a_receive_topology_event(request.params, handler, "on_message_send")

    sent = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.A2A_MESSAGE_SENT.value
    )
    received = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.A2A_MESSAGE_RECEIVED.value
    )

    assert sent[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert sent[RuntimeEventAttribute.TARGET_AGENT.value] == "executor"
    assert sent[RuntimeEventAttribute.MESSAGE_ID.value] == "msg-123"
    assert sent[RuntimeEventAttribute.FORK_ID.value] == "fork-1"
    assert sent[RuntimeEventAttribute.SEQUENCE.value] == 2
    assert received[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert received[RuntimeEventAttribute.TARGET_AGENT.value] == "executor"
    assert request.params.metadata["observe"]["event.id"] == sent["event.id"]
    assert received["event.parent.id"] == sent["event.id"]
    assert received["event.id"] != sent["event.id"]


def test_slim_helpers_push_runtime_events(runtime_events):
    headers = {
        "session_id": "session-123",
        "source_agent": "planner",
        "target_agent": "slim://executor",
        "agent_sequence": "2",
        "fork_id": "fork-1",
    }

    _emit_slim_send_topology_event(headers, "publish_to_async")
    _emit_slim_receive_topology_event(headers, "get_message_async")

    sent = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.SLIM_MESSAGE_SENT.value
    )
    received = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.SLIM_MESSAGE_RECEIVED.value
    )

    assert sent[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert sent[RuntimeEventAttribute.TARGET_AGENT.value] == "slim://executor"
    assert sent[RuntimeEventAttribute.FORK_ID.value] == "fork-1"
    assert sent[RuntimeEventAttribute.SEQUENCE.value] == 2
    assert sent["network.protocol.name"] == "slim"
    assert received[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert received[RuntimeEventAttribute.TARGET_AGENT.value] == "slim://executor"
    assert received["operation.name"] == "get_message_async"


def test_mcp_helpers_push_runtime_events(runtime_events):
    observe_meta = {
        "session.id": "session-123",
        "source_agent": "planner",
        "target_agent": "mcp://math-server",
        "agent_sequence": "2",
        "fork_id": "fork-1",
    }

    _emit_mcp_send_topology_event(observe_meta, "tools/call", message_id="req-1")
    _emit_mcp_receive_topology_event(
        observe_meta,
        "tools/call",
        message_id="req-1",
    )

    sent = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.MCP_MESSAGE_SENT.value
    )
    received = next(
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.MCP_MESSAGE_RECEIVED.value
    )

    assert sent[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert sent[RuntimeEventAttribute.TARGET_AGENT.value] == "mcp://math-server"
    assert sent[RuntimeEventAttribute.MESSAGE_ID.value] == "req-1"
    assert sent["network.protocol.name"] == "mcp"
    assert received[RuntimeEventAttribute.SOURCE_AGENT.value] == "planner"
    assert received[RuntimeEventAttribute.TARGET_AGENT.value] == "mcp://math-server"
    assert received[RuntimeEventAttribute.MESSAGE_ID.value] == "req-1"
    assert observe_meta["event.id"] == sent["event.id"]
    assert received["event.parent.id"] == sent["event.id"]
    assert received["event.id"] != sent["event.id"]


def test_tool_lifecycle_pushes_runtime_events(runtime_events):
    with session_start():
        result = runtime_tool({"task": "lookup"})

    assert result == {"tool_result": "lookup"}

    event_names = [
        event[RuntimeEventAttribute.EVENT_NAME.value] for event in runtime_events
    ]
    assert RuntimeEventName.TOOL_STARTED.value in event_names
    assert RuntimeEventName.TOOL_COMPLETED.value in event_names

    tool_names = {
        event.get(RuntimeEventAttribute.TOOL_NAME.value)
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        in {
            RuntimeEventName.TOOL_STARTED.value,
            RuntimeEventName.TOOL_COMPLETED.value,
        }
    }
    assert "runtime_tool" in tool_names
    tool_events = [
        event
        for event in runtime_events
        if event.get(RuntimeEventAttribute.TOOL_NAME.value) == "runtime_tool"
    ]
    started, completed = tool_events
    assert json.loads(started[RuntimeEventAttribute.TOOL_INPUT.value]) == {
        "args": [{"task": "lookup"}],
        "kwargs": {},
    }
    assert json.loads(completed[RuntimeEventAttribute.TOOL_OUTPUT.value]) == {
        "tool_result": "lookup"
    }
    assert (
        completed[RuntimeEventAttribute.TOOL_INPUT.value]
        == (started[RuntimeEventAttribute.TOOL_INPUT.value])
    )

    # Tool events must carry a non-zero, monotonically increasing per-session
    # version so downstream materializers can order them deterministically.
    tool_versions = [
        event[RuntimeEventAttribute.SNAPSHOT_VERSION.value]
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        in {
            RuntimeEventName.TOOL_STARTED.value,
            RuntimeEventName.TOOL_COMPLETED.value,
        }
    ]
    assert all(version > 0 for version in tool_versions)
    assert tool_versions == sorted(tool_versions)
    assert len(set(tool_versions)) == len(tool_versions)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("capture_content", [False, True])
def test_tool_completion_reuses_captured_input(
    runtime_events, monkeypatch, is_async, fails, capture_content
):
    monkeypatch.setenv("OBSERVE_TRACE_CONTENT", str(capture_content).lower())

    def execute(payload):
        payload["task"] = "mutated"
        if fails:
            raise ValueError("tool failed")
        return "done"

    async def execute_async(payload):
        return execute(payload)

    instrumented_tool = tool(name="input_capture_tool")(
        execute_async if is_async else execute
    )

    def invoke():
        result = instrumented_tool({"task": "lookup"})
        return asyncio.run(result) if is_async else result

    with session_start():
        if fails:
            with pytest.raises(ValueError, match="tool failed"):
                invoke()
        else:
            assert invoke() == "done"

    started, completed = [
        event
        for event in runtime_events
        if event.get("tool.name") == "input_capture_tool"
    ]
    assert completed["event.name"] == RuntimeEventName.TOOL_COMPLETED.value
    assert completed["tool.status"] == ("error" if fails else "success")
    if capture_content:
        assert completed["tool.input"] == started["tool.input"]
        assert json.loads(completed["tool.input"]) == {
            "args": [{"task": "lookup"}],
            "kwargs": {},
        }
    else:
        assert "tool.input" not in started
        assert "tool.input" not in completed
    assert completed["event.id"] == identify_runtime_event(completed)["event.id"]


def test_tool_completion_omits_oversized_input(runtime_events, monkeypatch):
    monkeypatch.setenv("OBSERVE_TRACE_CONTENT", "true")

    @tool(name="large_input_tool")
    def large_input_tool(payload):
        return "done"

    with session_start():
        assert large_input_tool("x" * 1_000_000) == "done"

    tool_events = [
        event
        for event in runtime_events
        if event.get("tool.name") == "large_input_tool"
    ]
    assert len(tool_events) == 2
    assert all("tool.input" not in event for event in tool_events)


def test_tool_completion_classifies_content_only_failures(runtime_events):
    with session_start():
        content_result_tool("File '/tmp/train_fares.txt' not found.")
        content_result_tool("Fare lookup completed successfully.")

    completed = [
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        == RuntimeEventName.TOOL_COMPLETED.value
    ]

    assert completed[0][RuntimeEventAttribute.TOOL_STATUS.value] == "error"
    assert completed[0][RuntimeEventAttribute.TOOL_ERROR_MESSAGE.value] == (
        "File '/tmp/train_fares.txt' not found."
    )
    assert completed[1][RuntimeEventAttribute.TOOL_STATUS.value] == "success"
    assert RuntimeEventAttribute.TOOL_ERROR_MESSAGE.value not in completed[1]


def test_agent_interprets_instrumented_llm_child_spans(runtime_events):
    @agent(name="llm_parent_agent")
    def call_instrumented_llm():
        with trace.get_tracer(__name__).start_as_current_span(
            "openai.chat",
            attributes={
                SpanAttributes.LLM_REQUEST_TYPE: "chat",
                SpanAttributes.LLM_REQUEST_MODEL: "gpt-5",
            },
        ) as span:
            return format(span.get_span_context().span_id, "016x")

    with session_start():
        llm_call_id = call_instrumented_llm()

    llm_events = [
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        in {
            RuntimeEventName.LLM_STARTED.value,
            RuntimeEventName.LLM_COMPLETED.value,
        }
        and event.get(RuntimeEventAttribute.LLM_CALL_ID.value) == llm_call_id
    ]
    assert {event[RuntimeEventAttribute.EVENT_NAME.value] for event in llm_events} == {
        RuntimeEventName.LLM_STARTED.value,
        RuntimeEventName.LLM_COMPLETED.value,
    }
    assert all(
        event[RuntimeEventAttribute.LLM_NAME.value] == "gpt-5" for event in llm_events
    )
    assert all(
        event[RuntimeEventAttribute.AGENT_NAME.value] == "llm_parent_agent"
        for event in llm_events
    )
    assert all(event["operation.name"] == "chat" for event in llm_events)


@pytest.mark.parametrize("operation", ["invoke_agent", "execute_tool", "embeddings"])
@pytest.mark.parametrize("with_model", [False, True])
def test_agent_operations_do_not_emit_model_less_llm_events(
    runtime_events, operation, with_model
):
    @agent(name="multi_agent_graph")
    def invoke_graph():
        attributes = {"gen_ai.operation.name": operation}
        if with_model:
            attributes.update(
                {
                    SpanAttributes.LLM_REQUEST_TYPE: "chat",
                    SpanAttributes.LLM_SYSTEM: "openai",
                    SpanAttributes.LLM_REQUEST_MODEL: "gpt-4o",
                }
            )
        with trace.get_tracer(__name__).start_as_current_span(
            f"{operation} LangGraph",
            attributes=attributes,
        ) as span:
            return format(span.get_span_context().span_id, "016x")

    with session_start():
        call_id = invoke_graph()

    assert not [
        event
        for event in runtime_events
        if event["event.name"] in {"llm.started", "llm.completed"}
        and event.get("llm.call.id") == call_id
    ]


@pytest.mark.parametrize("initial_model", [None, "gpt-4o"])
@pytest.mark.parametrize("response_model", [None, "gpt-4o-2024-08-06"])
def test_llm_completion_uses_model_attributes_added_after_start(
    runtime_events, initial_model, response_model
):
    @agent(name="llm_parent_agent")
    def call_instrumented_llm():
        attributes = {"gen_ai.operation.name": "chat"}
        if initial_model is not None:
            attributes[SpanAttributes.LLM_REQUEST_MODEL] = initial_model
        with trace.get_tracer(__name__).start_as_current_span(
            "openai.chat",
            attributes=attributes,
        ) as span:
            span.set_attribute(SpanAttributes.LLM_REQUEST_MODEL, "gpt-4o")
            if response_model is not None:
                span.set_attribute(SpanAttributes.LLM_RESPONSE_MODEL, response_model)
            return format(span.get_span_context().span_id, "016x")

    with session_start():
        call_id = call_instrumented_llm()

    completed = [
        event
        for event in runtime_events
        if event["event.name"] == "llm.completed"
        and event.get("llm.call.id") == call_id
    ]
    assert len(completed) == 1
    assert completed[0]["llm.name"] == (response_model or "gpt-4o")


@pytest.mark.parametrize("message_format", ["indexed", "messages"])
@pytest.mark.parametrize("late_input", [False, True])
@pytest.mark.parametrize("capture_content", [False, True])
def test_llm_events_capture_messages(
    runtime_events, monkeypatch, message_format, late_input, capture_content
):
    from ioa_observe.sdk.tracing import tracing
    from ioa_observe.sdk.tracing.tracing import TracerWrapper

    monkeypatch.setattr(TracerWrapper, "enable_content_tracing", capture_content)
    # The span below is named like the OpenAI instrumentation's span. When that instrumentation is
    # installed its span names are deferred (llm.started is emitted once the request is set), but
    # this test sets the attributes itself and expects llm.started when the span starts.
    monkeypatch.setattr(tracing, "_PRE_CALL_LLM_SPAN_NAMES", set())
    prompt = '[{"role":"user","content":"Hello"}]'
    completion = '[{"role":"assistant","content":"Hi"}]'

    @agent(name="llm_parent_agent")
    def call_instrumented_llm():
        attributes = {
            "gen_ai.operation.name": "chat",
            SpanAttributes.LLM_REQUEST_MODEL: "gpt-4o",
        }
        input_attributes = (
            {"gen_ai.input.messages": prompt}
            if message_format == "messages"
            else {
                "gen_ai.prompt.0.role": "user",
                "gen_ai.prompt.0.content": "Hello",
            }
        )
        if not late_input:
            attributes.update(input_attributes)
        with trace.get_tracer(__name__).start_as_current_span(
            "openai.chat", attributes=attributes
        ) as span:
            started = next(
                event
                for event in runtime_events
                if event.get("llm.call.id")
                == format(span.get_span_context().span_id, "016x")
            )
            assert started["event.name"] == "llm.started"
            assert "llm.output" not in started
            if late_input:
                span.set_attributes(input_attributes)
            if message_format == "messages":
                span.set_attribute("gen_ai.output.messages", completion)
            else:
                span.set_attribute("gen_ai.completion.0.role", "assistant")
                span.set_attribute("gen_ai.completion.0.content", "Hi")
            return format(span.get_span_context().span_id, "016x")

    with session_start():
        call_id = call_instrumented_llm()

    started, completed = [
        event for event in runtime_events if event.get("llm.call.id") == call_id
    ]
    if capture_content:
        assert json.loads(completed["llm.output"]) == json.loads(completion)
        assert json.loads(completed["llm.input"]) == json.loads(prompt)
        if not late_input:
            assert json.loads(started["llm.input"]) == json.loads(prompt)
    else:
        assert "llm.input" not in completed
        assert "llm.output" not in completed
    if late_input or not capture_content:
        assert "llm.input" not in started


def test_llm_events_prefer_standard_messages(runtime_events):
    prompt = '[{"role":"user","parts":[{"type":"text","content":"Hello"}]}]'
    completion = '[{"role":"assistant","parts":[{"type":"text","content":"Hi"}]}]'

    with session_start():
        with trace.get_tracer(__name__).start_as_current_span(
            "openai.chat",
            attributes={
                "gen_ai.operation.name": "chat",
                SpanAttributes.LLM_REQUEST_MODEL: "gpt-4o",
                "gen_ai.input.messages": prompt,
                "gen_ai.prompt.0.content": "legacy prompt",
            },
        ) as span:
            span.set_attribute("gen_ai.output.messages", completion)
            span.set_attribute("gen_ai.completion.0.content", "legacy completion")
            call_id = format(span.get_span_context().span_id, "016x")

    started, completed = [
        event for event in runtime_events if event.get("llm.call.id") == call_id
    ]
    assert started["llm.input"] == prompt
    assert completed["llm.input"] == prompt
    assert completed["llm.output"] == completion


def test_agent_interprets_llm_attributes_added_after_span_start(runtime_events):
    @agent(name="llm_parent_agent")
    def call_instrumented_llm():
        with trace.get_tracer(__name__).start_as_current_span(
            "ChatOpenAI.chat"
        ) as span:
            span.set_attribute(SpanAttributes.LLM_SYSTEM, "openai")
            span.set_attribute(SpanAttributes.LLM_REQUEST_MODEL, "gpt-4o")
            span.set_attribute("gen_ai.prompt.0.role", "user")
            span.set_attribute("gen_ai.prompt.0.content", "Hello")
            span.set_attribute("gen_ai.completion.0.role", "assistant")
            span.set_attribute("gen_ai.completion.0.content", "Hi")
            return format(span.get_span_context().span_id, "016x")

    with session_start():
        llm_call_id = call_instrumented_llm()

    llm_events = [
        event
        for event in runtime_events
        if event[RuntimeEventAttribute.EVENT_NAME.value]
        in {
            RuntimeEventName.LLM_STARTED.value,
            RuntimeEventName.LLM_COMPLETED.value,
        }
        and event.get(RuntimeEventAttribute.LLM_CALL_ID.value) == llm_call_id
    ]

    assert [event[RuntimeEventAttribute.EVENT_NAME.value] for event in llm_events] == [
        RuntimeEventName.LLM_STARTED.value,
        RuntimeEventName.LLM_COMPLETED.value,
    ]
    assert all(
        event[RuntimeEventAttribute.LLM_NAME.value] == "gpt-4o" for event in llm_events
    )
    started, completed = llm_events
    assert json.loads(started[RuntimeEventAttribute.LLM_INPUT.value]) == [
        {"content": "Hello", "role": "user"}
    ]
    assert json.loads(completed[RuntimeEventAttribute.LLM_OUTPUT.value]) == [
        {"content": "Hi", "role": "assistant"}
    ]
    assert (
        completed[RuntimeEventAttribute.LLM_INPUT.value]
        == (started[RuntimeEventAttribute.LLM_INPUT.value])
    )


@pytest.mark.parametrize("decorator", [agent, graph, task, tool, workflow])
@pytest.mark.parametrize("init_default", [None, "app-123"])
def test_runtime_events_include_decorator_application_id(
    runtime_events, decorator, init_default, monkeypatch, exporter
):
    if init_default is not None:
        monkeypatch.setattr(
            TracerWrapper,
            "default_application_id",
            TracerWrapper.default_application_id,
        )
        Observe.init(
            app_name="test",
            application_id=init_default,
            exporter=exporter,
            telemetry_enabled=False,
        )

    @tool(name="application_tool")
    def application_tool():
        return "done"

    @decorator(
        name="application_parent",
        application_id=None if init_default is not None else "app-123",
    )
    def application_parent():
        application_tool()
        with trace.get_tracer(__name__).start_as_current_span(
            "openai.chat",
            attributes={
                SpanAttributes.LLM_REQUEST_TYPE: "chat",
                SpanAttributes.LLM_REQUEST_MODEL: "gpt-5",
            },
        ):
            pass

    with session_start():
        application_parent()

    session_event_names = {
        RuntimeEventName.TOPOLOGY_SESSION_STARTED.value,
        RuntimeEventName.TOPOLOGY_SESSION_COMPLETED.value,
    }
    events = [
        event
        for event in runtime_events
        if event["event.name"] not in session_event_names
    ]
    assert {
        RuntimeEventName.TOOL_STARTED.value,
        RuntimeEventName.TOOL_COMPLETED.value,
        RuntimeEventName.LLM_STARTED.value,
        RuntimeEventName.LLM_COMPLETED.value,
    }.issubset({event["event.name"] for event in events})
    for event in events:
        assert event[RuntimeEventAttribute.APPLICATION_ID.value] == "app-123"

    if init_default is not None:
        session_events = [
            event
            for event in runtime_events
            if event["event.name"] in session_event_names
        ]
        assert len(session_events) == 2
        assert all(event["application_id"] == init_default for event in session_events)


def test_decorator_application_id_override_is_scoped(monkeypatch, exporter):
    monkeypatch.setattr(TracerWrapper, "default_application_id", "default-app")

    @tool(name="child")
    def child():
        return trace.get_current_span().attributes["application_id"]

    @graph(name="overridden_graph", application_id="override-app", method_name="run")
    class OverriddenGraph:
        def run(self):
            return trace.get_current_span().name, child()

    @task(name="parent")
    def parent():
        return child(), OverriddenGraph().run(), child()

    assert parent() == (
        "default-app",
        ("override-app.graph", "override-app"),
        "default-app",
    )
    assert context_api.get_value("application_id") is None


@pytest.mark.parametrize("application_id", ["", 123])
def test_observe_init_rejects_invalid_application_id(application_id):
    with pytest.raises(ValueError, match="application_id must be a non-empty string"):
        Observe.init(application_id=application_id)


def test_runtime_events_link_descendants_to_exact_enclosing_agent(runtime_events):
    @tool(name="linked_tool")
    def linked_tool():
        pass

    @agent(name="nested_agent")
    def nested_agent():
        linked_tool()

    @agent(name="enclosing_agent")
    def enclosing_agent():
        with trace.get_tracer(__name__).start_as_current_span("framework.task"):
            linked_tool()
            with trace.get_tracer(__name__).start_as_current_span(
                "openai.chat",
                attributes={
                    SpanAttributes.LLM_REQUEST_TYPE: "chat",
                    SpanAttributes.LLM_REQUEST_MODEL: "gpt-5",
                },
            ):
                pass
            nested_agent()

    with session_start():
        enclosing_agent()
        enclosing_agent()
        linked_tool()

    active_agents = []
    enclosing_ids = []
    descendant_events = []
    for event in runtime_events:
        name = event["event.name"]
        if name == RuntimeEventName.TOPOLOGY_NODE_STARTED.value:
            invocation = (event["trace.id"], event["span.id"])
            if active_agents:
                assert (
                    event[OBSERVE_AGENT_TRACE_ID],
                    event[OBSERVE_AGENT_SPAN_ID],
                ) == active_agents[-1]
            else:
                assert OBSERVE_AGENT_SPAN_ID not in event
                assert OBSERVE_AGENT_TRACE_ID not in event
                enclosing_ids.append(invocation)
            active_agents.append(invocation)
        elif name == RuntimeEventName.TOPOLOGY_NODE_COMPLETED.value:
            assert (event["trace.id"], event["span.id"]) == active_agents.pop()
        elif name in {
            RuntimeEventName.TOOL_STARTED.value,
            RuntimeEventName.TOOL_COMPLETED.value,
            RuntimeEventName.LLM_STARTED.value,
            RuntimeEventName.LLM_COMPLETED.value,
        }:
            if active_agents:
                assert (
                    event[OBSERVE_AGENT_TRACE_ID],
                    event[OBSERVE_AGENT_SPAN_ID],
                ) == active_agents[-1]
                assert event["span.id"] != active_agents[-1][1]
                descendant_events.append(event)
            else:
                assert OBSERVE_AGENT_SPAN_ID not in event
                assert OBSERVE_AGENT_TRACE_ID not in event

    assert not active_agents
    assert len(enclosing_ids) == 2
    assert enclosing_ids[0] != enclosing_ids[1]
    assert len(descendant_events) == 12


def test_event_log_uses_source_span_instead_of_ambient_context(
    monkeypatch, runtime_events
):
    from ioa_observe.sdk.tracing import runtime_event_emitter

    records = []
    monkeypatch.setattr(
        runtime_event_emitter, "_ensure_runtime_event_logger", lambda: None
    )
    monkeypatch.setattr(
        "opentelemetry._logs.get_logger",
        lambda name: SimpleNamespace(emit=records.append),
    )
    provider = TracerProvider()
    tracer = provider.get_tracer(__name__)
    source = tracer.start_span(
        "source",
        attributes={
            RuntimeEventAttribute.APPLICATION_ID.value: "source-app",
            OBSERVE_AGENT_SPAN_ID: "0000000000000123",
            OBSERVE_AGENT_TRACE_ID: "00000000000000000000000000000456",
        },
    )
    source.end()
    with tracer.start_as_current_span(
        "unrelated", attributes={"application_id": "unrelated-app"}
    ):
        runtime_event_emitter.emit_runtime_event(
            build_runtime_event_attributes(
                RuntimeEventName.TOOL_STARTED,
                session_id="session-123",
                snapshot_version=1,
                **{RuntimeEventAttribute.TOOL_NAME.value: "linked_tool"},
            ),
            span=source,
        )

    context = source.get_span_context()
    assert len(records) == 1
    record = records[0]
    assert record.trace_id == context.trace_id
    assert record.span_id == context.span_id
    assert record.trace_flags == context.trace_flags
    assert record.attributes[RuntimeEventAttribute.APPLICATION_ID.value] == (
        "source-app"
    )
    assert runtime_events[0][RuntimeEventAttribute.APPLICATION_ID.value] == (
        "source-app"
    )
    assert record.attributes[OBSERVE_AGENT_SPAN_ID] == "0000000000000123"
    assert record.attributes[OBSERVE_AGENT_TRACE_ID] == (
        "00000000000000000000000000000456"
    )
    assert runtime_events[0]["span.id"] == f"{context.span_id:016x}"
    assert runtime_events[0]["trace.id"] == f"{context.trace_id:032x}"
    assert dict(record.attributes) == runtime_events[0]
    assert (
        identify_runtime_event(record.attributes)["event.id"]
        == (record.attributes["event.id"])
    )
    provider.shutdown()


def test_observe_init_can_disable_realtime_runtime_events(runtime_events):
    Observe.init(
        app_name="realtime-disabled-runtime-events",
        exporter=None,
        api_endpoint="http://localhost:4318",
        api_key="x",
        realtime_observability_enabled=False,
    )

    with session_start():
        runtime_tool({"task": "lookup"})

    assert runtime_events == []
