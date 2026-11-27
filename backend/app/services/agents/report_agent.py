from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import Issue, PullRequest, WorkflowRun
from app.services.agents.base import BaseAgent
from app.services.llm.client import LLMClient
from app.services.rag.vector_store import add_document


def _in_window(value: datetime | None, start_at: datetime, end_at: datetime) -> bool:
    if value is None:
        return False
    current = value if value.tzinfo else value.replace(tzinfo=UTC)
    return start_at <= current <= end_at


# 洞察提炼的 system prompt：只产出三段中文洞察（摘要 / 风险 / 下周建议）。
# 关键约束是「只依据输入、引用真实编号」，抑制 LLM 编造不存在的条目。
_INSIGHTS_SYSTEM_PROMPT = (
    "你是研发团队的周报洞察提炼助手。根据给定的仓库活动数据（Issue、PR、CI 运行），"
    "产出一份简洁、可执行的中文洞察。\n"
    "严格约束：\n"
    "1. 只依据输入数据，禁止编造输入中不存在的编号、标题或事实。\n"
    "2. 引用具体条目时使用编号（如 #12），且该编号必须真实出现在输入中。\n"
    "3. 数据为空或几乎没有活动时，如实说明，不要虚构亮点或风险。\n"
    "4. 语言简洁，面向研发团队，避免空泛套话。\n"
    '只输出一个 JSON 对象，格式：{"summary": "...", "risks": "...", "next_week": "..."}\n'
    "- summary：本周摘要，2-3 句，概括本周研发重点与进展。\n"
    "- risks：风险与阻塞，逐条列出；若未发现明显风险则写「未发现明显风险」。\n"
    "- next_week：下周建议，2-4 条针对本周实际内容的具体、可执行建议。"
)

# LLM 洞察失败时的回退话术，保持与原确定性模板一致，确保周报始终可生成。
_FALLBACK_NEXT_WEEK = "- 补充关键模块测试覆盖。\n- 对高风险 PR 提前拆分 Review。"


def collect_report_data(
    db: Session, repo_id: Any, start_at: datetime, end_at: datetime
) -> dict[str, Any]:
    """读取 Issue / PR / WorkflowRun 三张表，按时间窗口过滤并组装周报输入。

    两个周报入口（REST 路由 ``/api/reports/weekly`` 与对话工具
    ``report_agent.generate_weekly_report``）共用此函数，避免过滤与字段挑选逻辑重复。
    """
    issues = db.query(Issue).filter(Issue.repo_id == repo_id).all()
    prs = db.query(PullRequest).filter(PullRequest.repo_id == repo_id).all()
    runs = db.query(WorkflowRun).filter(WorkflowRun.repo_id == repo_id).all()

    scoped_issues = [
        item
        for item in issues
        if any(
            _in_window(value, start_at, end_at)
            for value in (item.created_at, item.updated_at, item.closed_at)
        )
    ]
    scoped_prs = [
        item
        for item in prs
        if any(
            _in_window(value, start_at, end_at)
            for value in (item.created_at, item.updated_at, item.merged_at)
        )
    ]
    scoped_runs = [
        item
        for item in runs
        if any(
            _in_window(value, start_at, end_at)
            for value in (item.created_at, item.updated_at)
        )
    ]
    merged_prs = [item for item in scoped_prs if item.merged_at]
    open_prs = [item for item in scoped_prs if item.state == "open"]
    failed_ci = [item for item in scoped_runs if item.conclusion == "failure"]

    return {
        "issues": [
            {
                "number": item.number,
                "title": item.title,
                "state": item.state,
                "closed_at": item.closed_at,
            }
            for item in scoped_issues
        ],
        "pull_requests": [
            {
                "number": item.number,
                "title": item.title,
                "state": item.state,
                "merged_at": item.merged_at,
            }
            for item in scoped_prs
        ],
        "workflow_runs": [
            {"name": item.name, "conclusion": item.conclusion} for item in scoped_runs
        ],
        "metrics": {
            "issues": len(scoped_issues),
            "pull_requests": len(scoped_prs),
            "merged_prs": len(merged_prs),
            "open_prs": len(open_prs),
            "failed_ci": len(failed_ci),
        },
    }


def persist_weekly_report(
    db: Session,
    repo_id: Any,
    repo_name: str,
    start_date: str,
    end_date: str,
    markdown: str,
    *,
    commit: bool = True,
    source: str | None = None,
) -> None:
    """把生成的周报归档到文档表（direct 模式，不参与语义检索）。

    ``source`` 用于区分来源（如 ``"chat"`` 表示对话工具触发），仅作标记。
    """
    title = f"研发周报 {start_date} - {end_date}"
    metadata: dict[str, Any] = {
        "display_title": title,
        "start_date": start_date,
        "end_date": end_date,
        "repo_name": repo_name,
        "generated_at": datetime.now(UTC).isoformat(),
    }
    if source:
        metadata["source"] = source
    add_document(
        db,
        repo_id,
        "weekly_report",
        None,
        title,
        markdown,
        metadata,
        commit=commit,
    )


def _compact_for_llm(input_data: dict[str, Any]) -> dict[str, Any]:
    """把周报输入压缩成纯 JSON 可序列化、且聚焦「标题」的形式。

    ``collect_report_data`` 里的 ``closed_at``/``merged_at`` 是 ``datetime`` 对象，
    无法直接 ``json.dumps``；这里只保留 LLM 洞察真正需要的字段（编号 + 标题 +
    状态），并去掉时间对象。
    """
    return {
        "issues": [
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "state": item.get("state"),
            }
            for item in input_data.get("issues", [])
        ],
        "pull_requests": [
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "state": item.get("state"),
                "merged": bool(item.get("merged_at")),
            }
            for item in input_data.get("pull_requests", [])
        ],
        "workflow_runs": [
            {"name": item.get("name"), "conclusion": item.get("conclusion")}
            for item in input_data.get("workflow_runs", [])
        ],
        "metrics": input_data.get("metrics", {}),
    }


async def generate_insights(
    input_data: dict[str, Any], repo_name: str, date_range: str
) -> dict[str, str]:
    """用 LLM 从已过滤的活动数据提炼「摘要 / 风险 / 下周建议」三段洞察。

    失败回退：``LLMClient.chat_json`` 在无 API key、超时或输出异常时返回空 dict，
    此处相应字段回退为空字符串，由 ``ReportAgent.run`` 决定退回确定性话术。
    """
    client = LLMClient(
        json_timeout_seconds=60, json_max_tokens=1200, json_fast_review=True
    )
    result = await client.chat_json(
        _INSIGHTS_SYSTEM_PROMPT,
        {
            "repo_name": repo_name,
            "date_range": date_range,
            **_compact_for_llm(input_data),
        },
    )
    return {
        "summary": str(result.get("summary") or "").strip(),
        "risks": str(result.get("risks") or "").strip(),
        "next_week": str(result.get("next_week") or "").strip(),
    }


def _numbered(items: list[dict[str, Any]], limit: int) -> str:
    """把条目编号拼成 ``#1, #2...``，超出 ``limit`` 时附加剩余条数提示。"""
    shown = ", ".join(f"#{item.get('number')}" for item in items[:limit])
    if not shown:
        return "暂无"
    remaining = len(items) - limit
    if remaining > 0:
        shown += f"（另有 {remaining} 条未展示）"
    return shown


def _bullet(items: list[dict[str, Any]], limit: int, fallback: str) -> str:
    """把条目渲染成 ``- #n title`` 列表，超出 ``limit`` 时附加剩余条数提示。

    空列表返回 ``fallback``。
    """
    if not items:
        return fallback
    lines = [f"- #{item.get('number')} {item.get('title')}" for item in items[:limit]]
    remaining = len(items) - limit
    if remaining > 0:
        lines.append(f"- （另有 {remaining} 条未展示）")
    return "\n".join(lines)


class ReportAgent(BaseAgent):
    name = "report_agent"
    description = "根据仓库活动生成工程周报。"

    # ReportAgent 是确定性模板生成：数据由调用方过滤后经 input_data 传入，
    # run() 不自主调用任何工具，因此这里不声明工具列表。
    available_tools: list[str] = []

    async def run(
        self, input_data: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        issues = input_data.get("issues", [])
        prs = input_data.get("pull_requests", [])
        ci_runs = input_data.get("workflow_runs", [])
        metrics = input_data.get("metrics", {})
        failed_ci = [run for run in ci_runs if run.get("conclusion") == "failure"]
        merged_prs = [pr for pr in prs if pr.get("merged_at")]
        open_prs = [pr for pr in prs if pr.get("state") == "open"]
        closed_issues = [issue for issue in issues if issue.get("state") == "closed"]
        repo_name = (
            context.get("repo_name") or f"Repo {context.get('repo_id', '')}".strip()
        )
        date_range = (
            f"{context.get('start_date', '')} 至 {context.get('end_date', '')}".strip()
        )

        merged_pr_numbers = _numbered(merged_prs, limit=8)
        closed_issue_numbers = _numbered(closed_issues, limit=8)
        open_pr_body = _bullet(open_prs, limit=5, fallback="- 暂无 Open PR。")
        attention_pr_body = _bullet(prs, limit=5, fallback="")
        failed_ci_lines = [
            f"- {run.get('name')}: {run.get('conclusion')}" for run in failed_ci[:5]
        ]
        if len(failed_ci) > 5:
            failed_ci_lines.append(f"- （另有 {len(failed_ci) - 5} 条未展示）")
        failed_ci_body = "\n".join(failed_ci_lines)

        insights = await generate_insights(input_data, repo_name, date_range)

        # 风险与阻塞：LLM 生成失败时回退到确定性话术。
        if insights["risks"]:
            risks_section = insights["risks"]
        else:
            risks_section = (
                f"- 失败 CI {len(failed_ci)} 次，建议优先排查重复失败的 workflow。\n"
                + ("- 本期没有同步到失败 CI。" if not failed_ci else "")
            )

        # 下周建议：LLM 生成失败时回退到通用话术。
        next_week_section = insights["next_week"] or _FALLBACK_NEXT_WEEK

        sections: list[str] = [
            f"# {repo_name} 研发周报\n\n> 时间范围：{date_range}",
            (
                "## 数据概览\n"
                f"- Issues：{metrics.get('issues', len(issues))} 个\n"
                f"- PRs：{metrics.get('pull_requests', len(prs))} 个，其中 Merged PR "
                f"{metrics.get('merged_prs', len(merged_prs))} 个，Open PR "
                f"{metrics.get('open_prs', len(open_prs))} 个\n"
                f"- 失败 CI：{metrics.get('failed_ci', len(failed_ci))} 次"
            ),
        ]
        if insights["summary"]:
            sections.append(f"## 本周摘要\n{insights['summary']}")
        sections.append(
            "## 本周完成\n"
            f"- 合并 PR {len(merged_prs)} 个：{merged_pr_numbers}。\n"
            f"- 关闭 Issue {len(closed_issues)} 个：{closed_issue_numbers}。"
        )
        sections.append(
            "## 进行中\n"
            f"- 当前仍有 {len(open_prs)} 个 Open PR 需要跟进。\n{open_pr_body}"
        )
        sections.append(f"## 风险与阻塞\n{risks_section}")
        sections.append(f"## 需要关注的 PR\n{attention_pr_body}")
        sections.append(f"## 失败 CI\n{failed_ci_body}")
        sections.append(f"## 下周建议\n{next_week_section}")

        markdown = "\n\n".join(sections) + "\n"
        return {"report_markdown": markdown}
