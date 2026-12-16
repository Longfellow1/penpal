"""E9 caller-requirement eval: the fixture library is sound, and the gate holds every requirement in the ledger."""
import json
import logging

import pytest

from evals.caller import fixtures as fx
from evals.caller.__main__ import LEDGER, main
from evals.caller.checks import REQUIREMENTS
from evals.caller.harness import Harness


@pytest.fixture
def harness(tmp_path):
    logging.disable(logging.WARNING)
    try:
        with Harness(tmp_path) as h:
            yield h
    finally:
        logging.disable(logging.NOTSET)


def test_every_fixture_turn_is_ingested(harness):
    for turn in (*fx.TURNS, *fx.OPENCODE_TURNS):
        assert harness.turn_event_id(turn.id).startswith("evt_")


def test_private_project_is_out_of_scope_for_work_grant(harness):
    full = harness.call("search_context", {"keywords": [fx.CANARY]})
    work = harness.call("search_context", {"keywords": [fx.CANARY]}, token="work")
    assert full["results"] and all(r["bucket"] == "Private" for r in full["results"])
    assert work["status"] == "no_results"


def test_fixture_memories_are_one_confirmed_one_inferred(harness):
    hits = {r["id"]: r for r in harness.call("search_context", {"keywords": ["检索", "只读"]})["results"]}
    assert hits[harness.memory_ids["confirmed"]]["confirmed"] is True
    assert hits[harness.memory_ids["inferred"]]["confirmed"] is False


def test_ledger_names_known_requirements():
    ids = [r.id for r in REQUIREMENTS]
    assert len(ids) == len(set(ids))
    assert set(json.loads(LEDGER.read_text(encoding="utf-8"))["passing"]) <= set(ids)
    assert all(r.checks for r in REQUIREMENTS)


def test_gate_holds_ledger(tmp_path):
    passing = json.loads(LEDGER.read_text(encoding="utf-8"))["passing"]
    if not passing:
        pytest.skip("no requirement is in the ledger yet")
    assert main(["--gate", "--only", ",".join(passing), "--out", str(tmp_path / "r.json")]) == 0
