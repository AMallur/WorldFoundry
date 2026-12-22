from __future__ import annotations

from uuid import UUID

import pytest

from worldfoundry.platform import WorldFoundryError
from worldfoundry.training import (
    SupabaseTraining,
    TrainingEnvironment,
    records_from_csv,
    records_from_event_log,
    records_from_rows,
)


def test_table_snapshot_projects_columns_and_keeps_original_types(monkeypatch):
    training = SupabaseTraining("https://example.test", "sb_publishable_fixture")

    def read(endpoint):
        assert endpoint == "orders?select=id%2Cstatus%2Camount&order=id.asc&limit=15"
        return [{"id": 1, "status": "open", "amount": 80}]

    monkeypatch.setattr(training, "_request", read)
    assert training.snapshot_table("orders", case_key="id", columns=["status", "amount"], limit=15) == {
        "1": {"id": 1, "status": "open", "amount": 80},
    }
    with pytest.raises(ValueError, match="identifiers"):
        training.snapshot_table("orders", case_key="id", columns=["*"])
    with pytest.raises(ValueError, match="duplicate"):
        records_from_rows([{"id": 1}, {"id": 1}], case_key="id")


def test_csv_preserves_text_and_rejects_broken_rows(tmp_path):
    path = tmp_path / "records.csv"
    path.write_text("id,status\n001,open\n")
    assert records_from_csv(path, case_key="id") == {"001": {"id": "001", "status": "open"}}
    path.write_text("id,status\n001\n")
    with pytest.raises(ValueError, match="wrong number"):
        records_from_csv(path, case_key="id")


def test_event_log_is_ordered_and_keeps_subsequent_events_in_private_fields():
    rows = [
        {"case_id": "A", "activity": "resolved", "event_time": "2026-12-09T12:00:00+00:00"},
        {"case_id": "A", "activity": "open", "event_time": "2026-12-09T10:00:00+00:00"},
    ]
    record = records_from_event_log(rows)["A"]
    assert record["activity"] == "open"
    assert record["__recorded_next_activity"] == "resolved"
    conflicting = {"case_id": "A", "activity": "deleted", "event_time": rows[0]["event_time"]}
    with pytest.raises(ValueError, match="conflicting"):
        records_from_event_log([*rows, conflicting])


def test_step_reuses_request_id_after_ambiguous_network_failure(monkeypatch):
    training = SupabaseTraining("https://example.test", "sb_publishable_fixture")
    requests = []

    def rpc(function, **body):
        if function == "reset":
            assert body["p_case"] == "case-2"
            return {"run_id": "new", "step": 0, "status": "running",
                    "actions": [{"id": "finish"}, {"id": "wait"}], "observation": {"open": True}}
        requests.append(body)
        if len(requests) == 1:
            raise WorldFoundryError("Response connection closed")
        return {"status": "terminated", "reward": 10, "observation": {"open": False}}

    monkeypatch.setattr(training, "_rpc", rpc)
    env = TrainingEnvironment(training, "experience", "case-1")
    assert env.reset(options={"case_id": "case-2"})[0] == {"open": True}
    with pytest.raises(WorldFoundryError):
        env.step("finish")
    with pytest.raises(RuntimeError, match="pending"):
        env.step("wait")
    assert env.step("finish")[:4] == ({"open": False}, 10.0, True, False)
    assert requests[0] == requests[1]
    UUID(requests[0]["p_request"])
    with pytest.raises(RuntimeError, match="Reset"):
        env.step("finish")
