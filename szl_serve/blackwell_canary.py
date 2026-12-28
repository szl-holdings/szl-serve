# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 SZL Holdings
"""Isolated, opt-in Blackwell canary receipt (szl-serve issue #67).

CPU qualification stays the default and is not changed by this module. The
canary runs only when the caller opts in AND supplies a lease/admission id and
an owner. It never launches a provider, never rents paid compute, and never
downloads weights.

Evidence comes from one of two places:
  * a recorded evidence JSON (--evidence), replayable anywhere, including CI;
  * a live read-only probe of the local host (nvidia-smi, loopback llama-server
    /health and /props, checkpoint file SHA-256) when --live-local is set.

Verdicts: PASS, HOLD, FAIL, NOT_RUN. Missing GPU evidence is HOLD or NOT_RUN,
never PASS. The receipt is hash-sealed (SHA-256 over canonical JSON); it is
unsigned unless a separate signer is applied.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = "szl-serve.blackwell-canary/v1"

PASS, HOLD, FAIL, NOT_RUN = "PASS", "HOLD", "FAIL", "NOT_RUN"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest()
    except OSError:
        return None


def utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def code_hash() -> str:
    """Hash of this module's source bytes: the code that produced the receipt."""
    return sha256_file(Path(__file__).resolve()) or ""


def seal(receipt: Dict[str, Any]) -> Dict[str, Any]:
    body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    receipt["receipt_sha256"] = sha256_bytes(canonical(body))
    return receipt


def verify_receipt(receipt: Dict[str, Any]) -> Tuple[bool, str]:
    """Independent replay: recompute the seal."""
    claimed = receipt.get("receipt_sha256")
    body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    if claimed != sha256_bytes(canonical(body)):
        return False, "receipt_sha256 mismatch (tampered or corrupt)"
    if receipt.get("schema") != SCHEMA:
        return False, "unknown schema"
    return True, "seal verified"


def _run(cmd: List[str], timeout: float = 15.0) -> Optional[str]:
    if not shutil.which(cmd[0]):
        return None
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _loopback_json(url: str, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    if not (url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
        return None  # local only: refuse any non-loopback probe
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read(1 << 20).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


def probe_live_local(endpoint: Optional[str], checkpoint: Optional[str]) -> Dict[str, Any]:
    """Read-only observation of the local GPU host. Starts nothing."""
    ev: Dict[str, Any] = {"source": "live-local-probe", "observed_at": utc()}
    gpu_line = _run([
        "nvidia-smi",
        "--query-gpu=uuid,name,driver_version,temperature.gpu,power.draw,memory.total,memory.used",
        "--format=csv,noheader,nounits",
    ])
    if gpu_line:
        parts = [p.strip() for p in gpu_line.splitlines()[0].split(",")]
        keys = ["uuid", "name", "driver_version", "temperature_c", "power_w", "memory_total_mib", "memory_used_mib"]
        ev["gpu"] = dict(zip(keys, parts))
    else:
        ev["gpu"] = None
    try:
        du = shutil.disk_usage(str(Path.cwd()))
        ev["disk"] = {"path": str(Path.cwd()), "total_bytes": du.total, "free_bytes": du.free}
    except OSError:
        ev["disk"] = None
    if endpoint:
        base = endpoint.rstrip("/")
        health = _loopback_json(base + "/health")
        props = _loopback_json(base + "/props") or {}
        ev["endpoint"] = {
            "url": base,
            "health_ok": bool(health) and health.get("status") == "ok",
            "model_alias": props.get("model_alias"),
            "model_path": props.get("model_path"),
            "build_info": props.get("build_info"),
        }
    if checkpoint:
        p = Path(checkpoint)
        ev["checkpoint"] = {
            "path": str(p),
            "sha256": sha256_file(p),
            "bytes": p.stat().st_size if p.exists() else None,
        }
    return ev


def _check(name: str, verdict: str, detail: str) -> Dict[str, str]:
    return {"name": name, "verdict": verdict, "detail": detail}


def evaluate(evidence: Dict[str, Any], expected_checkpoint_sha256: Optional[str]) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    gpu = evidence.get("gpu")
    if gpu and gpu.get("uuid") and gpu.get("name"):
        blackwell = "blackwell" in str(gpu.get("name", "")).lower()
        checks.append(_check("gpu_identity", PASS if blackwell else HOLD,
                             "%s uuid=%s driver=%s" % (gpu.get("name"), gpu.get("uuid"), gpu.get("driver_version"))))
    else:
        checks.append(_check("gpu_identity", NOT_RUN, "no GPU observation in evidence"))

    endpoint = evidence.get("endpoint") or {}
    if endpoint:
        checks.append(_check("smoke", PASS if endpoint.get("health_ok") is True else FAIL,
                             "endpoint %s health_ok=%s model=%s" % (endpoint.get("url"), endpoint.get("health_ok"),
                                                                     endpoint.get("model_alias"))))
    else:
        checks.append(_check("smoke", NOT_RUN, "no endpoint observation"))

    ckpt = evidence.get("checkpoint") or {}
    actual = ckpt.get("sha256")
    if not actual:
        checks.append(_check("checkpoint_sha", NOT_RUN, "checkpoint bytes not hashed"))
    elif not expected_checkpoint_sha256:
        checks.append(_check("checkpoint_sha", HOLD, "observed %s but no expected SHA pinned" % actual))
    elif actual.lower() == expected_checkpoint_sha256.lower():
        checks.append(_check("checkpoint_sha", PASS, "checkpoint SHA-256 matches pin %s" % actual))
    else:
        checks.append(_check("checkpoint_sha", FAIL,
                             "checkpoint SHA-256 %s != pin %s" % (actual, expected_checkpoint_sha256)))

    parity = evidence.get("cpu_gpu_parity") or {}
    cpu_out, gpu_out = parity.get("cpu_output_sha256"), parity.get("gpu_output_sha256")
    if cpu_out and gpu_out:
        same = cpu_out == gpu_out
        note = parity.get("tolerance_note")
        tolerated = parity.get("tolerance_accepted") is True and isinstance(note, str) and bool(note.strip())
        checks.append(_check("cpu_gpu_parity", PASS if same or tolerated else FAIL,
                             "cpu=%s gpu=%s" % (cpu_out[:16], gpu_out[:16])))
    else:
        checks.append(_check("cpu_gpu_parity", NOT_RUN, "CPU and GPU outputs not both recorded"))

    resume = evidence.get("interruption_resume") or {}
    if resume:
        ok = (resume.get("interrupted") is True and bool(resume.get("resumed_from_sha256"))
              and resume.get("resumed_from_sha256") == resume.get("checkpoint_sha256"))
        checks.append(_check("interruption_resume", PASS if ok else FAIL,
                             "interrupted=%s resumed_from=%s checkpoint=%s" % (
                                 resume.get("interrupted"), resume.get("resumed_from_sha256"),
                                 resume.get("checkpoint_sha256"))))
    else:
        checks.append(_check("interruption_resume", NOT_RUN, "no interruption/resume drill recorded"))

    rollback = evidence.get("rollback") or {}
    if rollback:
        ok = (bool(rollback.get("rollback_checkpoint_sha256"))
              and rollback.get("restored_sha256") == rollback.get("rollback_checkpoint_sha256"))
        checks.append(_check("rollback", PASS if ok else FAIL,
                             "rollback_checkpoint=%s restored=%s" % (rollback.get("rollback_checkpoint_sha256"),
                                                                     rollback.get("restored_sha256"))))
    else:
        checks.append(_check("rollback", NOT_RUN, "no rollback drill recorded"))
    return checks


def overall(checks: List[Dict[str, str]], admitted: bool) -> str:
    if not admitted:
        return NOT_RUN
    verdicts = [c["verdict"] for c in checks]
    if FAIL in verdicts:
        return FAIL
    if HOLD in verdicts or NOT_RUN in verdicts:
        return HOLD
    return PASS


def _admission_reasons(opt_in: bool, admission_id: Optional[str], owner: Optional[str]) -> List[str]:
    reasons: List[str] = []
    if opt_in is not True:
        reasons.append("canary is opt-in; --opt-in not given")
    if not isinstance(admission_id, str) or not admission_id.strip():
        reasons.append("missing lease/admission id")
    if not isinstance(owner, str) or not owner.strip():
        reasons.append("missing admission owner")
    return reasons


def build_receipt(
    *,
    opt_in: bool,
    admission_id: Optional[str],
    owner: Optional[str],
    evidence: Optional[Dict[str, Any]],
    expected_checkpoint_sha256: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    inputs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    reasons = _admission_reasons(opt_in, admission_id, owner)
    admitted = not reasons
    ev = evidence or {}
    checks = evaluate(ev, expected_checkpoint_sha256) if admitted else []

    receipt: Dict[str, Any] = {
        "schema": SCHEMA,
        "issue": "szl-holdings/szl-serve#67",
        "created_at": utc(),
        "opt_in": opt_in is True,
        "admission": {"id": admission_id, "owner": owner, "admitted": admitted, "reasons": reasons},
        "provider_launch": False,
        "paid_compute": False,
        "cpu_defaults_changed": False,
        "gpu": ev.get("gpu"),
        "disk": ev.get("disk"),
        "endpoint": ev.get("endpoint"),
        "evidence_source": ev.get("source"),
        "hashes": {
            "code_sha256": code_hash(),
            "config_sha256": sha256_bytes(canonical(config or {})),
            "input_sha256": sha256_bytes(canonical(inputs or {})),
            "checkpoint_sha256": (ev.get("checkpoint") or {}).get("sha256"),
            "expected_checkpoint_sha256": expected_checkpoint_sha256,
        },
        "checks": checks,
        "signed": False,
    }
    if admitted:
        probe = seal(json.loads(json.dumps(receipt)))
        tampered = json.loads(json.dumps(probe))
        tampered["admission"]["owner"] = "tampered-owner"
        rejected, _ = verify_receipt(tampered)
        checks.append(_check("tamper_rejection", PASS if not rejected else FAIL,
                             "modified sealed receipt rejected" if not rejected
                             else "modified receipt was accepted"))
    receipt["checks"] = checks
    receipt["verdict"] = overall(checks, admitted)
    seal(receipt)
    replay_ok, replay_detail = verify_receipt(json.loads(canonical(receipt).decode("utf-8")))
    receipt["independent_replay"] = {"verdict": PASS if replay_ok else FAIL, "detail": replay_detail}
    seal(receipt)  # cover the replay field too
    return receipt


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="szl_serve.blackwell_canary",
                                 description="Opt-in isolated Blackwell canary receipt. Never launches compute.")
    ap.add_argument("--opt-in", action="store_true")
    ap.add_argument("--admission-id", default=os.environ.get("SZL_CANARY_ADMISSION_ID"))
    ap.add_argument("--owner", default=os.environ.get("SZL_CANARY_OWNER"))
    ap.add_argument("--evidence", help="Recorded evidence JSON (replayable offline).")
    ap.add_argument("--live-local", action="store_true", help="Read-only probe of this host.")
    ap.add_argument("--endpoint", help="Loopback llama-server base URL, e.g. http://127.0.0.1:28320")
    ap.add_argument("--checkpoint", help="Checkpoint/GGUF path to hash (read only).")
    ap.add_argument("--expected-checkpoint-sha256")
    ap.add_argument("--output", default="-")
    args = ap.parse_args(argv)

    evidence: Optional[Dict[str, Any]] = None
    if args.evidence:
        evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    elif args.live_local and not _admission_reasons(args.opt_in, args.admission_id, args.owner):
        evidence = probe_live_local(args.endpoint, args.checkpoint)
    receipt = build_receipt(
        opt_in=args.opt_in,
        admission_id=args.admission_id,
        owner=args.owner,
        evidence=evidence,
        expected_checkpoint_sha256=args.expected_checkpoint_sha256,
        config={"endpoint": args.endpoint, "live_local": bool(args.live_local)},
        inputs={"evidence": args.evidence, "checkpoint": args.checkpoint},
    )
    text = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.output == "-":
        print(text, end="")
    else:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(text, encoding="utf-8")
    return {PASS: 0, HOLD: 3, NOT_RUN: 3, FAIL: 1}[receipt["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
