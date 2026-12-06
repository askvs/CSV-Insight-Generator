import os
import sys

import pandas as pd
import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("GROQ_API_KEY", "test-key")

import server  # noqa: E402


def make_session(session_id="suggestions-test-session"):
    sess = server.get_session(session_id)
    df = pd.DataFrame(
        {
            "transaction_id": [f"TXN_{i}" for i in range(30)],
            "customer_segment": ["Enterprise", "SMB", "Consumer"] * 10,
            "product_category": ["Hardware", "Software", "Cloud"] * 10,
            "total_spend": [float(i * 10) for i in range(30)],
            "region": ["North America", "Europe", "Asia"] * 10,
        }
    )
    sess["dfs"] = {"sales": df}
    sess["df"] = df
    sess["dataset_names"] = ["sales"]
    sess["dataset_name"] = "sales"
    sess["profile"] = server.profile_datasets(sess["dfs"], {})
    sess["suggestions_cache"] = {}
    sess["suggestions_pending"] = None
    return sess


def post_suggestions(client, session_id="suggestions-test-session", dataset="sales"):
    return client.post(
        "/api/suggestions",
        json={"dataset": dataset},
        headers={"X-Session-ID": session_id},
    )


@pytest.fixture()
def client():
    make_session()
    return server.app.test_client()


def test_returns_llm_questions_with_icons_and_prompts(client, monkeypatch):
    def fake_generate(prompt):
        assert "total_spend" in prompt
        assert "customer_segment" in prompt
        return [
            "Which customer_segment drives the most total_spend?",
            "How has total_spend changed over time?",
        ]

    monkeypatch.setattr(server, "_generate_llm_questions", fake_generate)

    response = post_suggestions(client)
    assert response.status_code == 200
    payload = response.get_json()
    questions = payload["questions"]

    assert len(questions) == 2
    assert questions[0]["prompt"] == "Which customer_segment drives the most total_spend?"
    assert questions[0]["label"]
    assert questions[0]["icon"]
    assert payload["cached"] is False


def test_caches_questions_per_dataset_without_calling_model_twice(client, monkeypatch):
    calls = {"n": 0}

    def fake_generate(prompt):
        calls["n"] += 1
        return ["Which region has the highest total_spend?"]

    monkeypatch.setattr(server, "_generate_llm_questions", fake_generate)

    first = post_suggestions(client).get_json()
    second = post_suggestions(client).get_json()

    assert calls["n"] == 1
    assert second["cached"] is True
    assert second["questions"] == first["questions"]


def test_returns_empty_list_instead_of_error_when_model_fails(client, monkeypatch):
    def boom(prompt):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(server, "_generate_llm_questions", boom)

    response = post_suggestions(client)
    assert response.status_code == 200
    assert response.get_json()["questions"] == []


def test_parses_numbered_and_bulleted_model_output():
    raw = (
        "1. Which customer_segment drives the most total_spend?\n"
        "- How has total_spend evolved by region over time?\n"
        "\n"
        "2) Are there regions with unusually high total_spend?\n"
        '"What share of total_spend comes from the top product_category?"\n'
    )
    parsed = server._parse_suggestion_lines(raw)
    assert parsed == [
        "Which customer_segment drives the most total_spend?",
        "How has total_spend evolved by region over time?",
        "Are there regions with unusually high total_spend?",
        "What share of total_spend comes from the top product_category?",
    ]
