import importlib.util
from datetime import datetime, timezone
from pathlib import Path


def report_module():
    path = Path(__file__).resolve().parents[2] / 'tmp' / 'mvb' / 'fill_report.py'
    spec = importlib.util.spec_from_file_location('money_fill_report_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_multi_amount_report_uses_recorded_amount(monkeypatch):
    report = report_module()
    monkeypatch.setattr(report, 'registered_accounts', lambda orders: {'one': {'account'}})
    monkeypatch.setattr(report, 'registered_amounts', lambda orders: {'one': 500_000})
    out = report.report_text({
        'result': '완료', 'paid': 1, 'paid_amount': 500_000, 'multi_buyer': True,
        'orders': ['one'], 'start_balance': {'account': 1_000_000},
        'end_balance': {'account': 1_500_000},
    }, datetime(2026, 12, 7, tzinfo=timezone.utc))
    assert '500,000원' in out and '70,000원' not in out


def test_multi_report_does_not_guess_unknown_amount(monkeypatch):
    report = report_module()
    monkeypatch.setattr(report, 'registered_accounts', lambda orders: {'one': {'account'}})
    monkeypatch.setattr(report, 'registered_amounts', lambda orders: {})
    out = report.report_text({
        'paid': 1, 'paid_amount': 500_000, 'multi_buyer': True, 'orders': ['one'],
        'start_balance': {'account': 1_000_000}, 'end_balance': {'account': 1_500_000},
    }, datetime(2026, 12, 7, tzinfo=timezone.utc))
    assert '금액 확인 불가' in out
