from datetime import UTC, date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.models import Issue, PullRequest, Repository, WorkflowRun
from app.db.session import get_db
from app.schemas.reports import WeeklyReportRequest, WeeklyReportResponse
from app.services.agents.report_agent import (
    ReportAgent,
    collect_report_data,
    persist_weekly_report,
)

router = APIRouter()


def _range_bounds(start_date: date, end_date: date) -> tuple[datetime, datetime]:
    return (
        datetime.combine(start_date, time.min, tzinfo=UTC),
        datetime.combine(end_date, time.max, tzinfo=UTC),
    )


@router.post("/weekly", response_model=WeeklyReportResponse)
async def weekly_report(
    payload: WeeklyReportRequest, db: Session = Depends(get_db)
) -> dict:
    repo = db.get(Repository, payload.repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="未找到仓库")
    start_at, end_at = _range_bounds(payload.start_date, payload.end_date)
    input_data = collect_report_data(db, payload.repo_id, start_at, end_at)
    result = await ReportAgent().run(
        input_data,
        {
            "repo_id": str(payload.repo_id),
            "repo_name": repo.full_name,
            "start_date": str(payload.start_date),
            "end_date": str(payload.end_date),
        },
    )
    persist_weekly_report(
        db,
        payload.repo_id,
        repo.full_name,
        str(payload.start_date),
        str(payload.end_date),
        result["report_markdown"],
    )
    return result


@router.post("/repo-health")
async def repo_health(
    payload: WeeklyReportRequest, db: Session = Depends(get_db)
) -> dict:
    open_issues = (
        db.query(Issue)
        .filter(Issue.repo_id == payload.repo_id, Issue.state == "open")
        .count()
    )
    open_prs = (
        db.query(PullRequest)
        .filter(PullRequest.repo_id == payload.repo_id, PullRequest.state == "open")
        .count()
    )
    failed_ci = (
        db.query(WorkflowRun)
        .filter(
            WorkflowRun.repo_id == payload.repo_id, WorkflowRun.conclusion == "failure"
        )
        .count()
    )
    week_ago = datetime.now(UTC) - timedelta(days=7)
    merged_prs_7d = (
        db.query(PullRequest)
        .filter(
            PullRequest.repo_id == payload.repo_id,
            PullRequest.merged_at.isnot(None),
            PullRequest.merged_at >= week_ago,
        )
        .count()
    )
    return {
        "summary": "仓库健康度基于已同步的 Issue、PR 与 CI 数据估算，建议结合近期失败 CI 与高风险 PR 综合判断。",
        "metrics": {
            "open_issues": open_issues,
            "open_prs": open_prs,
            "failed_ci_runs": failed_ci,
            "merged_prs_7d": merged_prs_7d,
        },
        "risks": ["存在失败 CI，需要排查"] if failed_ci else [],
    }
