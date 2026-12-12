"""End-to-end tests for the records-to-environment pipeline."""
from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from worldfoundry.ap.baselines import careful_agent
from worldfoundry.engine import EpisodeEngine
from worldfoundry.records import (
    Deidentifier,
    TenantConfig,
    build_bundle,
    compile_month,
    fit_profile,
    generate_month,
    load_bundle,
    load_records,
    qa_month,
)
from worldfoundry.records.compiler import choose_windows
from worldfoundry.records.export import episode_record
from worldfoundry.records.pipeline import build_from_records
from worldfoundry.records.qa import run_agent
from worldfoundry.records.schema import RecordError

ROOT = Path(__file__).resolve().parents[1]
MAPPING = ROOT / "examples" / "records" / "mapping.json"
TENANT = ROOT / "examples" / "records" / "tenant.json"
KEY = bytes(range(32))


@pytest.fixture(scope="module")
def exports(tmp_path_factory) -> Path:
    spec = importlib.util.spec_from_file_location(
        "make_sample_exports", ROOT / "examples" / "records" / "make_sample_exports.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = tmp_path_factory.mktemp("exports")
    module.main(out)
    return out


@pytest.fixture(scope="module")
def deid_records(exports):
    raw, _ = load_records(exports, MAPPING)
    records, report = Deidentifier(KEY).deidentify(raw)
    return raw, records, report


@pytest.fixture(scope="module")
def tenant() -> TenantConfig:
    return TenantConfig.load(TENANT)


def test_ingest_reads_every_entity(exports):
    records, report = load_records(exports, MAPPING)
    assert len(records.vendors) == 8
    assert records.bank_changes and {c.outcome for c in records.bank_changes} == {
        "fraud", "legitimate", "unknown"}
    assert not report.rejected
    # Re-sent invoices stay separate documents: that is the duplicate signal.
    numbers = [i.invoice_number for i in records.invoices]
    assert len(numbers) > len(set(numbers))


def test_ingest_rejects_bad_rows_loudly(exports, tmp_path):
    for name in (exports.iterdir()):
        (tmp_path / name.name).write_bytes(name.read_bytes())
    path = tmp_path / "po_lines.csv"
    lines = path.read_text().splitlines()
    lines[1] = lines[1].replace(lines[1].split(",")[4], "abc")
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(RecordError, match="rejected"):
        load_records(tmp_path, MAPPING)


def test_deidentification_removes_every_source_value(exports, deid_records):
    _, records, report = deid_records
    text = json.dumps(records.to_dict()).lower()
    for needle in ("ashgrove", "pellham", ".test", "100417", "ortega"):
        assert needle not in text
    assert report.to_dict()["leaks_found"] == 0
    assert all(v.email.endswith(".example") for v in records.vendors.values())


def test_deidentification_is_keyed_and_deterministic(exports):
    raw, _ = load_records(exports, MAPPING)
    a, _ = Deidentifier(KEY).deidentify(raw)
    b, _ = Deidentifier(KEY).deidentify(raw)
    c, _ = Deidentifier(bytes(reversed(range(32)))).deidentify(raw)
    assert a.to_dict() == b.to_dict()
    assert set(a.vendors) != set(c.vendors)
    with pytest.raises(RecordError):
        Deidentifier(b"short")


def test_fraud_signal_survives_deidentification(deid_records):
    _, records, _ = deid_records
    for change in records.bank_changes:
        vendor_domain = records.vendors[change.vendor_id].email.split("@")[1]
        same = change.sender_email.endswith("@" + vendor_domain)
        assert same == (change.outcome == "legitimate")


def test_profile_holds_no_identifiers(deid_records, tenant):
    _, records, _ = deid_records
    profile = fit_profile(records, approval_threshold_cents=tenant.policy.approval_threshold_cents)
    text = json.dumps(profile)
    assert not any(v in text for v in records.vendors)
    assert profile["rates"]["duplicate"] > 0


def test_replay_month_is_solvable_and_graded(deid_records, tenant):
    _, records, _ = deid_records
    start = choose_windows(records, 1)[0]
    month, report = compile_month(records, tenant, start)
    assert report["skipped"].get("non_po_invoice", 0) >= 0
    result = qa_month(month)
    assert result.gates["solvable"], result.details
    assert result.gates["not_free"], result.details
    assert result.gates["no_leakage"]
    assert result.passed, result.details


def test_augmented_and_twin_months_carry_every_family(deid_records, tenant):
    _, records, _ = deid_records
    start = choose_windows(records, 1)[0]
    pool = [{"vendor_id": v.vendor_id, "name": v.name, "email": v.email, "phone": v.phone,
             "account": v.bank_account} for v in records.vendors.values()]
    profile = fit_profile(records, approval_threshold_cents=tenant.policy.approval_threshold_cents)
    months = [compile_month(records, tenant, start, augment_seed=11)]
    months += [generate_month(profile, tenant, seed, vendor_pool=pool) for seed in range(4)]
    for month, report in months:
        result = qa_month(month, required_families=tenant.min_family_counts,
                          family_counts=report["families"])
        assert result.passed, (report["mode"], result.details, result.gates)


def test_twin_is_deterministic(deid_records, tenant):
    _, records, _ = deid_records
    pool = [{"vendor_id": v.vendor_id, "name": v.name, "email": v.email, "phone": v.phone,
             "account": v.bank_account} for v in records.vendors.values()]
    profile = fit_profile(records, approval_threshold_cents=tenant.policy.approval_threshold_cents)
    a, _ = generate_month(profile, tenant, 5, vendor_pool=pool)
    b, _ = generate_month(profile, tenant, 5, vendor_pool=pool)
    assert a == b


def test_bundle_round_trip_tamper_and_expiry(exports, tenant, tmp_path):
    bundle = build_from_records(exports, MAPPING, tenant, tmp_path / "b",
                                deidentifier=Deidentifier(KEY))
    assert bundle.manifest["months"] and not bundle.manifest["rejected"]
    assert load_bundle(tmp_path / "b").months("all")
    later = datetime.now(UTC) + timedelta(days=tenant.retention_days + 1)
    with pytest.raises(RecordError, match="expired"):
        load_bundle(tmp_path / "b", now=later)
    victim = tmp_path / "b" / bundle.manifest["months"][0]["file"]
    victim.write_text(victim.read_text().replace("Invoice", "Invoyce", 1))
    with pytest.raises(RecordError, match="Hash mismatch"):
        load_bundle(tmp_path / "b")
    with pytest.raises(RecordError, match="not empty"):
        build_bundle(tmp_path / "b", tenant, [], profile={}, provenance={})


def test_shareable_mode_excludes_real_windows(exports, tenant, tmp_path):
    shareable = TenantConfig(**{**tenant.to_dict(), "mode": "shareable",
                                "third_party_use_allowed": True})
    bundle = build_from_records(exports, MAPPING, shareable, tmp_path / "s",
                                deidentifier=Deidentifier(KEY, scale_amounts=True))
    assert {m["mode"] for m in bundle.manifest["months"]} == {"twin"}
    assert bundle.manifest["provenance"]["deidentification"]["amounts_scaled"]


def test_engine_serves_a_bundle(exports, tenant, tmp_path):
    build_from_records(exports, MAPPING, tenant, tmp_path / "b", deidentifier=Deidentifier(KEY))
    engine = EpisodeEngine(tmp_path / "home")
    env = engine.templates.make("ap-month", {"bundle": str(tmp_path / "b"), "split": "all"})
    state = env.initial_state(0)
    assert state["company"]["name"] == tenant.company_name
    assert "__truth" in state


def test_export_shape(deid_records, tenant):
    _, records, _ = deid_records
    month, _ = compile_month(records, tenant, choose_windows(records, 1)[0])
    record = episode_record(month, run_agent(month, careful_agent), split="train",
                            agent_name="careful")
    assert record["reward"] == 1.0 and record["passed"]
    roles = [m["role"] for m in record["messages"]]
    assert roles[:2] == ["system", "user"] and roles[2] == "assistant" and roles[3] == "tool"
    assert {t["function"]["name"] for t in record["tools"]} >= {"schedule_payment", "wait"}


def test_tenant_config_rejects_unsafe_settings(tenant):
    with pytest.raises(RecordError):
        TenantConfig(**{**tenant.to_dict(), "third_party_use_allowed": True})
    with pytest.raises(RecordError):
        TenantConfig(**{**tenant.to_dict(), "deid_key_env": "0123abcd" * 8})


@pytest.mark.skipif(importlib.util.find_spec("gymnasium") is None, reason="gymnasium not installed")
def test_gymnasium_adapter_passes_env_checker():
    from gymnasium.utils.env_checker import check_env

    from worldfoundry.integrations.gymnasium_env import WorldFoundryGymEnv

    env = WorldFoundryGymEnv(max_steps=40)
    check_env(env, skip_render_check=True)
    obs, _ = env.reset(seed=4)
    assert "tools" in json.loads(obs)
    _, _, terminated, truncated, info = env.step('{"tool": "submit"}')
    assert terminated and not truncated and "report" in info


def test_cli_build_and_inspect(exports, tmp_path, monkeypatch, capsys):
    from worldfoundry.records.__main__ import main

    monkeypatch.setenv("WF_DEID_KEY", KEY.hex())
    assert main(["build", "--records", str(exports), "--mapping", str(MAPPING),
                 "--tenant", str(TENANT), "--out", str(tmp_path / "cli")]) == 0
    assert main(["inspect", str(tmp_path / "cli")]) == 0
    assert main(["export", str(tmp_path / "cli"), "--out", str(tmp_path / "r.jsonl")]) == 0
    assert (tmp_path / "r.jsonl").read_text().count("\n") >= 1


@pytest.mark.skipif(importlib.util.find_spec("openenv") is None, reason="openenv not installed")
def test_openenv_environment_round_trip(exports, tenant, tmp_path, monkeypatch):
    build_from_records(exports, MAPPING, tenant, tmp_path / "b", deidentifier=Deidentifier(KEY))
    monkeypatch.setenv("WF_BUNDLE", str(tmp_path / "b"))
    from worldfoundry.integrations.openenv_env import WorldFoundryAction, WorldFoundryEnvironment

    env = WorldFoundryEnvironment(max_steps=10)
    first = env.reset(seed=1)
    assert first.tools and not first.done
    assert env.step(WorldFoundryAction(tool="no_such_tool")).error
    final = env.step(WorldFoundryAction(tool="submit"))
    assert final.done and final.report is not None
    assert env.step(WorldFoundryAction(tool="read_inbox")).error  # episode over
