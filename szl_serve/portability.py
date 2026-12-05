# SPDX-License-Identifier: Apache-2.0
# (c) 2026 SZL Holdings - Stephen P. Lutar - ORCID 0009-0001-0110-4173
"""Portability chain over recorded szl_serve kernel runs (FA4/TK lane).

Doctrine (inherits the serve kernel's honesty box):
- FAIL-CLOSED. Every structural doubt is a typed ChainError with a stable
  code; nothing is waived.
- PARITY IS COMPUTED, NEVER ASSERTED. A record carries no report parameter:
  the recorded report is produced by RUNNING the kernel itself
  (schema.validate_plan / specdecode.probe_specdecode / kernels.list_estate /
  recipe.weight_pin), and every verification re-runs the kernel and compares
  canonical bytes. Every outcome the kernel honestly produces -- including
  a REJECT disposition, SPECDECODE=UNAVAILABLE, ROADMAP weight stubs, and the
  RETIRED legacy chat route -- is valid recorded evidence; reproducing the
  same outcome is a parity PASS. No manufactured green.
- DETERMINISTIC PROJECTION. Records carry only deterministic projections:
  schema digest, validation dispositions, probe labels, static pin fields.
  No clock, no RNG, no host paths, no GPU/CUDA state, no network, no estate
  import probes (those are environment-dependent and are deliberately NOT
  projected). The bundled schema file is read through the package's own
  schema_path(), never through a host-absolute path.
- PROBE-FREE VERIFICATION. verify_receipts re-runs the kernel in-package.
  No network, no environment probes gate the verdict. The chain is sealed
  with an honest UNSIGNED_HONEST signature: this module never signs anything,
  and signature material other than UNSIGNED_HONEST fails closed.
- RUN-RELATIVE PATHS. Artifact paths are run-relative POSIX paths. Windows
  backslashes are normalized to "/", drive prefixes and absolute paths are
  refused, traversal components are refused.
- NON-FINITE INPUTS ARE REFUSED AT THE SPEC BOUNDARY. strict_load and the
  canonical encoder refuse NaN/Infinity, so they fail closed.
- HONESTY BOUNDARY (inherited from the kernel): the public OpenAI chat route
  is RETIRED (410) and this module records exactly that; energy is MEASURED
  or UNAVAILABLE, never estimated; GPU paths stay ROADMAP with no
  tokens/s claim. production_admission stays NOT_EVALUATED by construction,
  and a parity-PASS receipt authorizes nothing: no trust, no admission, no
  promotion. Lambda stays Conjecture 1 (advisory), untouched.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List

from . import kernels, recipe, schema, specdecode
from .recipe import (
    is_forbidden_serve_target,
    live_openai_curl,
    live_serve_targets,
    openai_shaped_chat,
    weight_pin,
)
from .schema import validate_plan

__all__ = [
    "CHAIN_KIND",
    "GENESIS",
    "ChainError",
    "LAMBDA_STATUS",
    "PRODUCTION_ADMISSION",
    "SEAL_ALGORITHM",
    "SPEC_FLAGS",
    "UNSIGNED_HONEST",
    "build_chain",
    "make_record",
    "normalize_relpath",
    "strict_load",
    "verify_receipts",
]

CHAIN_KIND = "szl-serve.portability/v1"
SEAL_ALGORITHM = "sha256"
GENESIS = "00" * 32
UNSIGNED_HONEST = "UNSIGNED_HONEST"
LAMBDA_STATUS = "Conjecture 1 (advisory) - untouched by this module"
PRODUCTION_ADMISSION = "NOT_EVALUATED"

#: Deterministic spec flags. Each enabled flag runs one fixed kernel op.
SPEC_FLAGS = (
    "schema_pin",
    "validate_accept",
    "validate_reject",
    "specdecode_probe",
    "estate_static",
    "weight_pins",
    "serve_targets",
    "retired_route",
)

#: Minimal synthetic NAVIGATE plan matching the pinned Khipu schema.
_VALID_PLAN: Dict[str, Any] = {
    "planId": "plan-portability-synthetic-0001",
    "capabilityProfile": "SZL-Khipu-1.5B-BrainNavigator",
    "provenance": "SYNTHETIC",
    "query": "portability parity probe",
    "contentAccess": "HANDLES_ONLY",
    "candidates": [
        {
            "nodeId": "node://portability/aaa",
            "nodeKind": "CLAIM",
            "label": "DECLARED",
            "note": "synthetic handle; no node content embedded",
        }
    ],
    "decision": "NAVIGATE",
    "steps": [
        {
            "action": "CITE",
            "nodeId": "node://portability/aaa",
            "rationale": "grounded on an offered handle",
        }
    ],
    "citedNodeIds": ["node://portability/aaa"],
    "groundedOnly": True,
    "brainBinding": {
        "protocol": "khipu-retrieval",
        "status": "NOT_RESOLVED",
        "note": "controller resolves handles outside the weights",
    },
    "controllerBoundary": "the model only proposes; the controller validates",
    "abstainReason": None,
}


class ChainError(Exception):
    """Typed fail-closed error with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def normalize_relpath(path: str) -> str:
    """Normalize a run-relative POSIX path; refuse drive/absolute/traversal."""
    if not isinstance(path, str) or not path:
        raise ChainError("RELPATH_EMPTY")
    p = path.replace("\\", "/")
    if p.startswith("/") or p.startswith("\\"):
        raise ChainError("RELPATH_ABSOLUTE_REFUSED", path)
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        raise ChainError("RELPATH_DRIVE_PREFIX_REFUSED", path)
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in parts):
        raise ChainError("RELPATH_TRAVERSAL_REFUSED", path)
    if not parts:
        raise ChainError("RELPATH_EMPTY")
    return "/".join(parts)


def strict_load(text: str) -> Any:
    """json.loads that refuses NaN/Infinity constants fail-closed."""
    if not isinstance(text, str):
        raise ChainError("STRICT_LOAD_TYPE_REFUSED")

    def _no_constants(name: str) -> Any:
        raise ChainError("STRICT_LOAD_NONFINITE", name)

    try:
        return json.loads(text, parse_constant=_no_constants)
    except ChainError:
        raise
    except Exception as exc:  # malformed JSON
        raise ChainError("STRICT_LOAD_MALFORMED", str(exc)[:120])


def _canonical(obj: Any) -> bytes:
    """Compact sorted-keys UTF-8 JSON; NaN/Infinity refused (allow_nan=False)."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _validation_projection(result: Any) -> Dict[str, Any]:
    d = result.to_dict()
    d.pop("plan", None)  # never project the (large) echoed plan object
    return d


def _run_ops(spec: Dict[str, bool]) -> Dict[str, Any]:
    """RUN the kernel over the enabled spec flags; return the report.

    This is the only place a report comes from: computed, never supplied.
    """
    unknown = sorted(set(spec) - set(SPEC_FLAGS))
    if unknown:
        raise ChainError("SPEC_UNKNOWN_FLAG", ",".join(unknown))
    for flag in SPEC_FLAGS:
        if flag not in spec:
            raise ChainError("SPEC_MISSING_FLAG", flag)
        if not isinstance(spec[flag], bool):
            raise ChainError("SPEC_FLAG_NOT_BOOL", flag)

    ops: List[Dict[str, Any]] = []

    if spec["schema_pin"]:
        s = schema.load_khipu_schema()
        ops.append({"schema_pin": {"sha256": schema.schema_sha256(), "top_keys": sorted(s.keys())[:10]}})
    if spec["validate_accept"]:
        r = validate_plan(_VALID_PLAN, source=schema.SOURCE_SYNTHETIC)
        ops.append({"validate_accept": _validation_projection(r)})
    if spec["validate_reject"]:
        r = validate_plan({"decision": "BOGUS"}, source=schema.SOURCE_UNKNOWN)
        proj = {"ok": r.ok, "disposition": r.disposition, "has_reasons": len(r.reasons) > 0}
        ops.append({"validate_reject": proj})
    if spec["specdecode_probe"]:
        probe = specdecode.probe_specdecode()
        keys = ("status", "label", "called", "gpu", "speedup_claim", "energy")
        ops.append({"specdecode_probe": {k: probe[k] for k in keys if k in probe}})
    if spec["estate_static"]:
        estate = kernels.list_estate()
        sc = kernels.selfcheck()
        sc_proj = (
            {k: sc[k] for k in ("ok", "label", "version") if k in sc}
            if isinstance(sc, dict)
            else {"type": type(sc).__name__}
        )
        ops.append({
            "estate_static": {
                "count": len(estate),
                "keys": [e["key"] for e in estate],
                "selfcheck": sc_proj,
            }
        })
    if spec["weight_pins"]:
        try:
            weight_pin("no-such-weight")
            unknown = "NOT_REFUSED"
        except Exception as exc:
            unknown = f"REFUSED:{type(exc).__name__}"
        ops.append({
            "weight_pins": {
                "khipu": weight_pin("khipu").to_dict(),
                "chaski_status": weight_pin("chaski").status,
                "unknown_weight": unknown,
            }
        })
    if spec["serve_targets"]:
        ops.append({
            "serve_targets": {
                "forbidden_forge_lab": is_forbidden_serve_target("SZLHOLDINGS/szl-forge-lab"),
                "allowed_serve_studio": not is_forbidden_serve_target("SZLHOLDINGS/szl-model-inference-lab"),
                "live_targets": list(live_serve_targets()),
            }
        })
    if spec["retired_route"]:
        # The retained legacy import fails closed by construction; the
        # metadata silhouette records the retired route's honest state.
        try:
            live_openai_curl()
            retired = "NOT_REFUSED"
        except Exception as exc:
            retired = f"REFUSED:{type(exc).__name__}"
        meta = openai_shaped_chat()
        lock = recipe.atelier_lock()
        ops.append({
            "retired_route": {
                "live_openai_curl": retired,
                "retired_route_state": meta["live"]["status"],
                "retired_status_code": meta["live"]["status_code"],
                "automatic_forwarding": meta["live"]["automatic_forwarding"],
                "legacy_route_state": lock["legacy_route_state"],
                "gpu_status": lock["gpu"]["status"],
                "gpu_tokens_per_second_claim": lock["gpu"]["attention"]["tokens_per_second"],
            }
        })

    return {"ops": ops}


def make_record(relpath: str, spec: Dict[str, bool]) -> Dict[str, Any]:
    """Build one portability record. The report is COMPUTED by the kernel."""
    if not isinstance(spec, dict):
        raise ChainError("SPEC_TYPE_REFUSED")
    return {
        "kind": CHAIN_KIND,
        "relpath": normalize_relpath(relpath),
        "spec": {flag: bool(spec.get(flag, False)) for flag in SPEC_FLAGS},
        "report": _run_ops(spec),
    }


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seal(links: List[str], head: str, signature: str) -> Dict[str, Any]:
    if signature != UNSIGNED_HONEST:
        raise ChainError("SIGNATURE_MATERIAL_REFUSED", str(signature)[:40])
    return {
        "kind": CHAIN_KIND,
        "seal_algorithm": SEAL_ALGORITHM,
        "signature": UNSIGNED_HONEST,
        "lambda_status": LAMBDA_STATUS,
        "production_admission": PRODUCTION_ADMISSION,
        "link_count": len(links),
        "links": links,
        "head": head,
    }


def build_chain(records: List[Dict[str, Any]], signature: str = UNSIGNED_HONEST) -> Dict[str, Any]:
    """Hash-link canonical record bytes; seal UNSIGNED_HONEST."""
    if not isinstance(records, list) or not records:
        raise ChainError("CHAIN_EMPTY")
    links: List[str] = []
    prev = GENESIS
    for rec in records:
        if not isinstance(rec, dict) or rec.get("kind") != CHAIN_KIND:
            raise ChainError("RECORD_KIND_REFUSED")
        try:
            body = _canonical(rec)
        except ValueError as exc:
            raise ChainError("RECORD_NONFINITE_REFUSED", str(exc)[:120])
        except Exception as exc:
            raise ChainError("RECORD_CANON_REFUSED", str(exc)[:120])
        link = _digest(prev.encode("ascii") + body)
        links.append(link)
        prev = link
    return _seal(links, prev, signature)


def verify_receipts(chain: Dict[str, Any], records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Full parity check: re-link the records, then re-run each kernel spec.

    Returns a parity report. Any mismatch, structural doubt, label upgrade,
    or non-honest signature raises ChainError -- fail closed, never waived.
    """
    if not isinstance(chain, dict) or chain.get("kind") != CHAIN_KIND:
        raise ChainError("CHAIN_KIND_REFUSED")
    if chain.get("signature") != UNSIGNED_HONEST:
        raise ChainError("SIGNATURE_MATERIAL_REFUSED", str(chain.get("signature"))[:40])
    if chain.get("production_admission") != PRODUCTION_ADMISSION:
        raise ChainError("LABEL_UPGRADE_REFUSED", str(chain.get("production_admission"))[:40])
    links = chain.get("links")
    if not isinstance(links, list) or not links:
        raise ChainError("CHAIN_EMPTY")
    if chain.get("link_count") != len(links):
        raise ChainError("CHAIN_COUNT_MISMATCH")
    if chain.get("head") != links[-1]:
        raise ChainError("CHAIN_HEAD_MISMATCH")
    if not isinstance(records, list) or len(records) != len(links):
        raise ChainError("RECORDS_COUNT_MISMATCH")

    rebuilt = build_chain(records, signature=chain["signature"])
    if rebuilt["head"] != chain.get("head") or rebuilt["links"] != chain.get("links"):
        raise ChainError("PARITY_MISMATCH", "sealed links differ from rebuilt links")
    per_record = []
    for rec in records:
        rerun = _run_ops(rec["spec"])
        if _canonical(rerun) != _canonical(rec["report"]):
            raise ChainError("PARITY_MISMATCH", rec.get("relpath", "?"))
        per_record.append({"relpath": rec["relpath"], "parity": "PASS"})
    return {
        "kind": CHAIN_KIND,
        "parity": "PASS",
        "records": per_record,
        "production_admission": PRODUCTION_ADMISSION,
        "lambda_status": LAMBDA_STATUS,
        "signature": UNSIGNED_HONEST,
    }
