"""수리 경로 모델·강도 고정(사용자 2026-12-05): Claude Code Sonnet 5.5 우선, Codex gpt-6.1-terra 대체, high 이하."""

import json
from types import SimpleNamespace

import pytest

from samba_agent.repair import policy
from samba_agent.repair.agent import ScriptRepairer
from samba_agent.repair.api import credentials
from samba_agent.repair.tiers import TieredOperator, TieredRepairer


def request_args(call):
    return {
        'call': call,
        'name': 'snapshot',
        'args': {},
        'goal': 'read current price',
        'problem': 'missing value',
        'last_output': '',
        'current': None,
        'validate': lambda out: None if out.get('price') == 42 else 'wrong price',
    }


def test_effort_never_exceeds_high():
    assert [policy.repair_effort(x) for x in ('low', 'medium', 'high')] == ['low', 'medium', 'high']
    assert [policy.repair_effort(x) for x in ('xhigh', 'max', '', 'bogus')] == ['high'] * 4


def test_tier_order_and_models_ignore_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setattr(
        'samba_agent.repair.tiers.env_value',
        lambda name: 'gpt-6.1-sol' if name == 'SAMBA_REPAIR_CODEX_MODEL' else '',
    )
    chain = TieredRepairer(root=tmp_path, timeout_s=60, claude_model='claude-opus-5-5')
    first, second = chain.tiers
    assert (first.api_provider, first.model) == ('claude_code', 'claude-sonnet-5-5')
    assert (second.api_provider, second.model) == ('codex_sdk', 'gpt-6.1-terra')
    assert first.effort == second.effort == 'high'


def test_claude_code_tier_needs_no_api_key():
    assert credentials('claude_code') == ('', '')


def test_claude_code_path_passes_pinned_model_and_effort_to_cli_options():
    seen = []

    async def query(*, prompt, options):
        seen.append(options)
        return
        yield  # async generator

    repairer = ScriptRepairer(
        model='claude-opus-5-5', api_provider='claude_code', query_fn=query, timeout_s=10
    )
    repairer.repair(**request_args(lambda *a: '{}'))
    assert len(seen) == 1
    assert seen[0].model == 'claude-sonnet-5-5'
    assert seen[0].effort == 'high'
    assert seen[0].tools == []  # 내장 도구 전부 끔(기존 보호 유지)
    assert 'mcp__repair__run_js' in seen[0].allowed_tools


def test_plain_repairer_without_tiers_is_pinned_too():
    repairer = ScriptRepairer(model='claude-opus-5-5')
    assert (repairer.model, repairer.effort) == ('claude-sonnet-5-5', 'high')


def test_codex_sdk_gets_terra_and_high_everywhere(monkeypatch):
    configs, starts, runs = [], [], []
    actions = [{'tool': 'test_script', 'arguments': {'code': 'return {price:42}', 'reason': None}}]

    class Client:
        def __init__(self, config):
            configs.append(config)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def account(self):
            return SimpleNamespace(
                model_dump=lambda **k: {
                    'account': {'email': 'sbk0674@gmail.com', 'type': 'chatgpt'}
                }
            )

        async def thread_start(self, **kwargs):
            starts.append(kwargs)
            return self

        async def run(self, prompt, **kwargs):
            runs.append(kwargs)
            return SimpleNamespace(final_response=json.dumps(actions.pop(0)))

    monkeypatch.setattr('samba_agent.repair.codex_sdk.AsyncCodex', Client)
    result = ScriptRepairer(api_provider='codex_sdk', model='gpt-6.1-sol').repair(
        **request_args(lambda *a: '{"price":42}')
    )
    assert result.status == 'fixed'
    assert starts[0]['model'] == 'gpt-6.1-terra'
    assert runs[0]['effort'] == 'high'
    overrides = configs[0].config_overrides
    assert 'model="gpt-6.1-terra"' in overrides
    assert 'model_reasoning_effort="high"' in overrides


def test_operator_is_not_touched_by_repair_policy(monkeypatch, tmp_path):
    monkeypatch.setattr('samba_agent.repair.tiers.env_value', lambda name: 'gpt-6.1-sol')
    operator = TieredOperator(root=tmp_path, timeout_s=60, claude_model='claude-opus-5-5')
    assert [(t.api_provider, t.model) for t in operator.tiers] == [
        ('claude_code', 'claude-opus-5-5'),
        ('codex_sdk', 'gpt-6.1-sol'),
    ]


def test_operator_first_tier_uses_claude_code_without_api_key(monkeypatch, tmp_path):
    # API 키가 없어도 1차 Claude Code 판단이 건너뛰어지지 않아야 한다(2026-12-07 credential_blocked 202회)
    from samba_agent.operator.agent import Verdict

    monkeypatch.setattr('samba_agent.repair.tiers.env_value', lambda name: '')
    monkeypatch.setattr('samba_agent.repair.api.env_value', lambda name: '')
    operator = TieredOperator(root=tmp_path, timeout_s=60, claude_model='claude-opus-5-5')
    seen = []
    for tier in operator.tiers:
        tier.judge = lambda _t=tier, **kw: (seen.append(_t.api_provider), Verdict('retry', 'ok'))[1]
    verdict = operator.judge(call=None, ctx={})
    assert verdict.action == 'retry'
    assert seen == ['claude_code']
    assert 'credential_blocked' not in (tmp_path / 'logs' / 'repair-tiers.jsonl').read_text(
        encoding='utf-8'
    )


def test_gift_screen_repair_is_pinned():
    from samba_agent.ops.ssg_gift_repair import GiftScreenRepairer

    repairer = GiftScreenRepairer(model='claude-opus-5-5')
    assert (repairer.model, repairer.effort) == ('claude-sonnet-5-5', 'high')


@pytest.mark.parametrize('name', ['DEFAULT_REPAIR_MODEL'])
def test_defaults_are_sonnet(name):
    from samba_agent.repair import agent
    from samba_agent.settings import Settings

    assert getattr(agent, name) == 'claude-sonnet-5-5'
    assert Settings.model_fields['repair_model'].default == 'claude-sonnet-5-5'
