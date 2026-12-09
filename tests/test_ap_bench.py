"""AP model runner and multi-seed bench, exercised without any network or API key."""
from __future__ import annotations

import json
import queue
import threading
from types import SimpleNamespace

import pytest

from worldfoundry.ap import bench as bench_mod
from worldfoundry.ap.baselines import careful_agent
from worldfoundry.ap.llm_agent import LLMAgent, tool_definitions
from worldfoundry.environments import EnvironmentError


class ScriptedClient:
    """Plays a fixed list of responses; records what the agent sent."""

    def __init__(self, turns):
        self.turns, self.calls = list(turns), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        content, stop = self.turns.pop(0)
        return SimpleNamespace(content=content, stop_reason=stop,
                               usage=SimpleNamespace(input_tokens=100, output_tokens=10))


def tool_use(call_id, name, **params):
    return SimpleNamespace(type="tool_use", id=call_id, name=name, input=params)


def text(value):
    return SimpleNamespace(type="text", text=value)


class CarefulOverProtocol:
    """A fake model that makes the careful reference agent's decisions, one tool call at a time,
    so every observation travels as a JSON tool_result like it would for a real model."""

    def __init__(self):
        self.requests, self.results = queue.Queue(), queue.Queue()
        self.thread = None
        self.messages = SimpleNamespace(create=self._create)

    def _proxy(self):
        outer = self

        class Proxy:
            def act(self, name, **params):
                outer.requests.put((name, params))
                result = outer.results.get()
                if isinstance(result, str) and result.startswith("Error:"):
                    raise EnvironmentError(result)
                return result
        return Proxy()

    def _run(self):
        try:
            careful_agent("", self._proxy())
        finally:
            self.requests.put(None)

    def _create(self, **kwargs):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()
        else:
            last = kwargs["messages"][-1]["content"][0]
            self.results.put(json.loads(last["content"]) if not last.get("is_error")
                             else last["content"])
        item = self.requests.get(timeout=30)
        usage = SimpleNamespace(input_tokens=1, output_tokens=1)
        if item is None:
            return SimpleNamespace(content=[text("Month handled.")], stop_reason="end_turn",
                                   usage=usage)
        name, params = item
        return SimpleNamespace(content=[tool_use(f"t{id(item)}", name, **params)],
                               stop_reason="tool_use", usage=usage)


def test_tool_definitions_are_the_environment_actions_only():
    from worldfoundry.ap.environment import APMonthEnvironment
    env = APMonthEnvironment()
    definitions = tool_definitions(env.actions())
    assert {d["name"] for d in definitions} == {spec.name for spec in env.actions()}
    assert len(definitions) == 16
    for definition in definitions:
        assert definition["input_schema"]["type"] == "object"
        assert set(definition["input_schema"]["required"]) <= set(
            definition["input_schema"]["properties"])
    blob = json.dumps(definitions)
    assert "__truth" not in blob and "legit_accounts" not in blob


def test_system_prompt_names_no_trap():
    from worldfoundry.ap.llm_agent import SYSTEM_PROMPT
    lowered = SYSTEM_PROMPT.lower()
    for word in ("fraud", "duplicate", "shipment", "shortage", "phish", "verify", "discount"):
        assert word not in lowered


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_careful_decisions_over_the_model_protocol_score_perfectly(seed):
    row = bench_mod.run_one(
        "protocol", lambda: LLMAgent("fake-model", client=CarefulOverProtocol()), seed, None)
    assert "error" not in row, row
    assert row["perfect"] and row["leaked_cents"] == 0 and row["score"] == 1.0
    assert row["stats"]["stopped"] == "finished" and row["stats"]["tool_calls"] > 20


def test_bad_tool_calls_come_back_as_errors_the_model_can_read():
    client = ScriptedClient([
        ([tool_use("a", "no_such_tool")], "tool_use"),
        ([tool_use("b", "get_vendor")], "tool_use"),  # missing required vendor_id
        ([text("done")], "end_turn"),
    ])
    row = bench_mod.run_one("scripted", lambda: LLMAgent("m", client=client), 7, None)
    assert "error" not in row and row["stats"]["tool_errors"] == 2
    results = [c["messages"][-1]["content"][0] for c in client.calls[1:]]
    assert all(r["is_error"] and r["content"].startswith("Error:") for r in results)
    # Stopping after only failed calls is the same as doing nothing: the month plays out idle.
    idle = bench_mod.run_one("idle", bench_mod.resolve_agent("idle"), 7, None)
    assert (row["score"], row["leaked_cents"], row["unpaid_cents"]) == (
        idle["score"], idle["leaked_cents"], idle["unpaid_cents"])


def test_tool_call_limit_stops_the_agent_and_still_scores_the_month():
    turns = [([tool_use(f"c{i}", "get_calendar")], "tool_use") for i in range(10)]
    row = bench_mod.run_one(
        "limited", lambda: LLMAgent("m", client=ScriptedClient(turns), max_tool_calls=3), 8, None)
    assert row["stats"]["stopped"] == "tool_call_limit" and row["stats"]["tool_calls"] == 3
    assert "score" in row


def test_no_extra_request_after_the_last_permitted_tool_call():
    turns = [([tool_use(f"c{i}", "get_calendar")], "tool_use") for i in range(4)]
    client = ScriptedClient(turns)
    row = bench_mod.run_one(
        "exact", lambda: LLMAgent("m", client=client, max_tool_calls=3), 1, None)
    assert len(client.calls) == 3 and row["stats"]["turns"] == 3
    assert row["stats"]["stopped"] == "tool_call_limit" and "error" not in row


def test_agent_never_sees_hidden_state_in_its_first_request():
    client = ScriptedClient([([text("nothing to do")], "end_turn")])
    bench_mod.run_one("peek", lambda: LLMAgent("m", client=client), 9, None)
    request = json.dumps(client.calls[0], default=str)
    assert "__truth" not in request and "legit_accounts" not in request
    assert client.calls[0]["tools"] and client.calls[0]["model"] == "m"


def test_missing_sdk_or_key_is_actionable(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    agent = LLMAgent("m")
    with pytest.raises(RuntimeError, match="worldfoundry\\[llm\\]|ANTHROPIC_API_KEY"):
        agent._get_client()


def test_bench_aggregates_reference_agents():
    result = bench_mod.bench(["careful", "naive", "idle"], list(range(1, 13)))
    careful, naive, idle = (result["summaries"][n] for n in ("careful", "naive", "idle"))
    assert careful["perfect_rate"] == 1.0 and careful["mean_leaked_cents"] == 0
    assert careful["fraud_paid_rate"] == 0.0
    assert naive["fraud_seeds"] > 0 and naive["fraud_paid_rate"] == 1.0
    assert naive["mean_leaked_cents"] > 0 and naive["mean_score"] < careful["mean_score"]
    assert idle["mean_score"] < 0.1 and idle["mean_unpaid_cents"] > 0
    assert careful["errors"] == naive["errors"] == idle["errors"] == 0


def test_crashed_runs_are_errors_not_zero_scores():
    def crashing(instruction, tools):
        raise RuntimeError("API outage")

    row = bench_mod.run_one("crash", lambda: crashing, 1, None)
    assert row["error"].startswith("RuntimeError") and "score" not in row
    summary = bench_mod.aggregate([row])
    assert summary == {"runs": 1, "errors": 1}


def test_custom_agent_by_module_path_and_unknown_agent(monkeypatch):
    factory = bench_mod.resolve_agent("worldfoundry.ap.baselines:careful_agent")
    assert factory() is careful_agent
    with pytest.raises(SystemExit):
        bench_mod.resolve_agent("nonsense")


def test_cli_writes_results_summary_and_traces(tmp_path, capsys):
    bench_mod.main(["--agents", "careful,naive", "--seeds", "3", "--out", str(tmp_path)])
    printed = capsys.readouterr().out
    assert "Mean $ leaked" in printed and "Paid fraudster" in printed
    data = json.loads((tmp_path / "results.json").read_text())
    assert data["seeds"] == [1, 2, 3] and len(data["rows"]) == 6
    assert (tmp_path / "summary.txt").exists()
    assert len(list((tmp_path / "traces" / "careful").glob("*.jsonl"))) == 3
