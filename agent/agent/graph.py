"""Build the incident graph from node callables and the routing table in routing.py.

Every edge, including the one out of START, is a conditional edge whose function reads only the
state. Nodes are injected so the tests can run the same graph with scripted stages.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from langgraph.graph import START, StateGraph

from agent.routing import SHARED, STAGED, edges, first_node
from agent.state import State

NodeFn = Callable[[State], Awaitable[dict[str, Any]]]


def node_names(mode: str) -> tuple[str, ...]:
    return (("single",) if mode == "single" else STAGED) + SHARED


def build_graph(nodes: Mapping[str, NodeFn], mode: str) -> StateGraph:
    names = node_names(mode)
    missing = [n for n in names if n not in nodes]
    if missing:
        raise ValueError(f"missing nodes for mode {mode}: {missing}")
    graph = StateGraph(State)
    for name in names:
        graph.add_node(name, nodes[name])
    start = first_node(mode)
    graph.add_conditional_edges(START, lambda state: start, [start])
    for source, (route, targets) in edges(mode).items():
        graph.add_conditional_edges(source, route, targets)
    return graph
