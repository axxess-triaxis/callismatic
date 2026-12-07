"""The staging template's safety promises: it cannot spend CALL-E quota, cannot
publish to the production STILL bus, and cannot run a production image."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

TEMPLATE = (Path(__file__).resolve().parents[1] / "template.yaml").read_text(encoding="utf-8")


def _code_lines() -> str:
    return "\n".join(line for line in TEMPLATE.splitlines() if not line.lstrip().startswith("#"))


def test_no_call_or_sms_provider_credentials_are_configured():
    variables = _code_lines().split("Variables:")[1].split("Policies:")[0]
    for name in ("CALLE_API_KEY", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "WHATSAPP_ACCESS_TOKEN"):
        assert name not in variables
    assert "GenerateStringKey: ADMIN_API_KEY" in TEMPLATE


def test_bus_parameter_only_accepts_the_staging_bus():
    pattern = re.search(r'AllowedPattern: "(\^arn:aws:events.+?)"', TEMPLATE).group(1).replace("\\\\", "\\")
    assert re.match(pattern, "arn:aws:events:ap-southeast-2:227214487086:event-bus/still-staging")
    assert not re.match(pattern, "arn:aws:events:ap-southeast-2:227214487086:event-bus/still")


class _CfnLoader(yaml.SafeLoader):
    """Reads CloudFormation short-form tags (!Sub, !Ref, ...) as {"Fn::Name": value}."""


def _cfn_tag(loader, suffix, node):
    name = "Ref" if suffix == "Ref" else f"Fn::{suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {name: value}


_CfnLoader.add_multi_constructor("!", _cfn_tag)


def _app_function() -> dict:
    return yaml.load(TEMPLATE, Loader=_CfnLoader)["Resources"]["AppFunction"]["Properties"]


def test_the_function_is_denied_the_production_bus_and_runs_as_staging():
    props = _app_function()
    assert props["Environment"]["Variables"]["AXXESS_SUITE_STAGE"] == "staging"
    statements = [
        statement
        for policy in props["Policies"]
        if isinstance(policy, dict) and "Statement" in policy
        for statement in policy["Statement"]
    ]
    denies = [s for s in statements if s["Effect"] == "Deny"]
    assert denies == [
        {
            "Effect": "Deny",
            "Action": "events:PutEvents",
            "Resource": {"Fn::Sub": "arn:${AWS::Partition}:events:*:${AWS::AccountId}:event-bus/still"},
        }
    ]


def test_image_parameter_only_accepts_a_staging_tag():
    assert 'AllowedPattern: "^.+:staging$"' in TEMPLATE
    assert "callismatic:staging" in TEMPLATE
    assert "callismatic:latest" not in TEMPLATE


def test_no_wildcard_iam_resources_or_em_dashes():
    assert not re.search(r"(Resource|Action):\s*['\"]?\*", TEMPLATE)
    assert "—" not in TEMPLATE
