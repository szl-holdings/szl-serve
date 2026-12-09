# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 SZL Holdings
"""Read-only health contract for SZL serve.

The payload describes only this local function contract. It is not a
deployment, model, provider, or inference readiness assertion.
"""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version


def health_payload() -> dict[str, str]:
    try:
        package_version = version("szl-serve")
    except PackageNotFoundError:
        package_version = "0.0.0+source"
    return {
        "status": "ok",
        "service": "szl-serve",
        "version": package_version,
        "contract": "szl.wiring.v1",
    }
