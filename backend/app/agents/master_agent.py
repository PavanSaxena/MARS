import time
from pathlib import Path
from typing import Any, Dict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.chat_agent import chat_agent
from app.agents.finance_agent import finance_agent
from app.agents.legal_agent import legal_agent
from app.agents.operations_agent import operations_agent
from app.agents.rd_agent import rd_agent
from app.agents.router import classify_intent
from app.reasoning.aggregator import aggregator_agent
from app.state import State
from app.core.logging_config import get_logger

logger = get_logger("agents.master")
memory = MemorySaver()


def master_router(state: State) -> Dict[str, Any]:
    """Fan-out node that forwards the incoming message stream to department agents."""
    logger.info("[Master] Fanning out request to department agents: Finance, R&D, Legal, Operations")
    return {"messages": state.get("messages", [])}


def _pick_route(state: State) -> str:
    """Read the route classify_intent decided on ("pipeline" or "chat")."""
    return state.get("route") or "pipeline"


def build_graph():
    """
    Build and compile the multi-agent decision graph.

    Every turn first passes through `router`, which decides whether the
    message needs the full Legal/Finance/Operations/R&D analysis ("pipeline")
    or is ordinary conversation / a follow-up on a decision already made
    ("chat"). Without this, every message — including "hi", "test", or "go
    into more detail" — re-ran all four department agents from scratch each
    time, since each agent only ever looked at the latest message. Now only
    genuinely new decisions re-run the full pipeline; everything else gets a
    normal conversational reply that has access to the full thread history.
    """
    builder = StateGraph(State)

    builder.add_node("router", classify_intent)
    builder.add_node("master", master_router)
    builder.add_node("finance", finance_agent)
    builder.add_node("rd", rd_agent)
    builder.add_node("legal", legal_agent)
    builder.add_node("operations", operations_agent)
    builder.add_node("aggregator", aggregator_agent)
    builder.add_node("chat", chat_agent)

    builder.add_edge(START, "router")

    builder.add_conditional_edges(
        "router",
        _pick_route,
        {"pipeline": "master", "chat": "chat"},
    )

    builder.add_edge("master", "finance")
    builder.add_edge("master", "rd")
    builder.add_edge("master", "legal")
    builder.add_edge("master", "operations")

    builder.add_edge("finance", "aggregator")
    builder.add_edge("rd", "aggregator")
    builder.add_edge("legal", "aggregator")
    builder.add_edge("operations", "aggregator")

    builder.add_edge("aggregator", END)
    builder.add_edge("chat", END)

    return builder.compile(checkpointer=memory)


graph = build_graph()


from app.core.errors import is_rate_limit_error, format_rate_limit_error


def run_graph(
    user_input: str,
    thread_id: str = "default",
    model: str | None = None,
    force_pipeline: bool = False,
    raise_on_rate_limit: bool = False,
    as_of_date: str | None = None,
    exclude_case_id: str | None = None,
) -> tuple[str, dict]:
    """
    Execute the graph and return (final_output_text, retrieved_cases_by_department).

    `model` is optional and, when given, is written into the thread's
    checkpointed state as "<provider>:<model>" (see settings.AVAILABLE_MODELS).
    `force_pipeline`: when True, forces execution through the multi-agent decision pipeline.
    `raise_on_rate_limit`: when True, re-raises RateLimitError instead of returning formatted markdown.
    `as_of_date`: optional ISO date cutoff; excludes cases on/after this date and future outcomes.
    `exclude_case_id`: optional case_id to exclude from retrieval (prevents self-retrieval).
    """
    start_time = time.time()
    preview = user_input.replace("\n", " ")[:60]
    logger.info(f"[Graph] Starting execution (thread='{thread_id}', model='{model or 'default'}', query=\"{preview}\")")

    # Seed per-turn fields explicitly so stale values from earlier turns on
    # the same thread cannot survive if a downstream node skips or fails.
    initial_state: Dict[str, Any] = {
        "messages": [{"role": "user", "content": user_input}],
        "problem_statement": user_input,
        "as_of_date": as_of_date,
        "exclude_case_id": exclude_case_id,
        "final_output": None,
        "retrieved_cases": None,
    }
    if model:
        initial_state["model"] = model
    if force_pipeline:
        initial_state["route"] = "pipeline"
        initial_state["active_departments"] = ["finance", "rd", "legal", "operations"]

    config = {"configurable": {"thread_id": thread_id}}
    try:
        final_state = graph.invoke(initial_state, config=config)
        output_text = final_state.get("final_output")
        if not isinstance(output_text, str) or not output_text.strip():
            raise RuntimeError("Graph completed without producing a final_output.")
        retrieved_cases = final_state.get("retrieved_cases") or {}
        elapsed = time.time() - start_time
        route = final_state.get("route", "pipeline")
        logger.info(f"[Graph] Execution completed in {elapsed:.2f}s (route='{route}')")
        return output_text, retrieved_cases
    except Exception as exc:
        elapsed = time.time() - start_time
        if is_rate_limit_error(exc):
            logger.warning(f"[Graph] Rate limit encountered after {elapsed:.2f}s: {exc}")
            if raise_on_rate_limit:
                raise exc
            return format_rate_limit_error(exc, model_name=model), {}
        logger.error(f"[Graph] Execution failed after {elapsed:.2f}s: {exc}", exc_info=True)
        raise exc


def get_thread_model(thread_id: str) -> str:
    """Return the model currently active for a thread (falls back to the
    default if the thread hasn't set one yet, e.g. first message)."""
    from app.core.config import settings

    config = {"configurable": {"thread_id": thread_id}}
    snapshot = graph.get_state(config)
    model = (snapshot.values or {}).get("model") if snapshot else None
    return model or settings.DEFAULT_MODEL


def save_graph_visualization(output_path: str = "graph.png") -> str:
    """Render the graph diagram to a PNG file and return the absolute path."""
    png_bytes = graph.get_graph().draw_mermaid_png()
    target = Path(output_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(png_bytes)
    return str(target)
