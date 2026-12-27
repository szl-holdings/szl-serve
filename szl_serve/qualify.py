# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 SZL Holdings
"""Read-only, fail-closed qualification of the pinned public serve surface.

The qualifier reads identity and contract documents only.  It never sends an
inference request, never writes to a provider, and never turns transport
success into capability evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from szl_serve.recipe import (
    ATELIER_SERVE_STUDIO,
    FORGE_SOURCE_REVISION,
    KHIPU_BYTES,
    KHIPU_FILENAME,
    KHIPU_LFS_SHA256,
    KHIPU_OPENAI_MODEL_ID,
    KHIPU_REPO,
    KHIPU_REVISION,
    LIVE_SPACE_BASE,
)

SCHEMA = "szl.serve-qualification/v1"
EXPECTED_SOURCE_REPOSITORY = "szl-holdings/szl-forge"
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024
MAX_JSON_NESTING = 64
ENDPOINTS = {
    "build_info": "/api/build-info",
    "identity": "/api/v1/identity",
    "inference_contract": "/.well-known/szl-inference-contract.json",
    "models": "/v1/models",
}


class QualificationReadError(RuntimeError):
    """One bounded public read could not produce an admissible JSON object."""


@dataclass(frozen=True)
class Readback:
    value: Mapping[str, Any]
    final_url: str


Fetcher = Callable[[str, float, int], Readback]


def _same_origin(expected: str, observed: str) -> bool:
    left = urlparse(expected)
    right = urlparse(observed)
    # Credentials in a redirected URL may leak into receipt readback or logs.
    # A host/port match alone does not make URL userinfo admissible.
    return (
        left.username is None
        and left.password is None
        and right.username is None
        and right.password is None
        and (left.scheme.lower(), left.hostname, left.port)
        == (right.scheme.lower(), right.hostname, right.port)
    )


class _SameOriginRedirectHandler(HTTPRedirectHandler):
    """Refuse a cross-origin redirect before urllib follows it."""

    def __init__(self, expected_url: str):
        self.expected_url = expected_url
        super().__init__()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _same_origin(self.expected_url, newurl):
            raise QualificationReadError("CROSS_ORIGIN_REDIRECT")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(request: Request, timeout_seconds: float):
    opener = build_opener(_SameOriginRedirectHandler(request.full_url))
    return opener.open(request, timeout=timeout_seconds)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Do not let the last duplicated evidence field silently win."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise QualificationReadError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise QualificationReadError("NONFINITE_JSON_NUMBER")
    # A nonzero decimal such as 1e-324 must not become a falsely
    # measured zero through IEEE-754 underflow.
    mantissa = value.lower().split("e", 1)[0]
    if number == 0.0 and any(digit in "123456789" for digit in mantissa):
        raise QualificationReadError("UNDERFLOW_JSON_NUMBER")
    return number


def _reject_json_constant(_value: str) -> None:
    raise QualificationReadError("NONFINITE_JSON_NUMBER")


def _response_length(headers, limit: int) -> int | None:
    # RFC 9112: a complete JSON prefix is not a complete HTTP message.
    # Refuse ambiguous framing rather than letting a parser choose a length.
    lengths = headers.get_all("Content-Length") or []
    transfers = headers.get_all("Transfer-Encoding") or []
    if transfers:
        if lengths or len(transfers) != 1 or transfers[0].strip().lower() != "chunked":
            raise QualificationReadError("AMBIGUOUS_RESPONSE_FRAMING")
        return None
    if not lengths:
        return None
    if len(lengths) != 1:
        raise QualificationReadError("AMBIGUOUS_RESPONSE_FRAMING")
    raw = lengths[0].strip(" \t")
    if not raw.isascii() or not raw.isdigit():
        raise QualificationReadError("INVALID_RESPONSE_LENGTH")
    digits = raw.lstrip("0") or "0"
    if len(digits) > len(str(limit)):
        raise QualificationReadError("RESPONSE_TOO_LARGE")
    declared = int(digits)
    if declared > limit:
        raise QualificationReadError("RESPONSE_TOO_LARGE")
    return declared


def _validate_json_text(value: Any) -> None:
    # A bounded byte count is not a nesting bound. Validate before hashing
    # untrusted fields so escaped lone surrogates and deep objects fail closed
    # regardless of the interpreter's recursion limit.
    todo = [(value, 1)]
    while todo:
        node, depth = todo.pop()
        if depth > MAX_JSON_NESTING:
            raise QualificationReadError("INVALID_JSON")
        if isinstance(node, str):
            node.encode("utf-8")
        elif isinstance(node, dict):
            for key, child in node.items():
                key.encode("utf-8")
                todo.append((child, depth + 1))
        elif isinstance(node, list):
            todo.extend((child, depth + 1) for child in node)


def fetch_json(url: str, timeout_seconds: float, max_response_bytes: int) -> Readback:
    """Fetch one bounded JSON object and reject redirects across origins."""

    if (type(timeout_seconds) not in (int, float) or timeout_seconds <= 0
            or timeout_seconds > 30 or not math.isfinite(timeout_seconds)):
        raise ValueError("timeout_seconds must be in (0, 30]")
    if type(max_response_bytes) is not int or max_response_bytes <= 0 or max_response_bytes > 1024 * 1024:
        raise ValueError("max_response_bytes must be in (0, 1048576]")

    request = Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "szl-serve-qualifier/1"},
        method="GET",
    )
    try:
        with _open_url(request, timeout_seconds) as response:  # nosec B310
            final_url = response.geturl()
            if not _same_origin(url, final_url):
                raise QualificationReadError("CROSS_ORIGIN_REDIRECT")
            content_type = response.headers.get_content_type().lower()
            if content_type != "application/json":
                raise QualificationReadError("CONTENT_TYPE_NOT_JSON")
            declared = _response_length(response.headers, max_response_bytes)
            raw = response.read(max_response_bytes + 1)
            if declared is not None and len(raw) != declared:
                raise QualificationReadError("INCOMPLETE_RESPONSE")
    except QualificationReadError:
        raise
    except Exception as exc:
        raise QualificationReadError(f"TRANSPORT_{type(exc).__name__.upper()}") from exc

    if len(raw) > max_response_bytes:
        raise QualificationReadError("RESPONSE_TOO_LARGE")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
            parse_float=_finite_json_float,
        )
        # Validate Unicode scalars and serialization of the bounded document
        # before any raw provider field can reach the receipt's UTF-8 hash.
        _validate_json_text(value)
    except QualificationReadError:
        raise
    except (UnicodeError, ValueError, OverflowError, RecursionError):
        raise QualificationReadError("INVALID_JSON") from None
    if not isinstance(value, dict):
        raise QualificationReadError("JSON_ROOT_NOT_OBJECT")
    return Readback(value=value, final_url=final_url)


def _check(
    name: str,
    expected: Any,
    observed: Any,
    *,
    missing_unknown: bool = False,
) -> dict[str, Any]:
    if observed is None and missing_unknown:
        state = "UNKNOWN"
    else:
        # Python considers 1 == True and 0 == False, which can turn an
        # untyped provider field into false source-integrity evidence.
        state = (
            "OBSERVED"
            if type(observed) is type(expected) and observed == expected
            else "DIVERGENT"
        )
    return {
        "name": name,
        "state": state,
        "expected": expected,
        "observed": observed,
    }


def _path(value: Mapping[str, Any], *parts: str) -> Any:
    current: Any = value
    for part in parts:
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _evaluate(payloads: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    build = payloads["build_info"]
    identity = payloads["identity"]
    contract = payloads["inference_contract"]
    models = payloads["models"]

    model_rows = models.get("data") if isinstance(models.get("data"), list) else []
    # Keep one identity slot for every reported row: a malformed extra row
    # cannot silently disappear and turn an ambiguous list into exact parity.
    model_ids = [row.get("id") if isinstance(row, Mapping) else None for row in model_rows]
    identity_failure_code = (
        identity["failure_code"] if "failure_code" in identity else "__MISSING__"
    )

    checks = [
        _check("build.schema", "szl.build-info/v1", build.get("schema")),
        _check(
            "build.source_repository",
            EXPECTED_SOURCE_REPOSITORY,
            _path(build, "build", "repository"),
            missing_unknown=True,
        ),
        _check("build.state", "OBSERVED", _path(build, "build", "state")),
        _check("build.revision", FORGE_SOURCE_REVISION, _path(build, "build", "revision")),
        _check("identity.schema", "szl.hf-free-inference-identity/v1", identity.get("schema")),
        _check("identity.status", "READY", identity.get("status")),
        _check("identity.space", ATELIER_SERVE_STUDIO, _path(identity, "space", "id")),
        _check("identity.source_integrity", True, _path(identity, "space", "source_integrity")),
        _check("identity.model.repo", KHIPU_REPO, _path(identity, "model", "repo")),
        _check("identity.model.revision", KHIPU_REVISION, _path(identity, "model", "revision")),
        _check("identity.model.file", KHIPU_FILENAME, _path(identity, "model", "file")),
        _check("identity.model.size", KHIPU_BYTES, _path(identity, "model", "size")),
        _check(
            "identity.model.sha256_expected",
            KHIPU_LFS_SHA256,
            _path(identity, "model", "sha256_expected"),
        ),
        _check(
            "identity.model.sha256_loaded",
            KHIPU_LFS_SHA256,
            _path(identity, "model", "sha256_loaded"),
        ),
        _check("identity.failure_code", None, identity_failure_code),
        _check("contract.schema", "szl.inference-contract/v1", contract.get("schema")),
        _check("contract.status", "READY", contract.get("status")),
        _check("contract.model.id", KHIPU_OPENAI_MODEL_ID, _path(contract, "model", "id")),
        _check("contract.model.repo", KHIPU_REPO, _path(contract, "model", "repo")),
        _check("contract.model.revision", KHIPU_REVISION, _path(contract, "model", "revision")),
        _check("contract.model.file", KHIPU_FILENAME, _path(contract, "model", "file")),
        _check("contract.model.size", KHIPU_BYTES, _path(contract, "model", "size")),
        _check("contract.model.sha256", KHIPU_LFS_SHA256, _path(contract, "model", "sha256")),
        _check(
            "contract.model_id",
            KHIPU_OPENAI_MODEL_ID,
            _path(contract, "openai_compatible_subset", "model_id"),
        ),
        _check("models.object", "list", models.get("object")),
        _check("models.ids", [KHIPU_OPENAI_MODEL_ID], model_ids),
    ]
    return sorted(checks, key=lambda item: item["name"])


def _legacy_route_observation(
    payloads: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Observe declarations without testing inference or granting authority.

    The pinned identity checks keep their original meaning. Retirement is
    independent negative evidence, even if another metadata read failed.
    Matching declarations never establish serving readiness.
    """
    method = "POST"
    path = "/v1/chat/completions"
    raw_declarations = {
        "identity": _path(
            payloads.get("identity", {}),
            "runtime", "openai_compatible_subset", "chat_completions",
        ),
        "contract": _path(
            payloads.get("inference_contract", {}),
            "openai_compatible_subset", "chat_completions",
        ),
    }
    declarations: dict[str, Any] = {}
    bound: dict[str, Mapping[str, Any]] = {}
    conflicts: set[str] = set()
    unknown: set[str] = set()
    retirement_observed = False
    fields = ("method", "path", "state", "status_code", "reason_code", "successor")

    for source, raw in raw_declarations.items():
        prefix = source.upper()
        if raw is None:
            declarations[source] = None
            unknown.add(f"{prefix}_DECLARATION_MISSING")
            continue
        if not isinstance(raw, Mapping):
            declarations[source] = {"malformed_type": type(raw).__name__}
            unknown.add(f"{prefix}_DECLARATION_MALFORMED")
            continue
        row = {key: raw[key] for key in fields if key in raw}
        declarations[source] = row
        for key, expected in (("method", method), ("path", path)):
            observed = row.get(key)
            if observed is None:
                unknown.add(f"{prefix}_{key.upper()}_MISSING")
            elif observed != expected:
                conflicts.add(f"{prefix}_{key.upper()}_MISMATCH")
        if row.get("method") != method or row.get("path") != path:
            continue

        bound[source] = row
        state = row.get("state")
        code = row.get("status_code")
        valid_state = isinstance(state, str) and bool(state)
        valid_code = type(code) is int and 100 <= code <= 599
        if state is None:
            unknown.add(f"{prefix}_STATE_MISSING")
        elif not valid_state:
            conflicts.add(f"{prefix}_STATE_MALFORMED")
        if code is None:
            unknown.add(f"{prefix}_STATUS_CODE_MISSING")
        elif not valid_code:
            conflicts.add(f"{prefix}_STATUS_CODE_MALFORMED")

        retired_state = state == "RETIRED"
        retired_code = type(code) is int and code == 410
        retirement_observed = retirement_observed or retired_state or retired_code
        if retired_state and code is not None and not retired_code:
            conflicts.add(f"{prefix}_RETIREMENT_STATUS_CONFLICT")
        if retired_code and state is not None and not retired_state:
            conflicts.add(f"{prefix}_RETIREMENT_STATE_CONFLICT")

        successor = row.get("successor")
        if successor is not None and (not isinstance(successor, str) or not successor):
            conflicts.add(f"{prefix}_SUCCESSOR_MALFORMED")

    if len(bound) == 2:
        for key in ("state", "status_code", "successor"):
            left = bound["identity"].get(key)
            right = bound["contract"].get(key)
            if left is not None and right is not None and left != right:
                conflicts.add(f"DECLARATION_{key.upper()}_DISAGREEMENT")

    complete = len(bound) == 2 and all(
        isinstance(row.get("state"), str) and bool(row["state"])
        and type(row.get("status_code")) is int
        and 100 <= row["status_code"] <= 599
        for row in bound.values()
    )
    if conflicts:
        state = "CONFLICT"
    elif retirement_observed:
        state = "RETIRED"
    elif complete:
        state = "DECLARED"
    else:
        state = "UNKNOWN"
    return {
        "method": method,
        "path": path,
        "state": state,
        "retirement_observed": retirement_observed,
        "declarations": declarations,
        "reason_codes": sorted(conflicts | unknown),
    }


def _canonical_sha256(value: Mapping[str, Any]) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def qualify(
    base_url: str = LIVE_SPACE_BASE,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    observed_at: str | None = None,
    fetcher: Fetcher = fetch_json,
) -> dict[str, Any]:
    """Read all declared surfaces and emit one deterministic qualification receipt."""

    parsed = urlparse(base_url)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not contain URL-embedded credentials")
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("base_url must be an absolute HTTP(S) origin without query or fragment")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    timestamp = observed_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    payloads: dict[str, Mapping[str, Any]] = {}
    reads: list[dict[str, Any]] = []
    for name, path in ENDPOINTS.items():
        url = urljoin(origin + "/", path.lstrip("/"))
        try:
            result = fetcher(url, timeout_seconds, max_response_bytes)
        except QualificationReadError as exc:
            reads.append({"name": name, "url": url, "state": "UNKNOWN", "error": str(exc)})
            continue
        payloads[name] = result.value
        reads.append({"name": name, "url": url, "final_url": result.final_url, "state": "OBSERVED"})

    if len(payloads) == len(ENDPOINTS):
        checks = _evaluate(payloads)
    else:
        missing = sorted(set(ENDPOINTS) - set(payloads))
        checks = [
            {
                "name": f"read.{name}",
                "state": "UNKNOWN",
                "expected": "bounded JSON object",
                "observed": None,
            }
            for name in missing
        ]

    states = {item["state"] for item in checks}
    if "DIVERGENT" in states:
        overall = "DIVERGENT"
    elif "UNKNOWN" in states:
        overall = "UNKNOWN"
    else:
        overall = "OBSERVED"
    receipt: dict[str, Any] = {
        "schema": SCHEMA,
        "observed_at": timestamp,
        "base_url": origin,
        "state": overall,
        "reads": reads,
        "checks": checks,
        "serving_ready": False,
        "serving_state": "NOT_QUALIFIED",
        "legacy_route": _legacy_route_observation(payloads),
        "scope": {
            "mode": "READ_ONLY",
            "provider_write": False,
            "inference_request": False,
            "claims": (
                "identity and declared contract only; not quality, safety, "
                "or production readiness"
            ),
        },
    }
    receipt["receipt_sha256"] = _canonical_sha256(receipt)
    return receipt
