"""Regression tests for graph state, synthesis, and evidence propagation."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

backend_root = Path(__file__).resolve().parents[1]
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))


SYNTHESIS = """Key Insights:\n- Evidence supports review.\n\nConflicts:\nNone detected\n\nRisk Foresight:\n- Review limitations.\n\nRecommended Strategic Plan & Action Roadmap:\n- Request expert review.\n\nFinal Decision:\nProceed to human review."""


class FakeLLM:
    def __init__(self, content=SYNTHESIS):
        self.content = content
        self.prompts = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        return AIMessage(content=self.content)


def _install_graph(monkeypatch, active_departments, outputs, *, chat_output="Chat reply"):
    import app.agents.master_agent as master
    import app.reasoning.aggregator as aggregator

    def router(_state):
        return {"route": "pipeline", "active_departments": active_departments}

    monkeypatch.setattr(master, "classify_intent", router)
    for name, output_key in (
        ("finance_agent", "finance_output"),
        ("legal_agent", "legal_output"),
        ("operations_agent", "operations_output"),
        ("rd_agent", "rd_output"),
    ):
        department = {"finance_agent": "finance", "legal_agent": "legal",
                      "operations_agent": "operations", "rd_agent": "rd"}[name]

        def node(state, *, key=output_key, dept=department):
            if active_departments is not None and dept not in active_departments:
                return {key: None}
            return {key: outputs.get(dept)}

        monkeypatch.setattr(master, name, node)

    chat_called = []

    def chat(_state):
        chat_called.append(True)
        return {"final_output": chat_output}

    monkeypatch.setattr(master, "chat_agent", chat)
    llm = FakeLLM()
    monkeypatch.setattr(aggregator, "get_llm", lambda _model=None: llm)
    monkeypatch.setattr(master, "graph", master.build_graph())
    return master, llm, chat_called


def test_decision_workflow_returns_aggregator_synthesis_and_api_evidence(monkeypatch):
    from app.api import routes

    cases = [{"case_id": "FIN-1", "similarity": 0.82, "outcome": "success"}]
    outputs = {
        "finance": {"response": "Finance assessment", "confidence": 0.7,
                    "retrieved_cases": cases},
        "legal": {"response": "Legal assessment", "confidence": 0.8,
                  "retrieved_cases": [{"case_id": "LEG-1", "similarity": 0.91}]},
    }
    master, llm, _ = _install_graph(monkeypatch, ["finance", "legal"], outputs)
    monkeypatch.setattr(routes, "run_graph", master.run_graph)

    response = routes.query_system(routes.QueryRequest(
        query="Should we expand while preserving regulatory compliance?",
        thread_id="runtime-state-integration-test",
    ))

    assert response["final_decision"]["decision"] == "Proceed to human review."
    assert set(response["retrieved_cases"]) == {"Finance", "Legal"}
    assert response["retrieved_cases"]["Finance"][0]["department"] == "Finance"
    assert response["retrieved_cases"]["Finance"][0]["similarity"] == 0.82
    assert "Should we expand while preserving regulatory compliance?" in llm.prompts[0]
    assert "Finance assessment" in llm.prompts[0]
    assert "Legal assessment" in llm.prompts[0]


def test_aggregator_deduplicates_cases_per_department_and_preserves_metadata(monkeypatch):
    import app.reasoning.aggregator as aggregator

    llm = FakeLLM()
    monkeypatch.setattr(aggregator, "get_llm", lambda _model=None: llm)
    duplicate_a = {"case_id": "CASE-1", "similarity": 0.7, "outcome_label": "success"}
    duplicate_b = {"case_id": "CASE-1", "similarity": 0.7, "outcome_label": "success"}
    result = aggregator.aggregator_agent({
        "problem_statement": "Original scenario text",
        "finance_output": {"retrieved_cases": [duplicate_a, duplicate_b]},
        "legal_output": {"status": "unavailable", "retrieved_cases": None},
        "operations_output": None,
        "rd_output": {"retrieved_cases": []},
    })

    assert result["final_output"] == SYNTHESIS
    assert "final_decision" not in result
    assert result["retrieved_cases"] == {
        "Finance": [{"case_id": "CASE-1", "similarity": 0.7,
                     "outcome_label": "success", "department": "Finance"}]
    }
    assert "Original scenario text" in llm.prompts[0]


def test_unselected_departments_return_early_without_retrieval(monkeypatch):
    import app.agents.common as common
    from app.agents.finance_agent import finance_agent
    from app.agents.legal_agent import legal_agent

    def retrieval_must_not_run(**_kwargs):
        pytest.fail("An unselected department attempted retrieval")

    monkeypatch.setattr(common, "retrieve_case_context", retrieval_must_not_run)
    state = {"active_departments": ["finance"], "messages": []}
    finance_agent({**state, "active_departments": ["legal"]})
    assert legal_agent(state)["legal_output"] is None


def test_failed_agent_is_passed_as_unavailable_and_other_evidence_survives(monkeypatch):
    import app.reasoning.aggregator as aggregator

    llm = FakeLLM()
    monkeypatch.setattr(aggregator, "get_llm", lambda _model=None: llm)
    result = aggregator.aggregator_agent({
        "problem_statement": "Query",
        "finance_output": {"response": "available", "retrieved_cases": [
            {"case_id": "FIN-2", "outcome": "failure"}
        ]},
        "legal_output": {"status": "unavailable", "response": "Legal unavailable",
                         "warnings": ["agent_failed:TimeoutError"]},
    })

    assert "Legal unavailable" in llm.prompts[0]
    assert "FIN-2" in llm.prompts[0]
    assert result["retrieved_cases"]["Finance"][0]["case_id"] == "FIN-2"


def test_workflow_keeps_successful_department_when_another_is_unavailable(monkeypatch):
    outputs = {
        "finance": {"response": "Grounded finance analysis", "retrieved_cases": [
            {"case_id": "FIN-3", "outcome_label": "success"}
        ]},
        "legal": {"status": "unavailable", "response": "Legal agent is unavailable."},
    }
    master, llm, _ = _install_graph(monkeypatch, ["finance", "legal"], outputs)
    answer, evidence = master.run_graph(
        "Decision query", thread_id="department-failure-isolation-test"
    )

    assert answer == SYNTHESIS
    assert "Grounded finance analysis" in llm.prompts[0]
    assert "Legal agent is unavailable." in llm.prompts[0]
    assert evidence["Finance"][0]["case_id"] == "FIN-3"


def test_empty_retrieval_is_safe_and_does_not_fabricate_cases(monkeypatch):
    import app.reasoning.aggregator as aggregator

    monkeypatch.setattr(aggregator, "get_llm", lambda _model=None: FakeLLM())
    result = aggregator.aggregator_agent({
        "problem_statement": "Query",
        "finance_output": {"retrieved_cases": []},
        "legal_output": None,
        "operations_output": {"retrieved_cases": None},
        "rd_output": {"status": "unavailable"},
    })
    assert result["retrieved_cases"] == {}


def test_chat_branch_does_not_call_decision_aggregator(monkeypatch):
    import app.agents.master_agent as master

    def router(_state):
        return {"route": "chat", "active_departments": None}

    def forbidden_aggregator(_state):
        pytest.fail("Chat branch invoked the decision aggregator")

    monkeypatch.setattr(master, "classify_intent", router)
    monkeypatch.setattr(master, "finance_agent", lambda _state: pytest.fail("finance ran"))
    monkeypatch.setattr(master, "legal_agent", lambda _state: pytest.fail("legal ran"))
    monkeypatch.setattr(master, "operations_agent", lambda _state: pytest.fail("operations ran"))
    monkeypatch.setattr(master, "rd_agent", lambda _state: pytest.fail("rd ran"))
    monkeypatch.setattr(master, "aggregator_agent", forbidden_aggregator)
    monkeypatch.setattr(master, "chat_agent", lambda _state: {"final_output": "Hello there."})
    monkeypatch.setattr(master, "graph", master.build_graph())

    answer, evidence = master.run_graph("Hi", thread_id="chat-regression-test")
    assert answer == "Hello there."
    assert evidence == {}


def test_missing_final_output_is_not_silently_replaced(monkeypatch):
    import app.agents.master_agent as master

    class MissingOutputGraph:
        def invoke(self, _state, config):
            return {"route": "pipeline", "retrieved_cases": {}, "config": config}

    monkeypatch.setattr(master, "graph", MissingOutputGraph())
    with pytest.raises(RuntimeError, match="without producing a final_output"):
        master.run_graph("A decision query", thread_id="missing-output-test")
