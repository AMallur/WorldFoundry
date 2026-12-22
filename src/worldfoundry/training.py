"""Supabase-backed datasets, authored experiences and agent-facing episodes."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from .platform import WorldFoundryError

Record = dict[str, Any]
_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,62}")


def records_from_rows(rows: Iterable[Mapping[str, Any]], *, case_key: str) -> dict[str, Record]:
    """Index a table snapshot by a stable case identifier."""
    records: dict[str, Record] = {}
    for row in rows:
        raw_key = row.get(case_key)
        key = "" if raw_key is None else str(raw_key)
        if not _CASE_ID.fullmatch(key) or key in records:
            raise ValueError(f"Missing, invalid or duplicate case ID: {key!r}")
        records[key] = dict(row)
        if len(records) > 1000:
            raise ValueError("A dataset snapshot supports up to 1,000 cases")
    if not records:
        raise ValueError("The source table returned no usable cases")
    return records


def records_from_csv(path: str | Path, *, case_key: str) -> dict[str, Record]:
    """Load a CSV snapshot. JSON/Data API snapshots can preserve types like booleans."""
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        fields = reader.fieldnames or []
        if len(fields) != len(set(fields)) or case_key not in fields:
            raise ValueError("CSV requires unique headers and the selected case column")
        rows = []
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"CSV row {reader.line_num} has the wrong number of columns")
            rows.append(row)
            if len(rows) > 1000:
                raise ValueError("A dataset snapshot supports up to 1,000 cases")
    return records_from_rows(rows, case_key=case_key)


def records_from_event_log(
    rows: Iterable[Mapping[str, Any]],
    *,
    case_key: str = "case_id",
    activity_key: str = "activity",
    time_key: str = "event_time",
) -> dict[str, Record]:
    """Project validated historical events into initial state and private replay evidence."""
    grouped: dict[str, dict[datetime, str]] = {}
    for row in rows:
        raw_key, activity, raw_time = row[case_key], row[activity_key], row[time_key]
        case_id = str(raw_key) if raw_key is not None else ""
        if not _CASE_ID.fullmatch(case_id) or not isinstance(activity, str) or not activity.strip():
            raise ValueError("Each event requires a valid case ID and activity")
        timestamp = datetime.fromisoformat(raw_time)
        if timestamp.utcoffset() is None:
            raise ValueError("Event timestamps need an explicit timezone")
        events = grouped.setdefault(case_id, {})
        prior = events.setdefault(timestamp, activity)
        if prior != activity:
            raise ValueError(f"Case {case_id} has conflicting activities at one timestamp")
        if len(grouped) > 1000 or len(events) > 200:
            raise ValueError("Event log exceeds 1,000 cases or 200 events per case")

    records = {}
    for case_id, events in grouped.items():
        ordered = sorted(events.items())
        if len(ordered) < 2:
            raise ValueError(f"Case {case_id} needs at least two observed events")
        records[case_id] = {
            "case_id": case_id,
            "activity": ordered[0][1],
            "__recorded_next_activity": ordered[1][1],
            "__recorded_events": [
                {"event_time": timestamp.isoformat(), "activity": activity}
                for timestamp, activity in ordered
            ],
        }
    return records_from_rows(records.values(), case_key="case_id")


class SupabaseTraining:
    """Use a publishable key and a user JWT to access the WorldFoundry Data API."""

    def __init__(
        self, url: str, publishable_key: str, access_token: str | Callable[[], str] = "",
    ) -> None:
        parsed = urlsplit(url)
        loopback = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Supply a Supabase base URL without credentials, query or fragment")
        if parsed.path.rstrip("/") or (parsed.scheme != "https" and not loopback):
            raise ValueError("Supply an HTTPS Supabase origin or a local development URL")
        if not publishable_key.startswith("sb_publishable_"):
            raise ValueError("Supply a Supabase publishable key (sb_publishable_...)")
        self.url = url.rstrip("/")
        self.publishable_key = publishable_key
        self.access_token = access_token

    def _request(self, endpoint: str, body: Record | None = None) -> Any:
        headers = {"apikey": self.publishable_key, "Accept": "application/json"}
        token = self.access_token() if callable(self.access_token) else self.access_token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.url}/rest/v1/{endpoint}",
            data=json.dumps(body, allow_nan=False).encode() if body is not None else None,
            headers=headers,
        )
        try:
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except HTTPError as error:
            try:
                message = json.load(error).get("message", error.reason)
            except (ValueError, AttributeError):
                message = error.reason
            raise WorldFoundryError(f"Supabase HTTP {error.code}: {message}") from error
        except (URLError, TimeoutError) as error:
            raise WorldFoundryError(f"Supabase request failed: {error}") from error

    def _rpc(self, function: str, **body: Any) -> Any:
        return self._request(f"rpc/wf_training_{function}", body)

    def snapshot_table(
        self, table: str, *, case_key: str, columns: Iterable[str], limit: int = 1000,
    ) -> dict[str, Record]:
        """Read an explicitly selected table projection with the source user's RLS."""
        fields = list(dict.fromkeys([case_key, *columns]))
        if (
            not 1 <= limit <= 1000
            or not _IDENTIFIER.fullmatch(table)
            or any(not _IDENTIFIER.fullmatch(field) for field in fields)
        ):
            raise ValueError("Use valid table/column identifiers and a limit from 1 to 1,000")
        rows = self._request(f"{table}?" + urlencode({
            "select": ",".join(fields), "order": f"{case_key}.asc", "limit": limit,
        }))
        return records_from_rows(rows, case_key=case_key)

    def create_dataset(
        self, project_id: str, name: str, records: dict[str, Record], *, source: Record,
    ) -> str:
        return self._rpc("create_dataset", p_project=project_id, p_name=name,
                         p_source=source, p_records=records)

    def publish(
        self, project_id: str, dataset_id: str, name: str, definition: Record,
    ) -> str:
        return self._rpc("publish", p_project=project_id, p_dataset=dataset_id,
                         p_name=name, p_definition=definition)

    def reset(self, experience_id: str, case_id: str) -> Record:
        return self._rpc("reset", p_experience=experience_id, p_case=case_id)

    def step(self, run_id: str, step: int, action: str, *, request_id: str | None = None) -> Record:
        return self._rpc("step", p_run=run_id, p_step=step,
                         p_action=action, p_request=request_id or str(uuid4()))

    def trace(self, run_id: str) -> Record:
        return self._rpc("trace", p_run=run_id)

    def list_runs(self, experience_id: str) -> list[Record]:
        return self._rpc("list_runs", p_experience=experience_id)

    def catalog(self) -> dict[str, Record]:
        return self._rpc("catalog")

    def demo(self, template: str, case_id: str, actions: Iterable[str] = ()) -> Record:
        return self._rpc("demo", p_template=template, p_case=case_id, p_actions=list(actions))


class TrainingEnvironment:
    """Remote reset/step adapter for an existing agent or RL loop."""

    def __init__(self, client: SupabaseTraining, experience_id: str, case_id: str) -> None:
        self.client = client
        self.experience_id = experience_id
        self.case_id = case_id
        self.state: Record | None = None
        self._pending: tuple[str, str] | None = None

    def reset(self, *, options: Record | None = None) -> tuple[Record, Record]:
        case_id = (options or {}).get("case_id", self.case_id)
        self.state = self.client.reset(self.experience_id, case_id)
        self._pending = None
        return self.state["observation"], self.state

    def step(self, action: str) -> tuple[Record, float, bool, bool, Record]:
        if self.state is None or self.state["status"] != "running":
            raise RuntimeError("Reset the environment before sending a new decision")
        if action not in {choice["id"] for choice in self.state["actions"]}:
            raise ValueError("The requested action is unavailable in the current observation")
        if self._pending is not None and self._pending[0] != action:
            raise RuntimeError("Retry the pending decision before sending a different action")
        if self._pending is None:
            self._pending = (action, str(uuid4()))
        self.state = self.client.step(
            self.state["run_id"], self.state["step"], action, request_id=self._pending[1],
        )
        self._pending = None
        status = self.state["status"]
        return (
            self.state["observation"],
            float(self.state["reward"]),
            status == "terminated",
            status == "truncated",
            self.state,
        )
