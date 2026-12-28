# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 SZL Holdings
"""Isolated Blackwell canary receipt (issue #67). Fixtures only; no GPU, no network."""
from __future__ import annotations

import copy
import json

import pytest

import szl_serve.blackwell_canary as canary

from szl_serve.blackwell_canary import (
    FAIL,
    HOLD,
    NOT_RUN,
    PASS,
    build_receipt,
    main,
    verify_receipt,
)

SHA = "a" * 64


def full_evidence():
    return {
        "source": "fixture",
        "gpu": {
            "uuid": "GPU-fixture-0000",
            "name": "NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition",
            "driver_version": "000.00",
            "temperature_c": "40",
            "power_w": "100",
        },
        "disk": {"path": ".", "total_bytes": 100, "free_bytes": 50},
        "endpoint": {"url": "http://127.0.0.1:28320", "health_ok": True, "model_alias": "qwen4-35b-a3b"},
        "checkpoint": {"path": "fixture.gguf", "sha256": SHA},
        "cpu_gpu_parity": {"cpu_output_sha256": "b" * 64, "gpu_output_sha256": "b" * 64},
        "interruption_resume": {"interrupted": True, "checkpoint_sha256": SHA, "resumed_from_sha256": SHA},
        "rollback": {"rollback_checkpoint_sha256": SHA, "restored_sha256": SHA},
    }


def verdicts(receipt):
    return {c["name"]: c["verdict"] for c in receipt["checks"]}


def test_not_opted_in_is_not_run_and_launches_nothing():
    r = build_receipt(opt_in=False, admission_id="lease-1", owner="stephen", evidence=full_evidence(),
                      expected_checkpoint_sha256=SHA)
    assert r["verdict"] == NOT_RUN
    assert r["admission"]["admitted"] is False
    assert r["provider_launch"] is False
    assert r["paid_compute"] is False
    assert r["cpu_defaults_changed"] is False
    assert r["checks"] == []


def test_missing_admission_holds_closed():
    r = build_receipt(opt_in=True, admission_id=None, owner="stephen", evidence=full_evidence())
    assert r["verdict"] == NOT_RUN
    assert "missing lease/admission id" in r["admission"]["reasons"]
    r2 = build_receipt(opt_in=True, admission_id="lease-1", owner="", evidence=full_evidence())
    assert r2["admission"]["admitted"] is False


def test_full_evidence_passes_and_seals():
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=full_evidence(),
                      expected_checkpoint_sha256=SHA)
    v = verdicts(r)
    assert r["verdict"] == PASS, v
    for name in ("gpu_identity", "smoke", "checkpoint_sha", "cpu_gpu_parity", "interruption_resume",
                 "rollback", "tamper_rejection"):
        assert v[name] == PASS, (name, v)
    assert r["admission"] == {"id": "lease-1", "owner": "stephen", "admitted": True, "reasons": []}
    assert r["independent_replay"]["verdict"] == PASS
    assert verify_receipt(r)[0] is True
    assert r["signed"] is False
    assert len(r["hashes"]["code_sha256"]) == 64


def test_no_gpu_evidence_is_hold_not_pass():
    ev = full_evidence()
    ev["gpu"] = None
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=ev,
                      expected_checkpoint_sha256=SHA)
    assert verdicts(r)["gpu_identity"] == NOT_RUN
    assert r["verdict"] == HOLD


def test_checkpoint_mismatch_fails():
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=full_evidence(),
                      expected_checkpoint_sha256="c" * 64)
    assert verdicts(r)["checkpoint_sha"] == FAIL
    assert r["verdict"] == FAIL


def test_parity_mismatch_fails_unless_documented_tolerance():
    ev = full_evidence()
    ev["cpu_gpu_parity"]["gpu_output_sha256"] = "d" * 64
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=ev,
                      expected_checkpoint_sha256=SHA)
    assert verdicts(r)["cpu_gpu_parity"] == FAIL
    ev["cpu_gpu_parity"]["tolerance_accepted"] = True
    r2 = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=ev,
                       expected_checkpoint_sha256=SHA)
    assert verdicts(r2)["cpu_gpu_parity"] == FAIL  # tolerance flag without a note is not accepted
    ev["cpu_gpu_parity"]["tolerance_note"] = "fp rounding, max abs diff 1e-5, reviewed"
    r3 = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=ev,
                       expected_checkpoint_sha256=SHA)
    assert verdicts(r3)["cpu_gpu_parity"] == PASS


def test_resume_from_wrong_checkpoint_and_bad_rollback_fail():
    ev = full_evidence()
    ev["interruption_resume"]["resumed_from_sha256"] = "e" * 64
    ev["rollback"]["restored_sha256"] = "f" * 64
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=ev,
                      expected_checkpoint_sha256=SHA)
    v = verdicts(r)
    assert v["interruption_resume"] == FAIL
    assert v["rollback"] == FAIL
    assert r["verdict"] == FAIL


def test_tamper_is_detected_by_independent_replay():
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=full_evidence(),
                      expected_checkpoint_sha256=SHA)
    t = copy.deepcopy(r)
    t["verdict"] = FAIL
    ok, detail = verify_receipt(t)
    assert ok is False
    assert "mismatch" in detail
    t2 = copy.deepcopy(r)
    t2["gpu"]["uuid"] = "GPU-other"
    assert verify_receipt(t2)[0] is False


def test_smoke_failure_fails():
    ev = full_evidence()
    ev["endpoint"]["health_ok"] = False
    r = build_receipt(opt_in=True, admission_id="lease-1", owner="stephen", evidence=ev,
                      expected_checkpoint_sha256=SHA)
    assert verdicts(r)["smoke"] == FAIL


def test_cli_exit_codes_and_evidence_file(tmp_path):
    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(json.dumps(full_evidence()), encoding="utf-8")
    out = tmp_path / "receipt.json"
    rc = main(["--opt-in", "--admission-id", "lease-1", "--owner", "stephen", "--evidence", str(ev_path),
               "--expected-checkpoint-sha256", SHA, "--output", str(out)])
    assert rc == 0
    receipt = json.loads(out.read_text(encoding="utf-8"))
    assert receipt["verdict"] == PASS
    assert verify_receipt(receipt)[0] is True
    rc_hold = main(["--admission-id", "lease-1", "--owner", "stephen", "--evidence", str(ev_path)])
    assert rc_hold == 3


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--owner", "operator", "--admission-id", "lease-1"], "canary is opt-in; --opt-in not given"),
        (["--opt-in", "--admission-id", "lease-1"], "missing admission owner"),
        (["--opt-in", "--owner", "operator"], "missing lease/admission id"),
        (["--opt-in", "--owner", "  ", "--admission-id", "lease-1"], "missing admission owner"),
        (["--opt-in", "--owner", "operator", "--admission-id", "  "], "missing lease/admission id"),
    ],
)
def test_denied_live_cli_never_starts_probe(monkeypatch, capsys, args, reason):
    monkeypatch.delenv("SZL_CANARY_OWNER", raising=False)
    monkeypatch.delenv("SZL_CANARY_ADMISSION_ID", raising=False)
    monkeypatch.setattr(canary, "probe_live_local", lambda *_: pytest.fail("unexpected live probe"))

    assert main(["--live-local", "--checkpoint", "fixture.gguf", *args]) == 3
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["verdict"] == NOT_RUN
    assert receipt["admission"]["reasons"] == [reason]
    assert receipt["evidence_source"] is None


def test_live_cli_admits_env_defaults_and_prefers_recorded_evidence(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SZL_CANARY_OWNER", "test operator")
    monkeypatch.setenv("SZL_CANARY_ADMISSION_ID", "test-lease")
    probes = []

    def probe(endpoint, checkpoint):
        probes.append((endpoint, checkpoint))
        return full_evidence()

    monkeypatch.setattr(canary, "probe_live_local", probe)
    endpoint = "http://127.0.0.1:28320"
    args = ["--opt-in", "--live-local", "--endpoint", endpoint, "--checkpoint", "fixture.gguf",
            "--expected-checkpoint-sha256", SHA]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == PASS
    assert probes == [(endpoint, "fixture.gguf")]

    path = tmp_path / "recorded.json"
    path.write_text(json.dumps(full_evidence()), encoding="utf-8")
    assert main([*args, "--evidence", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["evidence_source"] == "fixture"
    assert probes == [(endpoint, "fixture.gguf")]


@pytest.mark.parametrize("value", ["false", "true", 1])
def test_recorded_canary_flags_require_json_booleans(value):
    evidence = full_evidence()
    evidence["endpoint"]["health_ok"] = value
    evidence["interruption_resume"]["interrupted"] = value
    evidence["cpu_gpu_parity"].update(
        gpu_output_sha256="d" * 64,
        tolerance_accepted=value,
        tolerance_note="reviewed numeric tolerance",
    )
    result = build_receipt(opt_in=True, admission_id="fixture", owner="test", evidence=evidence,
                           expected_checkpoint_sha256=SHA)
    checks = verdicts(result)
    assert {checks[name] for name in ("smoke", "interruption_resume", "cpu_gpu_parity")} == {FAIL}
    assert result["verdict"] == FAIL


@pytest.mark.parametrize("note", ["  ", 1, ["reviewed"]])
def test_parity_tolerance_requires_nonblank_text(note):
    evidence = full_evidence()
    evidence["cpu_gpu_parity"].update(
        gpu_output_sha256="d" * 64, tolerance_accepted=True, tolerance_note=note,
    )
    result = build_receipt(opt_in=True, admission_id="fixture", owner="test", evidence=evidence,
                           expected_checkpoint_sha256=SHA)
    assert verdicts(result)["cpu_gpu_parity"] == FAIL
