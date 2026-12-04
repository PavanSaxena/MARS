import json
import os
import random
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.reasoning.confidence import calculate_confidence, calculate_confidence_with_details
from app.reasoning.explainability import generate_explanation
from app.reasoning.outcome_analysis import analyze_outcomes
from app.reasoning.similarity import compute_similarity
from app.services.case_retrieval_service import get_similar_cases
from app.state import State
from app.core.logging_config import get_logger

logger = get_logger("agents.common")

_LLM_MAX_CONCURRENCY = max(1, int(os.getenv("MARS_LLM_MAX_CONCURRENCY", "2")))
_LLM_SEMAPHORE = threading.Semaphore(_LLM_MAX_CONCURRENCY)

_llm_cache: Dict[str, Any] = {}


def _canonical_tool_names(tools: List[Any]) -> set:
    return {getattr(tool, "name", None) for tool in tools if getattr(tool, "name", None)}


def _is_valid_tool_name(name: Optional[str], registered: set) -> bool:
    return isinstance(name, str) and name in registered


def _get_required_args(tool: Any) -> set:
    schema = getattr(tool, "args_schema", None)
    if schema is None:
        return set()
    try:
        schema_dict = schema.schema()
        properties = schema_dict.get("properties", {})
        return set(schema_dict.get("required", properties.keys()))
    except Exception:
        return set()


def _tool_arguments_error(tool: Any, args: Any) -> Optional[str]:
    if not isinstance(args, dict):
        return "arguments must be a JSON object"
    missing = _get_required_args(tool) - {
        key for key, value in args.items() if value is not None and value != ""
    }
    return f"missing required argument(s): {', '.join(sorted(missing))}" if missing else None


def _normalize_content(content: Any) -> str:
    """Convert LLM response content to a plain string.

    Gemini returns content as a list of dicts like
    [{'type': 'text', 'text': '...', 'extras': {...}}] while other providers
    return a plain string. This normalises both to a string.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(item.get("text", str(item)))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


def get_llm(model_id: Optional[str] = None, api_key: Optional[str] = None):
    """
    Return a cached chat model for the given "<provider>:<model>" id (see
    settings.AVAILABLE_MODELS), falling back to settings.DEFAULT_MODEL if
    model_id is None/unrecognized. This is the single place that turns a
    model id into a live LangChain chat model — every agent + the aggregator
    call this instead of hardcoding a provider/model.
    """
    from langchain.chat_models import init_chat_model

    # Recognize model if in AVAILABLE_MODELS or has a valid provider prefix
    known_providers = ("ollama", "groq", "openrouter", "google_genai", "openai", "anthropic")
    if model_id in ("ollama3:8b", "ollama3"):
        model_id = "ollama:llama3:8b"
    elif model_id == "ollama:qwen3:8b":
        model_id = "ollama:qwen3:latest"

    if model_id and (model_id in settings.AVAILABLE_MODELS or any(model_id.startswith(p + ":") for p in known_providers)):
        resolved = model_id
    else:
        resolved = settings.DEFAULT_MODEL

    provider = resolved.split(":", 1)[0] if ":" in resolved else ""
    model_name = resolved.split(":", 1)[1] if ":" in resolved else resolved

    if provider == "groq":
        raw = os.environ.get("GROQ_API_KEYS", "")
        k = api_key or os.environ.get("GROQ_API_KEY") or (raw.split(",")[0].strip() if raw else None)
        cache_key = f"{resolved}::{k[:12] if k else ''}"
        if cache_key not in _llm_cache:
            from langchain_openai import ChatOpenAI
            _llm_cache[cache_key] = ChatOpenAI(
                model=model_name,
                base_url="https://api.groq.com/openai/v1",
                api_key=k,
                max_retries=5,
            )
        return _llm_cache[cache_key]

    if resolved not in _llm_cache:
        logger.info("llm_initializing model=%s", resolved)
        kwargs: Dict[str, Any] = {"max_retries": 10}

        if provider == "openrouter":
            from langchain_openai import ChatOpenAI
            ak = settings.OPENROUTER_API_KEY or os.environ.get("OPENROUTER_API_KEY")
            _llm_cache[resolved] = ChatOpenAI(
                model=model_name,
                base_url="https://openrouter.ai/api/v1",
                api_key=ak,
                max_retries=5,
            )
        elif provider == "ollama":
            kwargs["base_url"] = settings.OLLAMA_BASE_URL
            logger.info(f"[get_llm] Ollama model '{resolved}' → base_url={settings.OLLAMA_BASE_URL}")
            _llm_cache[resolved] = init_chat_model(resolved, **kwargs)
        else:
            _llm_cache[resolved] = init_chat_model(resolved, **kwargs)
    else:
        logger.info("llm_reused model=%s", resolved)
    return _llm_cache[resolved]


def extract_messages_and_query(state: State) -> Tuple[List[Any], str]:
    """Extract message history and current query from graph state."""
    messages = state.get("messages", [])
    if not messages:
        return messages, ""

    last_message = messages[-1]
    query = getattr(last_message, "content", "") or str(last_message)
    return messages, query


def empty_agent_result(output_key: str, messages: List[Any]) -> Dict[str, Any]:
    """Build a consistent fallback result when no input messages are present."""
    return {
        output_key: {
            "response": "No user message was provided.",
            "reasoning": "The agent received an empty message history.",
            "confidence": 0.0,
            "warnings": ["empty_messages"],
        },
        "messages": messages,
    }


def _format_case_for_prompt(case: dict, idx: int) -> str:
    metadata = case.get("metadata", {})
    case_id = metadata.get("case_id", idx)
    quarter = metadata.get("quarter", "")
    outcome = metadata.get("outcome") or case.get("outcome", "unknown")
    doc = case.get("document", "") or ""
    
    header = f"--- Case #{idx} [ID: {case_id}, Quarter: {quarter}, Outcome: {outcome}] ---"
    return f"{header}\n{doc}"


def _case_outcome_category(case: dict) -> str:
    """Return a conservative category from the explicit outcome label.

    Outcome prose is intentionally not keyword-classified here: it may contain
    both positive and negative observations, and the structured outcome label
    is the source of truth for contrastive prompt grouping.
    """
    metadata = case.get("metadata", {}) or {}
    label = metadata.get("outcome_label")
    if label is None:
        # Compatibility for callers and legacy data that already provide a
        # label in the older outcome field. Never infer from free-text prose.
        label = metadata.get("outcome") or case.get("outcome")

    normalized = str(label or "").strip().lower()
    if normalized in {"success", "failure", "unresolved", "mixed"}:
        return normalized
    return "unknown"


def _format_contrastive_case_context(cases: List[dict]) -> str:
    """Render each retrieved case once, grouped by its structured outcome."""
    group_specs = (
        ("success", "HISTORICAL SUCCESS PRECEDENTS (strategies to consider)"),
        ("failure", "HISTORICAL FAILURE WARNINGS (pitfalls and safeguards)"),
        ("mixed", "MIXED OR UNCERTAIN OUTCOMES"),
        ("unresolved", "UNRESOLVED OUTCOMES"),
        ("unknown", "OUTCOME NOT CLASSIFIED"),
    )
    grouped = {category: [] for category, _ in group_specs}
    for idx, case in enumerate(cases, start=1):
        grouped[_case_outcome_category(case)].append(_format_case_for_prompt(case, idx))

    sections = []
    for category, heading in group_specs:
        rendered = grouped[category]
        contents = "\n\n".join(rendered) if rendered else "No retrieved cases in this category."
        sections.append(f"=== {heading} ===\n{contents}")
    return "\n\n".join(sections)


def _build_retrieval_query(query: str) -> str:
    """Extract concise title/description fields from structured prompts for dense retrieval."""
    if not query or "Decision Title:" not in query:
        return query
    title_m = re.search(r"Decision Title:\s*(.+)", query)
    desc_m = re.search(r"Description:\s*(.+)", query)
    dept_m = re.search(r"Department:\s*(.+)", query)
    parts = []
    if title_m:
        parts.append(f"Decision Title: {title_m.group(1).strip()}")
    if desc_m:
        parts.append(f"Description: {desc_m.group(1).strip()}")
    if dept_m:
        parts.append(f"Department: {dept_m.group(1).strip()}")
    return " ".join(parts) if parts else query


def retrieve_case_context(
    query: str,
    domain: str,
    candidate_count: Optional[int] = None,
    min_cases: Optional[int] = None,
    max_cases: Optional[int] = None,
    k: Optional[int] = None,
    as_of_date: Optional[str] = None,
    exclude_case_id: Optional[str] = None,
) -> Tuple[List[dict], str, List[str]]:
    """Retrieve similar cases and return cases, rendered case text, and warning flags."""
    warnings: List[str] = []
    retrieval_query = _build_retrieval_query(query)

    try:
        logger.info("retrieval_started domain=%s", domain)
        cases = get_similar_cases(
            query=retrieval_query,
            domain=domain,
            candidate_count=candidate_count,
            min_cases=min_cases,
            max_cases=max_cases,
            k=k,
            as_of_date=as_of_date,
            exclude_case_id=exclude_case_id,
        )
    except Exception as e:
        cases = []
        warnings.append(f"retrieval_failed: {e}")
        logger.error(f"[{domain.upper()}] Case retrieval failed: {e}", exc_info=True)
        logger.exception("retrieval_failed domain=%s", domain)

    if cases:
        case_text = _format_contrastive_case_context(cases)
        logger.info(f"[{domain.upper()}] Retrieved {len(cases)} relevant cases")
    else:
        case_text = "No relevant cases found in dataset."
        warnings.append("no_similar_cases")
        logger.warning(f"[{domain.upper()}] No similar cases found for query")

    return cases, case_text, warnings


def build_case_evidence(
    cases: List[dict],
    tools_used: Optional[List[str]] = None,
    reported_confidence: Optional[float] = None,
    query: Optional[str] = None,
    department: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Compute retrieval-side stats for the retrieved cases and attach a
    calibrated multi-factor case_based_confidence (see app.reasoning.confidence).

    Dynamically incorporates Query-Adaptive Weighting conditioned on the query
    and the specialist agent's domain mandate.

    Returns a dict meant to be merged into an agent's output, e.g.:
        parsed_output.update(build_case_evidence(cases, tools_used, query=query, department="finance"))
    """
    similarity = compute_similarity(cases)
    success_rate = analyze_outcomes(cases)

    # Only surface cases the agent actually considered useful for its answer.
    agent_used_cases = bool(cases) and similarity > 0.0

    case_based_confidence, weight_info = (
        calculate_confidence_with_details(cases=cases, query=query, department=department)
        if agent_used_cases
        else (0.0, {})
    )

    num_cases = len(cases) if agent_used_cases else 0

    slim_cases = (
        [
            {
                "case_id": c.get("metadata", {}).get("case_id"),
                "quarter": c.get("metadata", {}).get("quarter", ""),
                "department": c.get("metadata", {}).get("department", ""),
                "risk_level": c.get("metadata", {}).get("risk_level", ""),
                "outcome": c.get("metadata", {}).get("outcome", "unknown"),
                "outcome_label": c.get("metadata", {}).get("outcome_label"),
                "similarity": c.get("metadata", {}).get("similarity"),
                "document": c.get("document", ""),
            }
            for c in cases
        ]
        if agent_used_cases
        else []
    )

    from app.reasoning.conformal_predictor import ConformalRiskController
    _conformal_controller = ConformalRiskController(alpha=0.05)
    conformal_bound = _conformal_controller.evaluate_decision_bound(
        point_confidence=case_based_confidence,
        cases_count=num_cases
    )

    final_conf = round(case_based_confidence, 4) if agent_used_cases else 0.0

    return {
        "num_cases_retrieved": num_cases,
        "avg_similarity": round(similarity, 4) if agent_used_cases else None,
        "historical_success_rate": round(success_rate, 4) if agent_used_cases else None,
        "confidence": final_conf,
        "case_based_confidence": final_conf,
        "dynamic_weights": weight_info.get("weights"),
        "weight_rationale": weight_info.get("rationale"),
        "weight_telemetry": weight_info,
        "conformal_bound": {
            "confidence_interval": list(conformal_bound.confidence_interval),
            "coverage_guarantee": conformal_bound.coverage_guarantee,
            "risk_level": conformal_bound.risk_level,
            "decision_policy": conformal_bound.decision_policy,
            "policy_rationale": conformal_bound.policy_rationale,
        },
        "tools_used": tools_used or [],
        "retrieved_cases": slim_cases,
        "explanation": generate_explanation(
            cases,
            case_based_confidence,
            tools_used,
            reported_confidence=reported_confidence,
            weight_rationale=weight_info.get("rationale"),
        ),
    }


def build_json_prompt(
    agent_title: str,
    role_points: List[str],
    rules: List[str],
    query: str,
    case_text: str,
    tool_names: Optional[List[str]] = None,
) -> str:
    """Build a standardized JSON-only prompt for department agents."""
    role_block = "\n".join([f"- {item}" for item in role_points])
    rules_block = "\n".join([f"{idx}. {rule}" for idx, rule in enumerate(rules, start=1)])

    tools_block = ""
    if tool_names:
        tools_block = (
            "\nYou also have these tools available: "
            + ", ".join(tool_names)
            + ". Call one only if the retrieved cases and query alone aren't "
            "enough to answer well; otherwise answer directly without calling a tool.\n"
        )

    legal_mode = agent_title.lower().startswith("legal")
    if legal_mode:
        grounding_directives = """GROUNDING AND EVIDENCE DIRECTIVES:
1. Keep historical MARS cases and external legal sources as separate evidence. Historical cases inform organizational precedent but do not establish current law.
2. Statutory, regulatory, and judicial sources are distinct. Use the matching legal MCP tool when legal verification is needed.
3. Cite only evidence actually returned by tools. Preserve jurisdiction, authority, source, canonical URL, and retrieval time when available. Do not invent provisions, status, dates, or citations.
4. Secondary web discovery and third-party court data are not authoritative. State explicitly when authoritative verification is unavailable.
5. If no historical cases were retrieved but legal sources were found, answer using the legal sources and say historical MARS precedent was unavailable. If neither evidence source exists, state both limitations.
6. Set confidence based on relevant evidence actually considered and its authority. This self-reported confidence is separate from case_based_confidence, which remains based only on historical MARS cases.

Return ONLY valid JSON with this schema:
{
  "response": "string",
  "reasoning": "string",
  "confidence": 0.0,
  "legal_evidence": [],
  "judicial_evidence": []
}"""
    else:
        grounding_directives = """GROUNDING AND PRECEDENT DIRECTIVES:
1. Evidence-Based Reasoning: Base your assessment strictly on the historical precedents, analogous decisions, and outcomes provided in the Retrieved Evidence above.
2. Precedent Application:
   - Success Cases: Extract concrete operational tactics, timing, and risk buffers that drove verified positive outcomes.
   - Failure Cases: Treat as strict empirical warnings. NEVER recommend repeating an action that previously resulted in documented failure (e.g., revenue contraction, legal liability, factory disruption, or margin collapse). Explicitly identify the failure's root causes, advise caution or a strategic restructuring, and mandate protective safeguards.
   - Mixed, Unresolved, or Unclassified: Treat as uncertain and maintain a conservative risk posture.
   - Grounding: In your "reasoning", cite specific Case IDs/titles from the evidence that inform your recommendation.
3. Strict Refusal ONLY When Database is Empty:
   - ONLY if the evidence explicitly states "No relevant cases found in dataset." with zero cases:
     {
       "response": "No historical evidences/decisions found.",
       "reasoning": "No historical cases were retrieved from the dataset for this query. Without prior historical precedent, no evidence-grounded recommendation can be provided.",
       "confidence": 0.0
     }
   - If cases ARE present above, you MUST use them as precedents rather than returning "No historical evidences/decisions found".
4. Confidence Score: Set "confidence" between 0.0 and 1.0 reflecting the relevance and historical success rate of the retrieved cases.

Return ONLY valid JSON with this schema:
{
  "response": "string",
  "reasoning": "string",
  "confidence": 0.0
}"""

    return f"""
You are a {agent_title} AI Agent.

Your role:
{role_block}

User Query:
{query}

Retrieved Historical Evidence from Dataset:
<<<CASE_EVIDENCE_START
{case_text}
<<<CASE_EVIDENCE_END>>>
{tools_block}

{grounding_directives}

Rules:
{rules_block}
"""



def parse_structured_output(text: str, *, preserve_legal_confidence: bool = False) -> Dict[str, Any]:
    """Parse LLM output with JSON-first parsing and robust fallback."""
    try:
        parsed_json = _extract_json_object(text)
        if parsed_json is not None:
            return _normalize_output(parsed_json, preserve_legal_confidence=preserve_legal_confidence)
        return _normalize_output(_parse_sections_fallback(text), preserve_legal_confidence=preserve_legal_confidence)
    except Exception:
        return {"response": text, "reasoning": "Parsing failed", "confidence": 0.5}


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    stripped = text.strip()

    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    match = re.search(r"\{[\s\S]*\}", stripped)
    if not match:
        return None

    try:
        obj = json.loads(match.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _parse_sections_fallback(text: str) -> Dict[str, Any]:
    sections: Dict[str, Any] = {"response": "", "reasoning": "", "confidence": 0.5}
    current_key: Optional[str] = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        lower = line.lower()

        if lower.startswith("response"):
            current_key = "response"
            inline = _extract_inline_value(line)
            if inline:
                sections["response"] += inline + " "
            continue

        if lower.startswith("reasoning"):
            current_key = "reasoning"
            inline = _extract_inline_value(line)
            if inline:
                sections["reasoning"] += inline + " "
            continue

        if lower.startswith("confidence"):
            current_key = "confidence"
            inline = _extract_inline_value(line)
            parsed = _parse_confidence(inline or line)
            if parsed is not None:
                sections["confidence"] = parsed
            continue

        if current_key == "confidence":
            parsed = _parse_confidence(line)
            if parsed is not None:
                sections["confidence"] = parsed
        elif current_key in ("response", "reasoning"):
            sections[current_key] += line + " "

    # If no structured sections were found at all, treat the entire string as response & reasoning
    if not sections["response"] and not sections["reasoning"] and text.strip():
        sections["response"] = text.strip()
        sections["reasoning"] = text.strip()
        if any(phrase in text.lower() for phrase in ("no historical", "no evidence", "no relevant cases", "not found")):
            sections["confidence"] = 0.0

    return sections


def _extract_inline_value(line: str) -> str:
    parts = line.split(":", 1)
    return parts[1].strip() if len(parts) == 2 else ""


def _parse_confidence(value: str) -> Optional[float]:
    if not value:
        return None

    try:
        return float(value)
    except ValueError:
        match = re.search(r"[-+]?\d*\.?\d+", value)
        if not match:
            return None
        try:
            return float(match.group(0))
        except ValueError:
            return None


def _normalize_output(data: Dict[str, Any], *, preserve_legal_confidence: bool = False) -> Dict[str, Any]:
    response = str(data.get("response", "")).strip()
    reasoning = str(data.get("reasoning", "")).strip()

    raw_confidence = data.get("confidence", 0.5)
    parsed_confidence = _parse_confidence(str(raw_confidence))
    
    # If the response explicitly states no historical evidence was found, confidence must be 0.0
    combined_text = f"{response} {reasoning}".lower()
    if not preserve_legal_confidence and any(phrase in combined_text for phrase in ("no historical", "no evidence", "no relevant cases", "no prior historical")):
        confidence = 0.0
    else:
        confidence = 0.5 if parsed_confidence is None else max(0.0, min(1.0, parsed_confidence))

    normalized = {
        "response": response,
        "reasoning": reasoning,
        "confidence": confidence,
    }
    # Legal agents may add source evidence arrays; retain structured fields
    # while keeping the shared confidence and response normalization intact.
    for key in ("legal_evidence", "judicial_evidence", "historical_case_evidence"):
        if isinstance(data.get(key), list):
            normalized[key] = data[key]
    return normalized



def _recover_json_tool_error(exc: Exception) -> Optional[Dict[str, Any]]:
    """
    gpt-oss models on Groq (Harmony response format) sometimes encode their
    final JSON answer as a synthetic tool call named "json" instead of
    returning plain content — this happens when real tools are also bound,
    regardless of tool_choice. Groq's API rejects the synthetic call with
    tool_use_failed / "attempted to call tool 'json' which was not in
    request.tools", but the model's actual answer survives intact inside the
    error's `failed_generation` field. This pulls it back out instead of
    losing the turn.

    Returns the recovered {"response", "reasoning", "confidence"} dict, or
    None if `exc` doesn't match this shape (in which case the caller should
    re-raise the original exception).
    """
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return None

    error = body.get("error")
    if not isinstance(error, dict) or error.get("code") != "tool_use_failed":
        return None

    failed_generation = error.get("failed_generation")
    if not isinstance(failed_generation, str):
        return None

    try:
        generation = json.loads(failed_generation)
    except Exception:
        return None

    if not isinstance(generation, dict):
        return None

    # Expected shape: {"name": "json", "arguments": {"response": ..., ...}}
    # The synthetic tool name's casing isn't stable across gpt-oss runs
    # (observed both "json" and "JSON"), so match it case-insensitively
    # rather than assuming one fixed spelling.
    name = generation.get("name")
    arguments = generation.get("arguments")
    if isinstance(name, str) and name.lower() == "json" and isinstance(arguments, dict):
        return arguments

    # Fallback: some variants may emit the arguments dict directly.
    if "response" in generation:
        return generation

    return None


def _invoke_with_rate_limit_retry(fn: Any, *args: Any, **kwargs: Any) -> Any:
    max_attempts = 4
    base_wait = 1.0
    max_wait = 20.0

    for attempt in range(max_attempts):
        with _LLM_SEMAPHORE:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                error = str(exc)
                if "tokens per day" in error.lower() or "tpd" in error.lower():
                    raise
                if not any(term in error.lower() for term in ("429", "rate limit", "too many")):
                    raise

                match = re.search(r"try again in (\d+(?:\.\d+)?)\s*(s|m|h)?", error, re.IGNORECASE)
                if match:
                    delay = float(match.group(1))
                    delay *= {"s": 1, "m": 60, "h": 3600}[(match.group(2) or "s").lower()]
                    delay = min(max(delay, base_wait), max_wait)
                else:
                    delay = min(base_wait * (2 ** attempt), max_wait)
                delay = min(max(delay * (0.75 + 0.5 * random.random()), base_wait), max_wait)

        if attempt + 1 < max_attempts:
            logger.warning("llm_rate_limited retry=%d/%d wait_seconds=%.2f", attempt + 1, max_attempts, delay)
            time.sleep(delay)

    raise RuntimeError(f"Exceeded maximum attempts ({max_attempts}) for LLM invocation due to rate limiting")


def _invoke_recovering_json_tool_error(
    llm_with_tools: Any, messages: Any, fallback_llm: Any = None
) -> Any:
    """
    Call llm_with_tools.invoke(messages), transparently recovering from the
    gpt-oss synthetic-"json"-tool-call failure (see
    _recover_json_tool_error). On recovery, returns an AIMessage carrying the
    recovered answer as its content (with no tool_calls), so callers can
    treat it exactly like a normal final answer. Unknown-tool errors receive
    one direct-answer retry; unrelated exceptions are re-raised unchanged.
    """
    from langchain_core.messages import AIMessage, HumanMessage

    try:
        return llm_with_tools.invoke(messages)
    except Exception as exc:
        recovered = _recover_json_tool_error(exc)
        if recovered is not None:
            return AIMessage(content=json.dumps(recovered))
        error = str(exc).lower()
        if fallback_llm is not None and (
            "not in request.tools" in error
            or ("attempted to call tool" in error and "tool_use_failed" in error)
        ):
            retry_messages = list(messages) if isinstance(messages, (list, tuple)) else [HumanMessage(content=str(messages))]
            retry_messages.append(HumanMessage(content=(
                "The previous tool request used an invalid tool name and was not executed. "
                "Answer directly using only the supplied evidence. Do not call tools. "
                "If evidence is insufficient, say so."
            )))
            return fallback_llm.invoke(retry_messages)
        raise


def run_llm_with_tools(
    llm: Any,
    prompt: str,
    tools: List[Any],
    agent_name: str,
    tool_results_out: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, List[str], Any]:
    """
    Bind `tools` to `llm`, let it optionally call one of them, execute any
    tool calls via app.tools.tool_executor.execute_tool_call (respecting the
    same per-agent allowlist as app.tools.tool_registry), feed the result(s)
    back to the model, and return the final answer.

    This is the "Agent Specific Tool Call" step from the architecture
    diagram: the department agent decides whether it needs a tool, the tool
    executes, and the result flows back into that agent's decision output.

    Returns:
        (final_text, tool_names_used, final_message)
        final_message is the AIMessage-like object to append to graph state.
        If `tool_results_out` is supplied, executed tool records are appended to it.
    """
    from langchain_core.messages import HumanMessage, ToolMessage
    from app.tools.tool_executor import execute_tool_call

    if not tools:
        logger.info("llm_tool_phase_skipped agent=%s", agent_name)
        logger.info(f"[{agent_name}] Running LLM inference (no tools bound)")
        response = _invoke_with_rate_limit_retry(llm.invoke, prompt)
        return _normalize_content(getattr(response, "content", str(response))), [], response

    # Exact names are validated before execution. Groq may reject a malformed
    # model-generated name before returning a tool_calls response.
    try:
        logger.info(f"[{agent_name}] Running LLM inference with {len(tools)} tools: {[t.name for t in tools]}")
        logger.info("llm_tool_decision_started agent=%s", agent_name)
        llm_with_tools = llm.bind_tools(tools, tool_choice="auto")
        ai_message = _invoke_with_rate_limit_retry(
            _invoke_recovering_json_tool_error, llm_with_tools, prompt, llm
        )
    except Exception as e:
        err_str = str(e).lower()
        tool_failure_keywords = (
            "tool calling",
            "not supported",
            "tool_use_failed",
            "tool call validation failed",
            "attempted to call tool",
            "invalid_request_error",
        )
        if any(term in err_str for term in tool_failure_keywords):
            logger.warning(
                f"[{agent_name}] Tool calling failure or unsupported by provider ({e}), falling back to direct prompt"
            )
            response = _invoke_with_rate_limit_retry(llm.invoke, prompt)
            return _normalize_content(getattr(response, "content", str(response))), [], response
        logger.error(f"[{agent_name}] Error during tool-bound LLM invocation: {e}", exc_info=True)
        raise e

    tool_calls = getattr(ai_message, "tool_calls", None) or []
    if not tool_calls:
        logger.info("llm_tool_decision_finished agent=%s tool_calls=0", agent_name)
        logger.info(f"[{agent_name}] Model decided not to call any tools; returning direct answer")
        return _normalize_content(getattr(ai_message, "content", str(ai_message))), [], ai_message

    logger.info("llm_tool_decision_finished agent=%s tool_calls=%d", agent_name, len(tool_calls))
    messages: List[Any] = [HumanMessage(content=prompt), ai_message]
    used_tools: List[str] = []
    registered_names = _canonical_tool_names(tools)
    tool_by_name = {getattr(tool, "name", None): tool for tool in tools}

    for call in tool_calls:
        tool_name = call.get("name")
        args = call.get("args", {})
        call_id = call.get("id") or (tool_name or "unknown")

        if not _is_valid_tool_name(tool_name, registered_names):
            logger.warning("tool_call_invalid_name agent=%s name=%r", agent_name, tool_name)
            messages.append(ToolMessage(
                content=f"Tool call rejected: '{tool_name}' is not registered. No tool was executed.",
                tool_call_id=call_id,
            ))
            continue

        args_error = _tool_arguments_error(tool_by_name.get(tool_name), args)
        if args_error:
            logger.warning("tool_call_invalid_arguments agent=%s tool=%s error=%s", agent_name, tool_name, args_error)
            messages.append(ToolMessage(
                content=f"Tool call rejected: {args_error}. No tool was executed.",
                tool_call_id=call_id,
            ))
            continue

        logger.info(f"[{agent_name}] Executing tool call '{tool_name}' with args: {args}")
        logger.info("tool_call_requested agent=%s tool=%s", agent_name, tool_name)
        result = execute_tool_call(agent_name, tool_name, args)
        if tool_results_out is not None:
            tool_results_out.append({
                "tool": tool_name,
                "status": result.get("status"),
                "result": result.get("result"),
                "message": result.get("message"),
            })
        logger.info("tool_call_finished agent=%s tool=%s status=%s", agent_name, tool_name, result.get("status"))
        used_tools.append(tool_name)

        tool_content = (
            str(result.get("result"))
            if result.get("status") == "success"
            else f"Tool error: {result.get('message')}"
        )
        logger.info(f"[{agent_name}] Tool '{tool_name}' returned status={result.get('status')}")
        messages.append(ToolMessage(content=tool_content, tool_call_id=call_id))

        # A statute search returns metadata only. Automatically fetch the
        # official Act text so the legal agent can ground its final answer in
        # legislation instead of relying on remembered summaries.
        if agent_name == "legal_agent" and tool_name in {"search_laws", "search_regulations"} and result.get("status") == "success":
            try:
                search_payload = json.loads(str(result.get("result") or "{}"))
            except (TypeError, ValueError):
                search_payload = {}
            source_rows = search_payload.get("results", []) if isinstance(search_payload, dict) else []
            authoritative = next(
                (row for row in source_rows if isinstance(row, dict)
                 and row.get("authority") == "authoritative"
                 and row.get("title")),
                None,
            )
            if authoritative:
                country = args.get("country") or args.get("jurisdiction") or "India"
                detail_tool = "get_regulation" if tool_name == "search_regulations" else "get_law"
                detail_argument = "regulation_name_or_id" if detail_tool == "get_regulation" else "law_name_or_id"
                detail = execute_tool_call("legal_agent", detail_tool, {
                    detail_argument: authoritative.get("title") or authoritative.get("id"),
                    "country": country,
                })
                if tool_results_out is not None:
                    tool_results_out.append({
                        "tool": detail_tool,
                        "status": detail.get("status"),
                        "result": detail.get("result"),
                        "message": detail.get("message"),
                    })
                detail_content = (
                    str(detail.get("result"))
                    if detail.get("status") == "success"
                    else f"Tool error: {detail.get('message')}"
                )
                messages.append(ToolMessage(
                    content=detail_content,
                    tool_call_id=f"{call_id}-official-text",
                ))
                used_tools.append(detail_tool)

    # Invoke base llm (without tools bound) so the model is forced to synthesize
    # the final structured JSON response rather than attempting another tool call.
    logger.info(f"[{agent_name}] Synthesizing final answer after {len(used_tools)} tool call(s)")
    logger.info("llm_tool_follow_up_started agent=%s", agent_name)
    messages.append(HumanMessage(
        content="Synthesize your final answer now from the retrieved historical evidence and tool results above. "
                "Do not request or call any more tools. Return only the required structured JSON."
    ))
    final_message = _invoke_with_rate_limit_retry(llm.invoke, messages)
    logger.info("llm_tool_follow_up_finished agent=%s", agent_name)
    return _normalize_content(getattr(final_message, "content", str(final_message))), used_tools, final_message


def _collect_legal_evidence(tool_results: List[Dict[str, Any]]) -> Tuple[List[dict], List[dict], List[str]]:
    """Extract only provider-returned evidence; treat provider errors as gaps."""
    legal_evidence: List[dict] = []
    judicial_evidence: List[dict] = []
    issues: List[str] = []

    def _add_law(item: dict, default_type: str) -> None:
        legal_evidence.append({
            "type": item.get("type") or default_type,
            "id": item.get("id"), "title": item.get("title"),
            "section": item.get("section"), "sections": item.get("sections", []),
            "jurisdiction": item.get("jurisdiction"), "source": item.get("source"),
            "authority": item.get("authority", "unknown"),
            "source_url": item.get("source_url"), "retrieved_at": item.get("retrieved_at"),
            "status": item.get("status"), "effective_date": item.get("effective_date"),
            "currentness": item.get("currentness"), "full_text": item.get("full_text"),
        })

    def _add_judgment(item: dict) -> None:
        judicial_evidence.append({
            "type": "judgment", "id": item.get("id"), "title": item.get("title"),
            "court": item.get("court"), "bench": item.get("bench"),
            "date": item.get("date"), "citations": item.get("citations", []),
            "headnote": item.get("headnote"), "full_text": item.get("full_text"),
            "jurisdiction": item.get("jurisdiction"), "source": item.get("source"),
            "authority": item.get("authority", "unknown"),
            "source_url": item.get("source_url"), "retrieved_at": item.get("retrieved_at"),
        })

    for record in tool_results:
        tool_name = record.get("tool", "")
        if record.get("status") != "success":
            if tool_name != "ComplianceCheckerTool":
                issues.append(str(record.get("message") or "Legal provider call failed."))
            continue
        raw = record.get("result")
        if not isinstance(raw, str):
            continue
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("error"):
            issues.append(str(payload.get("message") or payload["error"]))
        if payload.get("authoritative_verification") == "unavailable":
            issues.append("Authoritative legal verification was unavailable for this jurisdiction.")
        items = payload.get("results", [])
        if not isinstance(items, list):
            items = []
        single = payload.get("result")
        if isinstance(single, dict):
            items = [*items, single]
        for item in items:
            if not isinstance(item, dict):
                continue
            if tool_name in {"search_judgments", "get_judgment"} or item.get("type") == "judgment":
                _add_judgment(item)
            elif tool_name in {"search_laws", "get_law", "search_regulations", "get_regulation"}:
                default_type = "regulation" if tool_name == "search_regulations" else "statute"
                _add_law(item, default_type)
    provider_calls = {"search_laws", "get_law", "search_regulations", "get_regulation", "search_judgments", "get_judgment"}
    if any(record.get("tool") in provider_calls for record in tool_results) and not (legal_evidence or judicial_evidence) and not issues:
        issues.append("Legal providers returned no verifiable legal evidence for this query.")
    return legal_evidence, judicial_evidence, list(dict.fromkeys(issues))


def execute_department_agent(
    state: State,
    department: str,
    agent_title: str,
    output_key: str,
    role_points: List[str],
    rules: List[str],
    preloaded_tool_results: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Generic runner for department specialist agents (finance, legal, operations, rd).

    Handles active department routing gating, case retrieval, tool binding,
    LLM invocation, structured output parsing, and evidence attachment.
    """
    dept_code = department.lower()
    active_depts = state.get("active_departments")
    if active_depts is not None and dept_code not in active_depts:
        return {output_key: None}

    logger.info("agent_started agent=%s", dept_code)
    messages = state.get("messages", []) or []
    try:
        messages, query = extract_messages_and_query(state)
        if not messages:
            return empty_agent_result(output_key, messages)

        logger.info("retrieval_started agent=%s", dept_code)
        cases, case_text, warnings = retrieve_case_context(
            query=query,
            domain=dept_code,
            k=5,
            as_of_date=state.get("as_of_date"),
            exclude_case_id=state.get("exclude_case_id"),
        )
        logger.info("retrieval_finished agent=%s cases=%d warnings=%s", dept_code, len(cases), warnings)

        agent_name = f"{dept_code}_agent"
        from app.tools.tool_registry import get_tool_objects_for_agent
        tools = get_tool_objects_for_agent(agent_name)

        prompt = build_json_prompt(
            agent_title=agent_title,
            role_points=role_points,
            rules=rules,
            query=query,
            case_text=case_text,
            tool_names=[t.name for t in tools],
        )

        logger.info("llm_started agent=%s", dept_code)
        tool_results: List[Dict[str, Any]] = []
        content, tools_used, final_message = run_llm_with_tools(
            get_llm(state.get("model")),
            prompt,
            tools,
            agent_name=agent_name,
            tool_results_out=tool_results,
        )
        if preloaded_tool_results:
            tool_results = [*preloaded_tool_results, *tool_results]
            tools_used = list(dict.fromkeys([
                *(record.get("tool") for record in preloaded_tool_results if record.get("tool")),
                *tools_used,
            ]))
        logger.info("llm_finished agent=%s tools_used=%s", dept_code, tools_used)

        parsed_output = parse_structured_output(content, preserve_legal_confidence=(dept_code == "legal"))
        parsed_output.update(
            build_case_evidence(
                cases,
                tools_used,
                reported_confidence=parsed_output.get("confidence"),
                query=query,
                department=dept_code,
            )
        )
        if dept_code == "legal":
            parsed_output.setdefault("historical_case_evidence", parsed_output.get("retrieved_cases", []))
            legal_evidence, judicial_evidence, provider_issues = _collect_legal_evidence(tool_results)
            if legal_evidence or judicial_evidence:
                # Evidence comes from MCP provider payloads, not from model-generated citations.
                parsed_output["legal_evidence"] = legal_evidence
                parsed_output["judicial_evidence"] = judicial_evidence
            else:
                parsed_output["legal_evidence"] = []
                parsed_output["judicial_evidence"] = []
            if provider_issues and not (legal_evidence or judicial_evidence):
                parsed_output["response"] = (
                    "I could not verify the applicable Indian legal sources because the authoritative provider "
                    "was unavailable or returned no evidence. No current-law conclusion can be provided from this lookup."
                )
                parsed_output["reasoning"] = "; ".join(provider_issues)
                parsed_output["confidence"] = 0.0
                parsed_output["warnings"] = ["legal_verification_unavailable", *provider_issues]
            elif judicial_evidence and not legal_evidence and any(
                item.get("authority") != "authoritative" for item in judicial_evidence
            ):
                caveat = "Statutory requirements were not verified from an authoritative legislation source."
                parsed_output["response"] = f"{parsed_output.get('response', '').strip()} {caveat}".strip()
                parsed_output["warnings"] = ["authoritative_statute_unavailable"]
        if warnings:
            parsed_output["warnings"] = list(dict.fromkeys([*parsed_output.get("warnings", []), *warnings]))
        logger.info("agent_finished agent=%s", dept_code)
        return {output_key: parsed_output, "messages": messages + [final_message]}
    except Exception as exc:
        logger.error("agent_failed agent=%s; marking unavailable: %s", dept_code, exc, exc_info=True)
        return {
            output_key: {
                "status": "unavailable",
                "response": f"{agent_title} agent is unavailable for this query.",
                "reasoning": f"Agent failure: {type(exc).__name__}: {str(exc)[:200]}",
                "confidence": 0.0,
                "warnings": [f"agent_failed:{type(exc).__name__}"],
                "num_cases_retrieved": 0,
                "tools_used": [],
            },
            "messages": messages,
        }
