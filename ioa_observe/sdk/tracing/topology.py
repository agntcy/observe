# Copyright AGNTCY Contributors (https://github.com/agntcy)
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from opentelemetry import trace

from ioa_observe.sdk.client import kv_store
from ioa_observe.sdk.config import (
    is_realtime_observability_enabled,
    realtime_max_sessions,
    realtime_session_ttl_seconds,
)
from ioa_observe.sdk.tracing.runtime_event_emitter import emit_runtime_event
from ioa_observe.sdk.tracing.runtime_events import (
    RuntimeEventAttribute,
    RuntimeEventName,
    build_runtime_event_attributes,
)


TopologyListener = Callable[[dict[str, Any]], None]

_listeners: list[TopologyListener] = []
_session_graphs: dict[str, "SessionGraph"] = {}
_lock = threading.RLock()


@dataclass
class TopologyNode:
    id: str
    status: str
    started_at_ms: int
    completed_at_ms: int | None = None


@dataclass
class TopologyEdge:
    id: str
    source: str
    target: str
    kind: str
    transport: str
    status: str
    operation: str | None = None
    message_id: str | None = None
    sequence: int | None = None
    fork_id: str | None = None
    evidence: str | None = None
    confidence: float | None = None
    updated_at_ms: int = 0


@dataclass
class SessionGraph:
    session_id: str
    version: int = 0
    nodes: dict[str, TopologyNode] = field(default_factory=dict)
    edges: dict[str, TopologyEdge] = field(default_factory=dict)
    updated_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))

    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "version": self.version,
            "nodes": [asdict(node) for node in self.nodes.values()],
            "edges": [asdict(edge) for edge in self.edges.values()],
        }


def register_topology_listener(listener: TopologyListener) -> None:
    with _lock:
        if listener not in _listeners:
            _listeners.append(listener)


def unregister_topology_listener(listener: TopologyListener) -> None:
    with _lock:
        if listener in _listeners:
            _listeners.remove(listener)


def clear_topology_listeners() -> None:
    with _lock:
        _listeners.clear()
        _session_graphs.clear()


def record_session_started(
    session_id: str, *, application_id: str | None = None
) -> None:
    if application_id is None:
        application_id = (
            getattr(trace.get_current_span(), "attributes", None) or {}
        ).get(RuntimeEventAttribute.APPLICATION_ID.value)
    if application_id is not None and (
        not isinstance(application_id, str) or not application_id
    ):
        raise ValueError("application_id must be a non-empty string")
    with _lock:
        if application_id is not None:
            kv_store.set(f"session.{session_id}.application_id", application_id)
        graph = _get_or_create_graph(session_id)
        graph.version += 1
        _touch_graph(graph)
        snapshot = graph.snapshot()
        event = {
            "type": RuntimeEventName.TOPOLOGY_SESSION_STARTED.value,
            "session_id": session_id,
            "snapshot_version": graph.version,
            "snapshot": snapshot,
        }
        runtime_attributes = build_runtime_event_attributes(
            RuntimeEventName.TOPOLOGY_SESSION_STARTED,
            session_id=session_id,
            snapshot_version=graph.version,
            application_id=application_id,
        )

    _publish(event, runtime_attributes)


def record_session_completed(session_id: str) -> None:
    with _lock:
        graph = _get_or_create_graph(session_id)
        graph.version += 1
        _touch_graph(graph)
        event = {
            "type": RuntimeEventName.TOPOLOGY_SESSION_COMPLETED.value,
            "session_id": session_id,
            "snapshot_version": graph.version,
            "snapshot": graph.snapshot(),
        }
        runtime_attributes = build_runtime_event_attributes(
            RuntimeEventName.TOPOLOGY_SESSION_COMPLETED,
            session_id=session_id,
            snapshot_version=graph.version,
            application_id=kv_store.get(f"session.{session_id}.application_id"),
        )

    _publish(event, runtime_attributes)


def record_node_started(
    session_id: str,
    agent_name: str,
    agent_input: str | None = None,
    *,
    parent_event_id: str | None = None,
    agent_id: str | None = None,
) -> None:
    now_ms = _now_ms()
    with _lock:
        graph = _get_or_create_graph(session_id)
        node = graph.nodes.get(agent_name)
        if node is None:
            node = TopologyNode(
                id=agent_name,
                status="started",
                started_at_ms=now_ms,
            )
            graph.nodes[agent_name] = node
        else:
            node.status = "started"
            node.completed_at_ms = None

        graph.version += 1
        _touch_graph(graph)
        event = {
            "type": RuntimeEventName.TOPOLOGY_NODE_STARTED.value,
            "session_id": session_id,
            "agent_name": agent_name,
            "snapshot_version": graph.version,
            "snapshot": graph.snapshot(),
        }
        runtime_attributes = build_runtime_event_attributes(
            RuntimeEventName.TOPOLOGY_NODE_STARTED,
            session_id=session_id,
            snapshot_version=graph.version,
            **{
                RuntimeEventAttribute.AGENT_NAME.value: agent_name,
                RuntimeEventAttribute.AGENT_ID.value: agent_id,
                RuntimeEventAttribute.AGENT_INPUT.value: agent_input,
                RuntimeEventAttribute.EVENT_PARENT_ID.value: parent_event_id,
            },
        )
        if parent_event_id:
            event["parent_event_id"] = parent_event_id
        if agent_id is not None:
            event["agent_id"] = agent_id

    _publish(event, runtime_attributes)


def record_node_completed(
    session_id: str,
    agent_name: str,
    agent_output: str | None = None,
    *,
    agent_input: str | None = None,
    agent_id: str | None = None,
) -> None:
    now_ms = _now_ms()
    with _lock:
        graph = _get_or_create_graph(session_id)
        node = graph.nodes.get(agent_name)
        if node is None:
            node = TopologyNode(
                id=agent_name,
                status="completed",
                started_at_ms=now_ms,
                completed_at_ms=now_ms,
            )
            graph.nodes[agent_name] = node
        else:
            node.status = "completed"
            node.completed_at_ms = now_ms

        graph.version += 1
        _touch_graph(graph)
        event = {
            "type": RuntimeEventName.TOPOLOGY_NODE_COMPLETED.value,
            "session_id": session_id,
            "agent_name": agent_name,
            "agent_input": agent_input,
            "agent_output": agent_output,
            "snapshot_version": graph.version,
            "snapshot": graph.snapshot(),
        }
        runtime_attributes = build_runtime_event_attributes(
            RuntimeEventName.TOPOLOGY_NODE_COMPLETED,
            session_id=session_id,
            snapshot_version=graph.version,
            **{
                RuntimeEventAttribute.AGENT_NAME.value: agent_name,
                RuntimeEventAttribute.AGENT_ID.value: agent_id,
                RuntimeEventAttribute.AGENT_INPUT.value: agent_input,
                RuntimeEventAttribute.AGENT_OUTPUT.value: agent_output,
            },
        )

        if agent_id is not None:
            event["agent_id"] = agent_id

    _publish(event, runtime_attributes)


def upsert_topology_edge(
    session_id: str,
    source: str,
    target: str,
    *,
    transport: str,
    status: str,
    operation: str | None = None,
    message_id: str | None = None,
    sequence: int | None = None,
    fork_id: str | None = None,
    kind: str = "agent_handoff",
    evidence: str | None = None,
    confidence: float | None = None,
    source_agent_span_id: str | None = None,
    source_agent_trace_id: str | None = None,
) -> None:
    edge_id = f"{transport}:{source}->{target}"
    if kind == "agent_handoff":
        edge_id = f"agent_handoff:{source}->{target}"
    now_ms = _now_ms()

    with _lock:
        graph = _get_or_create_graph(session_id)
        graph.edges[edge_id] = TopologyEdge(
            id=edge_id,
            source=source,
            target=target,
            kind=kind,
            transport=transport,
            status=status,
            operation=operation,
            message_id=message_id,
            sequence=sequence,
            fork_id=fork_id,
            evidence=evidence,
            confidence=confidence,
            updated_at_ms=now_ms,
        )
        graph.version += 1
        _touch_graph(graph)
        event = {
            "type": RuntimeEventName.TOPOLOGY_EDGE_UPDATED.value,
            "session_id": session_id,
            "edge_id": edge_id,
            "snapshot_version": graph.version,
            "snapshot": graph.snapshot(),
            "source_agent_span_id": source_agent_span_id,
            "source_agent_trace_id": source_agent_trace_id,
        }
        runtime_attributes = build_runtime_event_attributes(
            RuntimeEventName.TOPOLOGY_EDGE_UPDATED,
            session_id=session_id,
            snapshot_version=graph.version,
            **{
                RuntimeEventAttribute.SOURCE_AGENT.value: source,
                RuntimeEventAttribute.TARGET_AGENT.value: target,
                RuntimeEventAttribute.MESSAGE_ID.value: message_id,
                RuntimeEventAttribute.FORK_ID.value: fork_id,
                RuntimeEventAttribute.SEQUENCE.value: sequence,
                "topology.edge.evidence": evidence,
                "topology.edge.confidence": confidence,
                "topology.edge.id": edge_id,
                "topology.edge.kind": kind,
                "topology.edge.status": status,
                "network.protocol.name": transport,
                "operation.name": operation,
                **_source_agent_attributes(event),
            },
        )

    _publish(event, runtime_attributes)


def emit_topology_event(
    event_type: str,
    *,
    session_id: str,
    include_snapshot: bool = False,
    **attributes: Any,
) -> dict[str, str | bool | int | float] | None:
    with _lock:
        graph = _get_or_create_graph(session_id)
        _touch_graph(graph)
        event = {
            "type": event_type,
            "session_id": session_id,
            "snapshot_version": graph.version,
            **attributes,
        }
        if include_snapshot:
            event["snapshot"] = graph.snapshot()

        runtime_attributes = _runtime_attributes_for_event(
            event_type,
            session_id,
            graph.version,
            attributes,
        )

    return _publish(event, runtime_attributes)


def get_live_topology_snapshot(session_id: str) -> dict[str, Any]:
    with _lock:
        graph = _session_graphs.get(session_id)
        if graph is None:
            return {"session_id": session_id, "version": 0, "nodes": [], "edges": []}
        return graph.snapshot()


def next_session_event_version(session_id: str) -> int:
    """Return a monotonically increasing per-session version number.

    Used to order runtime events (such as tool lifecycle events) that are not
    represented as topology nodes/edges, so downstream materializers can reject
    stale or out-of-order updates.
    """
    with _lock:
        graph = _get_or_create_graph(session_id)
        graph.version += 1
        _touch_graph(graph)
        return graph.version


def _source_agent_attributes(attributes: dict[str, Any]) -> dict[str, str]:
    return {
        attribute.value: value
        for key, attribute in (
            ("source_agent_span_id", RuntimeEventAttribute.SOURCE_AGENT_SPAN_ID),
            ("source_agent_trace_id", RuntimeEventAttribute.SOURCE_AGENT_TRACE_ID),
        )
        if isinstance(value := attributes.get(key), str) and value
    }


def _runtime_attributes_for_event(
    event_type: str,
    session_id: str,
    snapshot_version: int,
    attributes: dict[str, Any],
) -> dict[str, str | bool | int | float]:
    event_name = RuntimeEventName(event_type)
    payload: dict[str, Any] = {}
    if "agent_name" in attributes:
        payload[RuntimeEventAttribute.AGENT_NAME.value] = attributes["agent_name"]
    if "source" in attributes:
        payload[RuntimeEventAttribute.SOURCE_AGENT.value] = attributes["source"]
    payload.update(_source_agent_attributes(attributes))
    if "target" in attributes:
        payload[RuntimeEventAttribute.TARGET_AGENT.value] = attributes["target"]
    if "message_id" in attributes:
        payload[RuntimeEventAttribute.MESSAGE_ID.value] = attributes["message_id"]
    for key, attribute in (
        ("message_input", RuntimeEventAttribute.MESSAGE_INPUT),
        ("message_output", RuntimeEventAttribute.MESSAGE_OUTPUT),
    ):
        if key in attributes:
            payload[attribute.value] = attributes[key]
    if "fork_id" in attributes:
        payload[RuntimeEventAttribute.FORK_ID.value] = attributes["fork_id"]
    if "sequence" in attributes:
        payload[RuntimeEventAttribute.SEQUENCE.value] = attributes["sequence"]
    if "protocol" in attributes:
        payload["network.protocol.name"] = attributes["protocol"]
    if "operation" in attributes:
        payload["operation.name"] = attributes["operation"]
    server_name = attributes.get("mcp_server_name")
    if isinstance(server_name, str) and server_name:
        payload["mcp.server.name"] = server_name
    if "parent_event_id" in attributes:
        payload[RuntimeEventAttribute.EVENT_PARENT_ID.value] = attributes[
            "parent_event_id"
        ]

    return build_runtime_event_attributes(
        event_name,
        session_id=session_id,
        snapshot_version=snapshot_version,
        **payload,
    )


def _publish(
    event: dict[str, Any],
    runtime_attributes: dict[str, str | bool | int | float],
) -> dict[str, str | bool | int | float] | None:
    if not is_realtime_observability_enabled():
        return
    emitted = emit_runtime_event(runtime_attributes)
    _notify_listeners(event)
    return emitted


def _notify_listeners(event: dict[str, Any]) -> None:
    with _lock:
        listeners = tuple(_listeners)

    for listener in listeners:
        listener(dict(event))


def _get_or_create_graph(session_id: str) -> SessionGraph:
    _evict_expired_locked()
    graph = _session_graphs.get(session_id)
    if graph is None:
        graph = SessionGraph(session_id=session_id)
        _session_graphs[session_id] = graph
        _enforce_max_sessions_locked(session_id)
    return graph


def _touch_graph(graph: SessionGraph) -> None:
    graph.updated_at_ms = _now_ms()


def _evict_expired_locked() -> None:
    """Remove sessions idle longer than the configured TTL. Caller holds _lock."""
    ttl_seconds = realtime_session_ttl_seconds()
    if not ttl_seconds:
        return
    cutoff_ms = _now_ms() - int(ttl_seconds * 1000)
    expired = [
        session_id
        for session_id, graph in _session_graphs.items()
        if graph.updated_at_ms < cutoff_ms
    ]
    for session_id in expired:
        _session_graphs.pop(session_id, None)


def _enforce_max_sessions_locked(protected_session_id: str | None = None) -> None:
    """Evict the oldest sessions when above the cap. Caller holds _lock."""
    max_sessions = realtime_max_sessions()
    if not max_sessions:
        return
    while len(_session_graphs) > max_sessions:
        oldest_id = min(
            _session_graphs,
            key=lambda sid: _session_graphs[sid].updated_at_ms,
        )
        if oldest_id == protected_session_id and len(_session_graphs) == 1:
            break
        _session_graphs.pop(oldest_id, None)


def _now_ms() -> int:
    return int(time.time() * 1000)
