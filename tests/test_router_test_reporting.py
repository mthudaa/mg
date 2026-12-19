"""Reporting must fail explicitly and return no pytest result value."""
import importlib.util
from pathlib import Path
import pytest

path = Path(__file__).with_name('test_router_synthetic.py')
spec = importlib.util.spec_from_file_location('synthetic_reporting_contract',path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_success_reporting_returns_none_for_pytest():
    assert module.report('fixture','expected','actual',True) is None


def test_failed_routing_report_cannot_be_ignored():
    with pytest.raises(AssertionError,match='fixture'):
        module.report('fixture','expected','actual',False)
