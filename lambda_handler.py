"""Lambda entrypoint for the deployed Callismatic app (web.py).

Secrets come from AWS Secrets Manager (secret name in the CALLISMATIC_SECRET_ARN
environment variable, set at function creation -- not itself a secret, just a
pointer), fetched once at cold start and written into os.environ so every existing
module (models.py, tools.py, crm_sheets.py, etc.) keeps reading os.environ exactly
as it already does -- nothing about their code changes for this to work. The loading
itself is the suite kit's axxess_suite.secrets (plan step 16), lifted from this file.

On staging, the function then refuses to start if its STILL bus is production's
(callismatic.stage.check_staging_config).

The Google service account key can't be a local file path in Lambda's read-only
filesystem outside /tmp, so its JSON content (GOOGLE_SERVICE_ACCOUNT_JSON in the
secret) is written at cold start into a private temporary directory (mode 0700,
from tempfile.mkdtemp) under /tmp, and GOOGLE_SERVICE_ACCOUNT_FILE is pointed at it.
"""

from __future__ import annotations

import os
import tempfile

from axxess_suite.secrets import load_json_secret_into_env
from mangum import Mangum

from callismatic.stage import check_staging_config


def _bootstrap_secrets() -> None:
    # /var/task (Lambda's deployment package) is read-only at runtime; only /tmp is
    # writable. See callismatic/paths.py for why this matters -- confirmed by a real
    # deployment failure (a read-only-filesystem error on the first live triage test),
    # not assumed up front.
    os.environ.setdefault("CALLISMATIC_DATA_DIR", "/tmp/callismatic-data")

    # No ARN is a local/dev run: .env / already-set env vars are used instead.
    secret_arn = os.environ.get("CALLISMATIC_SECRET_ARN", "").strip()
    if not secret_arn:
        return
    # The key file goes in a directory only this process's user can read (mkdtemp is 0700),
    # never at a fixed, guessable path in the shared temp directory.
    key_file = os.path.join(tempfile.mkdtemp(prefix="callismatic-"), "service-account.json")
    load_json_secret_into_env(
        secret_arn,
        file_keys={"GOOGLE_SERVICE_ACCOUNT_JSON": ("GOOGLE_SERVICE_ACCOUNT_FILE", key_file)},
    )


_bootstrap_secrets()
check_staging_config()

from callismatic.web import app  # noqa: E402 -- must come after secrets are in os.environ

_http_handler = Mangum(app)


def handler(event, context):
    # Outbound agent calls (2026-11-13): /api/outbound-calls answers AXXESS at once and invokes this
    # function again asynchronously with the job, because a phone call outlasts an HTTP request.
    # Only an IAM principal allowed to invoke the function can send this shape.
    if isinstance(event, dict) and "callismatic_outbound_job" in event:
        from callismatic.outbound import OutboundCallRequest, run_outbound_job

        return run_outbound_job(OutboundCallRequest.model_validate(event["callismatic_outbound_job"]))
    return _http_handler(event, context)
