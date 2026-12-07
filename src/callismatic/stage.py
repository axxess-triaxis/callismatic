"""Callismatic's stage, through the suite's one switch (axxess_suite.stage, plan step 16).

AXXESS_SUITE_STAGE (development, staging or production) decides. Until every deployment sets it,
the old CALLISMATIC_STAGE is read when AXXESS_SUITE_STAGE is unset: the staging stack's generated
secret still carries CALLISMATIC_STAGE=staging, and changing that secret's template would
regenerate it (and its admin key).

The production function was deployed by hand and sets neither, so it reads as development. That
is why the production-bus check below runs only on an explicit staging stage: run in development,
it would refuse production's own bus.
"""

from __future__ import annotations

import os

from axxess_suite.registry import registry, require_not_production
from axxess_suite.stage import StageError, current_stage

SUITE_ENV = "AXXESS_SUITE_STAGE"
LEGACY_ENV = "CALLISMATIC_STAGE"
BUS_ENV = "STILL_EVENT_BUS_ARN"


def stage() -> str:
    """development, staging or production."""
    if os.environ.get(SUITE_ENV, "").strip():
        return current_stage()
    legacy = os.environ.get(LEGACY_ENV, "").strip().lower()
    if not legacy:
        return current_stage()
    spec = registry()["stage"]
    value = spec["aliases"].get(legacy, legacy)
    if value not in spec["values"]:
        raise StageError(f"{LEGACY_ENV}={legacy!r} is not one of {', '.join(spec['values'])}")
    return value


def is_staging() -> bool:
    return stage() == "staging"


def check_staging_config() -> None:
    """On staging, refuse to start if the STILL bus (or another configured target) is production's."""
    if is_staging():
        require_not_production("staging", **{BUS_ENV: os.environ.get(BUS_ENV)})
