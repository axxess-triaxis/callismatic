"""Picks the model provider(s) Strands should run on.

The chain now lives in the suite kit, axxess_suite.models (plan step 15), lifted from this file
unchanged:
- With GROQ_API_KEY: Groq's free chain only (gpt-oss-120b, then gpt-oss-20b). Nebius (if
  NEBIUS_API_KEY is set) and Bedrock join after Groq only with the paid opt-in,
  AXXESS_SUITE_PAID_MODELS (CALLISMATIC_PAID_FALLBACK=1 still works as an alias).
- Without it: Bedrock, or Nebius first with Bedrock as the safety net when NEBIUS_API_KEY is set.
Callismatic runs Bedrock in us-west-2, which BEDROCK_REGION still overrides.

Why the numbers are what they are (Groq max_tokens 2000 against its 8,000 tokens a minute free
limit; Nebius 8000 because Nemotron 3 Nano spends tokens on reasoning inside a tool loop, and
FallbackStrategy does not catch MaxTokensReachedException) is in this file's history before the
move, and in axxess_suite.models.
"""

from __future__ import annotations

from axxess_suite.models import (GROQ_BASE_URL, GROQ_DEFAULT_FALLBACK_MODEL_ID, GROQ_DEFAULT_MODEL_ID,
                                 NEBIUS_DEFAULT_BASE_URL, NEBIUS_DEFAULT_MODEL_ID, build_model,
                                 get_nebius_model)
from strands.models import Model

BEDROCK_REGION = "us-west-2"

__all__ = ["BEDROCK_REGION", "GROQ_BASE_URL", "GROQ_DEFAULT_FALLBACK_MODEL_ID", "GROQ_DEFAULT_MODEL_ID",
           "NEBIUS_DEFAULT_BASE_URL", "NEBIUS_DEFAULT_MODEL_ID", "get_model", "get_nebius_model"]


def get_model() -> Model:
    return build_model(bedrock_region=BEDROCK_REGION)
