"""report_agent.generate_weekly_report 工具：生成研发周报。"""

from typing import Any

from pydantic import BaseModel, ConfigDict

from app.services.agents.report_agent import (
    ReportAgent,
    collect_report_data,
    persist_weekly_report,
)
from app.tools.context import ToolContext
from app.tools.helpers import _date_window_from_context
from app.tools.repo_health import repo_health_tool


class GenerateReportParams(BaseModel):
    """report_agent.generate_weekly_report 内部自行读取仓库数据，不接受输入参数。"""

    model_config = ConfigDict(extra="allow")


async def generate_report_tool(
    ctx: ToolContext, input_data: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    if ctx.repo is None:
        return await repo_health_tool(ctx, input_data, context)
    start_at, end_at = _date_window_from_context(context)
    report_input = collect_report_data(ctx.db, ctx.repo.id, start_at, end_at)
    result = await ReportAgent().run(
        report_input,
        {
            "repo_id": str(ctx.repo.id),
            "repo_name": ctx.repo.full_name,
            "start_date": start_at.date().isoformat(),
            "end_date": end_at.date().isoformat(),
        },
    )
    persist_weekly_report(
        ctx.db,
        ctx.repo.id,
        ctx.repo.full_name,
        start_at.date().isoformat(),
        end_at.date().isoformat(),
        result["report_markdown"],
        commit=False,
        source="chat",
    )
    return {
        "route": "weekly_report",
        "tool_calls": [
            {
                "tool_name": "report_agent.generate_weekly_report",
                "arguments": {"repo_id": str(ctx.repo.id)},
                "status": "success",
            }
        ],
        "answer": result["report_markdown"],
        "citations": [
            {"type": "repository", "id": str(ctx.repo.id), "title": ctx.repo.full_name}
        ],
    }
