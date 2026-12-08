"""Tests for pipeline/naming.py — Gemini and the database are mocked."""

from __future__ import annotations

import json

import pytest

from pipeline import naming


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, headers=None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._payload


class FakeClient:
    """Returns queued responses and records the requests made."""

    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self) -> None:
        pass


def gemini_payload(name: str = "Crystal Structure Prediction", description: str = "Predicting crystals with ML."):
    return {
        "candidates": [
            {"content": {"parts": [{"text": json.dumps({"name": name, "description": description})}]}}
        ]
    }


# --- Pure helpers ----------------------------------------------------------


def test_keywords_hash_is_order_and_case_insensitive() -> None:
    assert naming.keywords_hash(["A", "b"]) == naming.keywords_hash(["b", "a"])
    assert naming.keywords_hash(["a"]) != naming.keywords_hash(["a", "b"])


def test_keyword_overlap_jaccard() -> None:
    assert naming.keyword_overlap(["a", "b"], ["b", "a"]) == 1.0
    assert naming.keyword_overlap(["a", "b"], ["b", "c"]) == pytest.approx(1 / 3)
    assert naming.keyword_overlap(["a"], ["b"]) == 0.0


def test_topic_keywords_falls_back_to_legacy_name() -> None:
    topic = {"name": "ehr, icu, medication, sepsis", "keywords": None}
    assert naming.topic_keywords(topic) == ["ehr", "icu", "medication", "sepsis"]


def test_build_prompt_includes_the_name_to_avoid() -> None:
    prompt = naming.build_prompt(["crystal"], ["A title"], avoid_name="Taken Name")
    assert '"Taken Name" is already taken' in prompt


def test_build_prompt_includes_context_and_sibling_rule() -> None:
    prompt = naming.build_prompt(
        ["crystal", "protein"], ["A title", "B title"], "Materials Science"
    )
    assert "crystal, protein" in prompt
    assert "- A title" in prompt
    assert "Materials Science" in prompt
    assert "distinct from its siblings" in prompt
    assert "mixed bag" in prompt
    assert '"name"' in prompt


def test_parse_name_response_reads_json() -> None:
    text = '{"name": "Crystal Structure Prediction", "description": "Predicting crystals."}'
    assert naming.parse_name_response(text) == (
        "Crystal Structure Prediction",
        "Predicting crystals.",
    )


def test_parse_name_response_tolerates_code_fences_and_prose() -> None:
    text = 'Here you go:\n```json\n{"name": "Agent Safety", "description": "LLM agent risks."}\n```'
    assert naming.parse_name_response(text) == ("Agent Safety", "LLM agent risks.")


@pytest.mark.parametrize(
    "text",
    [
        "no json here",
        '{"name": "only a name"}',
        '{"description": "only a description"}',
        '{"name": "", "description": "x"}',
        "[1, 2, 3]",
    ],
)
def test_parse_name_response_rejects_invalid_payloads(text: str) -> None:
    with pytest.raises(ValueError):
        naming.parse_name_response(text)


# --- Cache decisions -------------------------------------------------------


def test_needs_naming_without_llm_name() -> None:
    topic = {"name": "a, b", "name_source": "keywords", "keywords": ["a", "b"]}
    assert naming.needs_naming(topic, ["a", "b"]) is True


def test_needs_naming_skips_unchanged_keywords() -> None:
    keywords = ["crystal", "protein", "molecules"]
    topic = {
        "name_source": "llm",
        "keywords": keywords,
        "keywords_hash": naming.keywords_hash(keywords),
    }
    assert naming.needs_naming(topic, keywords) is False


def test_needs_naming_skips_small_keyword_drift() -> None:
    old = ["crystal", "protein", "molecules", "interatomic"]
    new = ["crystal", "protein", "molecules", "lattice"]  # overlap 3/5 = 0.6
    topic = {
        "name_source": "llm",
        "keywords": old,
        "keywords_hash": naming.keywords_hash(old),
    }
    assert naming.needs_naming(topic, new) is False


def test_needs_naming_true_when_keywords_change_a_lot() -> None:
    old = ["crystal", "protein", "molecules"]
    new = ["agents", "tool", "sandbox"]
    topic = {
        "name_source": "llm",
        "keywords": old,
        "keywords_hash": naming.keywords_hash(old),
    }
    assert naming.needs_naming(topic, new) is True


# --- plan_names ------------------------------------------------------------


def make_topic(**overrides):
    topic = {
        "id": 1,
        "name": "crystal, protein",
        "keywords": ["crystal", "protein"],
        "keywords_hash": None,
        "name_source": "keywords",
        "parent_topic_id": None,
        "parent_name": None,
        "sample_titles": ["Paper one"],
    }
    topic.update(overrides)
    return topic


def test_plan_names_calls_only_uncached_topics() -> None:
    keywords = ["crystal", "protein"]
    cached = make_topic(
        id=2,
        name_source="llm",
        keywords=keywords,
        keywords_hash=naming.keywords_hash(keywords),
    )
    calls: list[int] = []

    def namer(topic, terms):
        calls.append(topic["id"])
        return "Crystal Structure Prediction", "Predicting crystals."

    plan = naming.plan_names([make_topic(), cached], namer, delay=0)
    assert calls == [1]
    assert plan.called == 1
    assert plan.skipped_cached == 1
    names = {u["id"]: u.get("name") for u in plan.updates}
    assert names[1] == "Crystal Structure Prediction"
    assert 2 not in names  # cached topics write nothing


def test_plan_names_persists_updates_incrementally() -> None:
    seen: list[int] = []
    naming.plan_names(
        [make_topic(id=1), make_topic(id=2)],
        lambda t, k: ("Name", "Sentence."),
        delay=0,
        on_update=lambda update: seen.append(update["id"]),
    )
    assert seen == [1, 2]


def test_plan_names_falls_back_when_the_call_fails() -> None:
    def namer(topic, terms):
        raise RuntimeError("Gemini returned HTTP 500")

    plan = naming.plan_names([make_topic()], namer, delay=0)
    assert plan.called == 0
    assert len(plan.failures) == 1
    update = plan.updates[0]
    assert "name" not in update          # keyword label kept
    assert update["keywords"] == ["crystal", "protein"]


def test_plan_names_falls_back_on_invalid_json_from_namer() -> None:
    def namer(topic, terms):
        return naming.parse_name_response("not json")

    plan = naming.plan_names([make_topic()], namer, delay=0)
    assert plan.called == 0
    assert plan.failures[0][0] == 1


def test_plan_names_skip_llm_makes_no_calls() -> None:
    def namer(topic, terms):  # pragma: no cover - must not run
        raise AssertionError("no LLM calls with --skip-llm")

    plan = naming.plan_names([make_topic()], namer, skip_llm=True, delay=0)
    assert plan.called == 0
    assert plan.updates[0]["keywords"] == ["crystal", "protein"]
    assert "name" not in plan.updates[0]


def test_plan_names_keeps_llm_name_on_small_drift() -> None:
    old = ["crystal", "protein", "molecules", "interatomic"]
    topic = make_topic(
        name_source="llm",
        keywords=old,
        keywords_hash=naming.keywords_hash(old),
    )
    # Overlap 3/5 = 0.6: refresh the stored keywords, keep the name.
    topic["keywords"] = ["crystal", "protein", "molecules", "lattice"]
    plan = naming.plan_names([topic], lambda t, k: ("X", "Y"), delay=0)
    assert plan.called == 0
    assert "name" not in plan.updates[0]
    assert plan.updates[0]["keywords_hash"] == naming.keywords_hash(topic["keywords"])


# --- Unique names ----------------------------------------------------------


def test_normalise_name_ignores_case_and_spacing() -> None:
    assert naming.normalise_name("  Medical   Imaging ") == "medical imaging"


def test_duplicate_llm_names_groups_only_llm_named_topics() -> None:
    topics = [
        make_topic(id=1, name="Same Name", name_source="llm"),
        make_topic(id=2, name="Same  name", name_source="llm"),
        make_topic(id=3, name="Unique", name_source="llm"),
        make_topic(id=4, name="Same Name", name_source="keywords"),
    ]
    groups = naming.duplicate_llm_names(topics)
    assert len(groups) == 1
    assert groups[0][0] == "Same Name"
    assert [topic["id"] for topic in groups[0][1]] == [1, 2]


def test_needs_naming_honours_force_rename() -> None:
    topic = make_topic(
        name_source="llm",
        keywords=["crystal"],
        keywords_hash=naming.keywords_hash(["crystal"]),
        force_naming=True,
    )
    assert naming.needs_naming(topic, ["crystal"]) is True


def test_disambiguate_prefers_a_keyword_suffix() -> None:
    topic = make_topic(keywords=["segmentation", "mri"])
    name = naming.disambiguate("Medical Imaging", topic, {"medical imaging"})
    assert name == "Medical Imaging (segmentation)"


def test_disambiguate_falls_back_to_numbers() -> None:
    topic = make_topic(keywords=[], name="")
    taken = {"medical imaging", "medical imaging (2)"}
    assert naming.disambiguate("Medical Imaging", topic, taken) == "Medical Imaging (3)"


def test_plan_names_rerrequests_a_duplicate_with_context() -> None:
    seen: list[str | None] = []

    def namer(topic, terms):
        seen.append(topic.get("avoid_name"))
        if topic.get("avoid_name"):
            return "Crystal Lattice Design", "Designing crystal lattices."
        return "Crystal Structure Prediction", "Predicting crystals."

    plan = naming.plan_names(
        [make_topic()], namer, delay=0,
        taken_names=["Crystal Structure Prediction"],
    )
    assert seen == [None, "Crystal Structure Prediction"]
    assert plan.duplicate_retries == 1
    assert plan.updates[0]["name"] == "Crystal Lattice Design"


def test_plan_names_disambiguates_when_the_retry_also_clashes() -> None:
    plan = naming.plan_names(
        [make_topic()], lambda t, k: ("Same Name", "Sentence."), delay=0,
        taken_names=["Same Name"],
    )
    assert plan.updates[0]["name"] == "Same Name (crystal)"
    assert plan.disambiguated == 1


def test_plan_names_keeps_names_unique_across_topics() -> None:
    topics = [make_topic(id=1), make_topic(id=2, keywords=["protein"])]
    plan = naming.plan_names(topics, lambda t, k: ("Same Name", "Sentence."), delay=0)
    names = [update["name"] for update in plan.updates if "name" in update]
    assert names[0] == "Same Name"
    assert names[1] != "Same Name"
    assert len(set(naming.normalise_name(n) for n in names)) == 2


# --- call_gemini -----------------------------------------------------------


def test_call_gemini_sends_key_in_header_and_parses() -> None:
    client = FakeClient([FakeResponse(200, gemini_payload())])
    name, description = naming.call_gemini(
        ["crystal"], ["A title"], None, api_key="secret-key", client=client
    )
    assert name == "Crystal Structure Prediction"
    assert description == "Predicting crystals with ML."
    request = client.calls[0]
    assert request["headers"]["x-goog-api-key"] == "secret-key"
    assert "secret-key" not in request["url"]
    assert request["json"]["generationConfig"]["responseMimeType"] == "application/json"


def test_call_gemini_retries_on_429_with_backoff() -> None:
    client = FakeClient(
        [
            FakeResponse(429, headers={"retry-after": "7"}),
            FakeResponse(200, gemini_payload()),
        ]
    )
    waits: list[float] = []
    name, _ = naming.call_gemini(
        ["crystal"], [], None,
        api_key="k", client=client, sleep=waits.append,
    )
    assert name == "Crystal Structure Prediction"
    assert waits == [7.0]
    assert len(client.calls) == 2


def test_call_gemini_raises_after_exhausting_retries() -> None:
    client = FakeClient([FakeResponse(429) for _ in range(naming.MAX_ATTEMPTS)])
    with pytest.raises(RuntimeError, match="HTTP 429"):
        naming.call_gemini(
            ["crystal"], [], None, api_key="k", client=client, sleep=lambda _: None
        )


def test_call_gemini_stops_on_daily_quota() -> None:
    response = FakeResponse(429)
    response.text = (
        '{"error":{"message":"Quota exceeded ... requests per day limit '
        'exceeded on Free Tier."}}'
    )
    client = FakeClient([response])
    with pytest.raises(naming.QuotaExhausted):
        naming.call_gemini(
            ["crystal"], [], None, api_key="k", client=client,
            sleep=lambda _: None,
        )
    assert len(client.calls) == 1  # no retry storm


def test_plan_names_stops_calling_after_quota_exhaustion() -> None:
    calls: list[int] = []

    def namer(topic, terms):
        calls.append(topic["id"])
        raise naming.QuotaExhausted("Gemini free-tier daily quota exhausted")

    plan = naming.plan_names(
        [make_topic(id=1), make_topic(id=2), make_topic(id=3)], namer, delay=0
    )
    assert calls == [1]          # stops after the first quota error
    assert plan.quota_exhausted is True
    assert plan.processed == 1
    assert "name" not in plan.updates[0]


def test_call_gemini_rejects_non_200() -> None:
    client = FakeClient([FakeResponse(403)])
    with pytest.raises(RuntimeError, match="HTTP 403"):
        naming.call_gemini(["crystal"], [], None, api_key="k", client=client)


# --- Sibling check ---------------------------------------------------------


def test_near_identical_pairs_only_compares_siblings() -> None:
    topics = [
        {"id": 1, "name": "General LLM Evaluation", "parent_topic_id": 9},
        {"id": 2, "name": "General LLM Evaluations", "parent_topic_id": 9},
        {"id": 3, "name": "General LLM Evaluation", "parent_topic_id": None},
    ]
    pairs = naming.near_identical_pairs(topics)
    assert len(pairs) == 1
    assert pairs[0][0] == "General LLM Evaluation"
    assert pairs[0][1] == "General LLM Evaluations"


def test_near_identical_pairs_ignores_unrelated_names() -> None:
    topics = [
        {"id": 1, "name": "Crystal Structure Prediction", "parent_topic_id": None},
        {"id": 2, "name": "LLM Agent Safety", "parent_topic_id": None},
    ]
    assert naming.near_identical_pairs(topics) == []
