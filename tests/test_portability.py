# SPDX-License-Identifier: Apache-2.0
# (c) 2026 SZL Holdings - Stephen P. Lutar - ORCID 0009-0001-0110-4173
"""Honest, falsifiable tests for szl_serve.portability (FA4/TK lane).

Every vector is deterministic and offline. The suite asserts:
- records embed kernel-computed reports (never a report parameter)
- parity is recomputed on every replay; honest kernel outcomes (REJECT
  disposition, SPECDECODE=UNAVAILABLE, ROADMAP pins, RETIRED chat route)
  are valid recorded evidence, never coerced
- the chain is fail-closed: tamper, forge, non-honest signature, or label
  upgrade and it rejects
- no receipt authorizes trust: production_admission stays NOT_EVALUATED and
  Lambda stays Conjecture 1 (advisory) -- untouched
"""

import copy
import json

import pytest

from szl_serve import portability as P

SPEC_ALL = {flag: True for flag in P.SPEC_FLAGS}
SPEC_MIN = {
    "schema_pin": True,
    "validate_accept": True,
    "validate_reject": True,
    "specdecode_probe": False,
    "estate_static": False,
    "weight_pins": True,
    "serve_targets": False,
    "retired_route": False,
}


def _record(relpath="runs/fa4tk/szl-serve/report.json", spec=None):
    return P.make_record(relpath, SPEC_MIN if spec is None else spec)


# ---- normalize_relpath ---------------------------------------------------- #


def test_relpath_plain_ok():
    assert P.normalize_relpath("runs/go/serve.json") == "runs/go/serve.json"


def test_relpath_backslash_normalized():
    assert P.normalize_relpath("runs\\go\\serve.json") == "runs/go/serve.json"


def test_relpath_drive_refused():
    with pytest.raises(P.ChainError, match="RELPATH_DRIVE_PREFIX_REFUSED"):
        P.normalize_relpath("C:/x/y.json")


def test_relpath_absolute_refused():
    with pytest.raises(P.ChainError, match="RELPATH_ABSOLUTE_REFUSED"):
        P.normalize_relpath("/etc/passwd")


def test_relpath_traversal_refused():
    with pytest.raises(P.ChainError, match="RELPATH_TRAVERSAL_REFUSED"):
        P.normalize_relpath("runs/../../etc.json")


def test_relpath_empty_refused():
    with pytest.raises(P.ChainError, match="RELPATH_EMPTY"):
        P.normalize_relpath("")


# ---- strict_load ----------------------------------------------------------- #


def test_strict_load_accepts_plain_object():
    assert P.strict_load('{"a": 1, "b": [true, null, "x"]}') == {"a": 1, "b": [True, None, "x"]}


def test_strict_load_refuses_nan():
    with pytest.raises(P.ChainError, match="STRICT_LOAD_NONFINITE"):
        P.strict_load('{"x": NaN}')


def test_strict_load_refuses_infinity():
    with pytest.raises(P.ChainError, match="STRICT_LOAD_NONFINITE"):
        P.strict_load('{"x": Infinity}')


def test_strict_load_malformed():
    with pytest.raises(P.ChainError, match="STRICT_LOAD_MALFORMED"):
        P.strict_load("{not json")


# ---- spec validation ------------------------------------------------------- #


def test_spec_unknown_flag_refused():
    spec = dict(SPEC_MIN)
    spec["bogus"] = True
    with pytest.raises(P.ChainError, match="SPEC_UNKNOWN_FLAG"):
        P.make_record("runs/x.json", spec)


def test_spec_missing_flag_refused():
    spec = dict(SPEC_MIN)
    del spec["schema_pin"]
    with pytest.raises(P.ChainError, match="SPEC_MISSING_FLAG"):
        P.make_record("runs/x.json", spec)


# ---- report is computed by the kernel -------------------------------------- #


def test_report_is_computed_not_supplied():
    rec = _record()
    assert rec["kind"] == P.CHAIN_KIND
    ops = {list(o)[0]: list(o.values())[0] for o in rec["report"]["ops"]}
    assert len(ops["schema_pin"]["sha256"]) == 64
    accept = ops["validate_accept"]
    assert accept["ok"] is True
    assert accept["disposition"] == "ACCEPT_PROPOSAL"
    assert "plan" not in accept  # echoed plan object never projected
    reject = ops["validate_reject"]
    assert reject == {"ok": False, "disposition": "REJECT", "has_reasons": True}
    assert ops["weight_pins"]["khipu"]["status"] == "PINNED"
    assert ops["weight_pins"]["chaski_status"] == "ROADMAP"
    assert ops["weight_pins"]["unknown_weight"].startswith("REFUSED:")


def test_specdecode_probe_records_honest_unavailable():
    spec = dict(SPEC_MIN)
    spec["specdecode_probe"] = True
    rec = P.make_record("runs/specdecode.json", spec)
    entry = [o for o in rec["report"]["ops"] if "specdecode_probe" in o][0]
    probe = entry["specdecode_probe"]
    assert probe["status"] in ("UNAVAILABLE", "LIVE")
    assert probe["speedup_claim"] is None  # never a fabricated speedup
    assert probe["gpu"] == "UNAVAILABLE"


def test_estate_static_records_pins_only():
    spec = dict(SPEC_MIN)
    spec["estate_static"] = True
    rec = P.make_record("runs/estate.json", spec)
    entry = [o for o in rec["report"]["ops"] if "estate_static" in o][0]
    assert entry["estate_static"]["count"] == len(entry["estate_static"]["keys"])
    assert "szl-serve" in entry["estate_static"]["keys"]


def test_serve_targets_record_honest_forbid():
    spec = dict(SPEC_MIN)
    spec["serve_targets"] = True
    rec = P.make_record("runs/targets.json", spec)
    entry = [o for o in rec["report"]["ops"] if "serve_targets" in o][0]
    st = entry["serve_targets"]
    assert st["forbidden_forge_lab"] is True
    assert st["allowed_serve_studio"] is True
    assert st["live_targets"] == []


def test_retired_route_recorded_as_refused():
    spec = dict(SPEC_MIN)
    spec["retired_route"] = True
    rec = P.make_record("runs/retired.json", spec)
    entry = [o for o in rec["report"]["ops"] if "retired_route" in o][0]
    rr = entry["retired_route"]
    assert rr["live_openai_curl"] == "REFUSED:RetiredRecipeError"
    assert rr["retired_route_state"] == "RETIRED"
    assert rr["retired_status_code"] == 410
    assert rr["automatic_forwarding"] is False
    assert rr["legacy_route_state"] == "RETIRED"
    assert rr["gpu_status"] == "ROADMAP"
    assert rr["gpu_tokens_per_second_claim"] is None  # no invented tokens/s


# ---- chain sealing ---------------------------------------------------------- #


def test_build_chain_deterministic():
    r1 = _record("runs/a.json")
    r2 = _record("runs/b.json")
    c1 = P.build_chain([r1, r2])
    c2 = P.build_chain([copy.deepcopy(r1), copy.deepcopy(r2)])
    assert c1 == c2
    assert c1["signature"] == P.UNSIGNED_HONEST
    assert c1["production_admission"] == "NOT_EVALUATED"
    assert c1["head"] == c1["links"][-1]


def test_build_chain_empty_refused():
    with pytest.raises(P.ChainError, match="CHAIN_EMPTY"):
        P.build_chain([])


def test_build_chain_wrong_signature_refused():
    with pytest.raises(P.ChainError, match="SIGNATURE_MATERIAL_REFUSED"):
        P.build_chain([_record()], signature="SIG/ed25519-fake")


def test_build_chain_foreign_record_refused():
    bad = _record()
    bad["kind"] = "something.else/v9"
    with pytest.raises(P.ChainError, match="RECORD_KIND_REFUSED"):
        P.build_chain([bad])


# ---- parity verification ---------------------------------------------------- #


def test_verify_receipts_parity_pass():
    recs = [_record("runs/a.json"), _record("runs/b.json", SPEC_ALL)]
    chain = P.build_chain(recs)
    report = P.verify_receipts(chain, recs)
    assert report["parity"] == "PASS"
    assert report["production_admission"] == "NOT_EVALUATED"
    assert len(report["records"]) == 2


def test_verify_receipts_detects_tampered_record():
    recs = [_record("runs/a.json"), _record("runs/b.json")]
    chain = P.build_chain(recs)
    tampered = copy.deepcopy(recs)
    tampered[1]["report"]["ops"][0]["schema_pin"]["sha256"] = "0" * 64
    with pytest.raises(P.ChainError, match="PARITY_MISMATCH|RECORD_CANON"):
        P.verify_receipts(chain, tampered)


def test_verify_receipts_detects_swapped_chain():
    recs = [_record("runs/a.json")]
    chain = P.build_chain(recs)
    other = P.build_chain([_record("runs/other.json")])
    with pytest.raises(P.ChainError, match="PARITY_MISMATCH"):
        P.verify_receipts(chain, [_record("runs/other.json")])
    assert other["head"] != chain["head"]


def test_verify_receipts_label_upgrade_refused():
    recs = [_record()]
    chain = P.build_chain(recs)
    forged = copy.deepcopy(chain)
    forged["production_admission"] = "ADMITTED"
    with pytest.raises(P.ChainError, match="LABEL_UPGRADE_REFUSED"):
        P.verify_receipts(forged, recs)


def test_verify_receipts_records_count_mismatch():
    recs = [_record("runs/a.json")]
    chain = P.build_chain(recs)
    with pytest.raises(P.ChainError, match="RECORDS_COUNT_MISMATCH"):
        P.verify_receipts(chain, recs + [_record("runs/b.json")])


def test_verify_receipts_head_mismatch():
    recs = [_record("runs/a.json")]
    chain = P.build_chain(recs)
    forged = copy.deepcopy(chain)
    forged["head"] = "f" * 64
    with pytest.raises(P.ChainError, match="CHAIN_HEAD_MISMATCH"):
        P.verify_receipts(forged, recs)


# ---- honesty invariants ----------------------------------------------------- #


def test_labels_honest():
    assert P.PRODUCTION_ADMISSION == "NOT_EVALUATED"
    assert "Conjecture 1" in P.LAMBDA_STATUS
    assert P.UNSIGNED_HONEST == "UNSIGNED_HONEST"


def test_record_serializes_strict_json():
    # a record must round-trip through strict_load (no non-finite constants)
    rec = P.make_record("runs/strict.json", SPEC_ALL)
    blob = json.dumps(rec)
    assert P.strict_load(blob) == rec
