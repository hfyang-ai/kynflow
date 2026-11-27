import os

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.services.agents import report_agent as ra


class _FakeLLMClient:
    def __init__(self, result: dict) -> None:
        self.result = result

    async def chat_json(self, system_prompt, user_payload):
        return self.result


_INPUT_DATA = {
    "issues": [
        {"number": 1, "title": "修复登录超时", "state": "closed", "closed_at": None},
        {"number": 2, "title": "feat: 支持 GitLab", "state": "open", "closed_at": None},
    ],
    "pull_requests": [
        {
            "number": 12,
            "title": "fix: 修复内存泄漏",
            "state": "closed",
            "merged_at": "2026-11-26",
        },
        {"number": 13, "title": "wip: 重构配置", "state": "open", "merged_at": None},
    ],
    "workflow_runs": [
        {"name": "ci", "conclusion": "failure"},
    ],
    "metrics": {
        "issues": 2,
        "pull_requests": 2,
        "merged_prs": 1,
        "open_prs": 1,
        "failed_ci": 1,
    },
}

_CONTEXT = {
    "repo_id": "1",
    "repo_name": "kynflow/demo",
    "start_date": "2026-11-22",
    "end_date": "2026-11-28",
}


@pytest.mark.asyncio
async def test_run_falls_back_to_template_when_llm_unavailable(monkeypatch):
    monkeypatch.setattr(ra, "LLMClient", lambda **kw: _FakeLLMClient({}))
    result = await ra.ReportAgent().run(_INPUT_DATA, _CONTEXT)
    markdown = result["report_markdown"]

    # 数据事实层仍是确定性模板，LLM 失败不影响生成。
    assert "# kynflow/demo 研发周报" in markdown
    assert "## 数据概览" in markdown
    assert "## 风险与阻塞" in markdown
    assert "- 失败 CI 1 次，建议优先排查重复失败的 workflow。" in markdown
    # 洞察层回退：无「本周摘要」段，下周建议退回通用话术。
    assert "## 本周摘要" not in markdown
    assert "补充关键模块测试覆盖" in markdown


@pytest.mark.asyncio
async def test_run_injects_insights_when_llm_succeeds(monkeypatch):
    monkeypatch.setattr(
        ra,
        "LLMClient",
        lambda **kw: _FakeLLMClient(
            {
                "summary": "本周合并了一个修复内存泄漏的 PR。",
                "risks": "- CI 失败 1 次，建议排查 ci workflow。",
                "next_week": "- 排查 CI 失败。- 推进 feat: 支持 GitLab。",
            }
        ),
    )
    result = await ra.ReportAgent().run(_INPUT_DATA, _CONTEXT)
    markdown = result["report_markdown"]

    assert "## 本周摘要" in markdown
    assert "本周合并了一个修复内存泄漏的 PR。" in markdown
    assert "- CI 失败 1 次，建议排查 ci workflow。" in markdown
    assert "- 排查 CI 失败。- 推进 feat: 支持 GitLab。" in markdown
    # LLM 生效时，回退话术不再出现。
    assert "补充关键模块测试覆盖" not in markdown


@pytest.mark.asyncio
async def test_run_partial_insights_fall_back_per_section(monkeypatch):
    monkeypatch.setattr(
        ra,
        "LLMClient",
        lambda **kw: _FakeLLMClient({"summary": "本周有 1 个合并 PR。"}),
    )
    result = await ra.ReportAgent().run(_INPUT_DATA, _CONTEXT)
    markdown = result["report_markdown"]

    # summary 有值 → 插入摘要段；risks/next_week 为空 → 各自回退。
    assert "## 本周摘要" in markdown
    assert "本周有 1 个合并 PR。" in markdown
    assert "- 失败 CI 1 次，建议优先排查重复失败的 workflow。" in markdown
    assert "补充关键模块测试覆盖" in markdown
