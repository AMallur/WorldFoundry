"""Calibration harness, exercised offline with scripted agents."""
import itertools
import json
import math
import threading

import pytest

from worldfoundry.ap import calibrate as cal
from worldfoundry.ap.baselines import careful_agent, idle_agent


def alternating():
    """A stand-in for a stochastic model: every other rollout does the job."""
    counter, lock = itertools.count(), threading.Lock()

    def factory():
        with lock:
            turn = next(counter)
        return careful_agent if turn % 2 == 0 else idle_agent
    return factory


def test_pass_at_k_matches_the_unbiased_estimator():
    assert cal.pass_at_k(8, 2, 1) == pytest.approx(0.25)
    assert cal.pass_at_k(8, 0, 4) == 0.0 and cal.pass_at_k(8, 8, 4) == 1.0
    assert cal.pass_at_k(8, 2, 7) == 1.0  # fewer failures than draws: some draw must pass
    assert cal.pass_at_k(4, 1, 2) == pytest.approx(1 - math.comb(3, 2) / math.comb(4, 2))
    assert math.isnan(cal.pass_at_k(3, 1, 4))


def test_wilson_interval_is_sane():
    assert cal.wilson(0, 0) == (0.0, 1.0)
    low, high = cal.wilson(4, 8)
    assert low < 0.5 < high and 0 <= low and high <= 1
    assert cal.wilson(8, 8)[1] == 1.0 and cal.wilson(0, 8)[0] == 0.0


@pytest.mark.parametrize("rate,expected", [(0.0, "too_hard"), (0.19, "too_hard"),
                                           (0.2, "calibrated"), (0.8, "calibrated"),
                                           (0.81, "too_easy"), (1.0, "too_easy")])
def test_band_edges(rate, expected):
    assert cal.band_of(rate, (0.2, 0.8)) == expected


def test_calibrate_bands_sellability_and_shortcuts(tmp_path):
    seeds = [1, 2, 3, 4, 5, 6]
    result = cal.calibrate({"coin": alternating(), "careful": lambda: careful_agent,
                            "idle": lambda: idle_agent}, seeds, rollouts=4, workers=1,
                           out=tmp_path)
    assert result["broken_seeds"] == []  # the careful reference solves every month
    rows = {e["seed"]: e for e in result["seed_rows"]}
    for entry in rows.values():
        coin = entry["agents"]["coin"]
        assert coin["rollouts"] == 4 and coin["passes"] == 2 and coin["pass_rate"] == 0.5
        assert coin["band"] == "calibrated" and coin["pass_at_k"]["1"] == 0.5
        assert coin["pass_at_k"]["4"] == 1.0
        assert entry["agents"]["careful"]["band"] == "too_easy"
        assert entry["agents"]["careful"]["rollouts"] == 1  # deterministic: run once
        assert entry["agents"]["idle"]["band"] == "too_hard"
        assert coin["sellable"] == (not entry["shortcuts_passing"])
    assert any(e["shortcuts_passing"] for e in rows.values())  # never_bank passes all-fraud months
    assert result["summaries"]["coin"]["sellable_seeds"] == [
        s for s, e in rows.items() if not e["shortcuts_passing"]]
    assert result["summaries"]["careful"]["sellable_seeds"] == []
    saved = json.loads((tmp_path / "calibration.json").read_text())
    assert saved["scenario_version"] == result["scenario_version"]
    assert "sellable months" in (tmp_path / "summary.txt").read_text()


def test_broken_reference_means_nothing_is_sellable():
    result = cal.calibrate({"coin": alternating()}, [1, 2], rollouts=2, reference="idle",
                           shortcuts=False)
    assert result["broken_seeds"] == [1, 2]
    assert result["summaries"]["coin"]["sellable_seeds"] == []


def test_crashed_rollouts_are_errors_not_failures():
    def crashing():
        def agent(instruction, tools):
            raise RuntimeError("API outage")
        return agent
    result = cal.calibrate({"flaky": crashing}, [1], rollouts=3, shortcuts=False)
    cell = result["seed_rows"][0]["agents"]["flaky"]
    assert cell["rollouts"] == 0 and cell["errors"] == 3 and cell["band"] == "error"
    assert cell["pass_rate"] is None and not cell["sellable"]


def test_export_pack_writes_a_card_per_sellable_month(tmp_path):
    result = cal.calibrate({"coin": alternating()}, [1, 2, 3, 4], rollouts=4, workers=1)
    count = cal.export_pack(result, "coin", tmp_path)
    cards = [json.loads(line) for line in (tmp_path / "tasks.jsonl").read_text().splitlines()]
    assert count == len(cards) == len(result["summaries"]["coin"]["sellable_seeds"]) > 0
    card = cards[0]
    assert card["task_id"].startswith("ap-month/v2/seed-")
    assert card["reference_solver"]["passes"] is True and card["shortcut_audit"]["any_pass"] is False
    assert card["calibration"]["rollouts"] == 4 and card["synthetic"] is True
    assert {t["name"] for t in card["tools"]} >= {"read_inbox", "schedule_payment", "wait"}
    assert "__truth" not in json.dumps(card)
    assert cal.export_pack(result, "missing-agent", tmp_path / "none") == 0


def test_cli_runs_reference_agents_end_to_end(tmp_path, capsys):
    cal.main(["--agents", "careful", "--seeds", "3", "--workers", "2", "--out", str(tmp_path),
              "--export-pack", str(tmp_path / "pack"), "--no-shortcuts"])
    printed = capsys.readouterr().out
    assert "AP Month scenario v2" in printed and "careful" in printed
    assert (tmp_path / "calibration.json").exists()
