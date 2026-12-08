import pytest
from axxess_suite.registry import ProductionIdentifierError
from axxess_suite.stage import StageError

from callismatic import stage

PROD_BUS = "arn:aws:events:ap-southeast-2:227214487086:event-bus/still"
STAGING_BUS = "arn:aws:events:ap-southeast-2:227214487086:event-bus/still-staging"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("AXXESS_SUITE_STAGE", "CALLISMATIC_STAGE", "STILL_EVENT_BUS_ARN"):
        monkeypatch.delenv(name, raising=False)


def test_unset_is_development():
    assert stage.stage() == "development"
    assert not stage.is_staging()


def test_the_suite_switch_decides(monkeypatch):
    monkeypatch.setenv("AXXESS_SUITE_STAGE", "staging")
    assert stage.is_staging()
    monkeypatch.setenv("CALLISMATIC_STAGE", "production")  # ignored while the suite switch is set
    assert stage.stage() == "staging"


def test_the_old_variable_is_read_when_the_suite_switch_is_unset(monkeypatch):
    monkeypatch.setenv("CALLISMATIC_STAGE", "Staging")
    assert stage.stage() == "staging"
    monkeypatch.setenv("CALLISMATIC_STAGE", "prod")
    assert stage.stage() == "production"
    monkeypatch.setenv("CALLISMATIC_STAGE", "qa")
    with pytest.raises(StageError):
        stage.stage()


def test_staging_refuses_the_production_bus(monkeypatch):
    monkeypatch.setenv("AXXESS_SUITE_STAGE", "staging")
    monkeypatch.setenv("STILL_EVENT_BUS_ARN", PROD_BUS)
    with pytest.raises(ProductionIdentifierError):
        stage.check_staging_config()
    monkeypatch.setenv("STILL_EVENT_BUS_ARN", STAGING_BUS)
    stage.check_staging_config()


def test_the_unlabelled_production_function_is_not_stopped(monkeypatch):
    # Production was deployed by hand with neither stage variable and publishes to the
    # production bus. Unset reads as development, and the check must not refuse it.
    monkeypatch.setenv("STILL_EVENT_BUS_ARN", PROD_BUS)
    stage.check_staging_config()
