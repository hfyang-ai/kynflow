"""code.* 工具：基于 tree-sitter 符号表（code_symbols）的符号级查询。

只做「查符号」类工具，不做「追调用链」类工具。可靠性最高的数据是 code_symbols
的 path/name/kind/start_line/end_line——直接来自 tree-sitter 精确产出，无推断。

- code.read_symbol(path, name)：返回单个符号的完整函数体（按 start/end 行号切片）。
- code.outline(path, offset, limit)：返回文件的符号地图，按 offset/limit 分页。
- code.find_symbol(name)：跨文件按符号名查找，单次最多 20 条并标记 truncated。
- code.pr_changed_symbols(pr_number)：PR 变更文件内的符号清单（touched-file 近似），
  单次最多 40 条。

符号清单类工具都返回 JSON，一旦被投影层按 token 预算裁剪就是非法 JSON，因此
条数上限必须在工具层保证（见 OUTLINE_PAGE_SIZE / FIND_SYMBOL_MAX_ROWS /
PR_CHANGED_MAX_ROWS），而不是依赖下游截断。

read_symbol 返回 ``read_range``，供 ChatAgent 记录 read_coverage，避免后续
read_file 重复读取同一区间。

同名符号（如两个类各有一个 ``run``）用 ``Class.run`` 限定名消歧：符号的
``parent`` 由解析器写入 ``meta["parent"]``，这里在 Python 层过滤，不依赖 JSON 查询。
"""

import asyncio
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import selectinload

from app.db.models import CodeSymbol, PullRequest
from app.services.code_analysis import _git_text
from app.services.code_graph import query_pr_symbols
from app.tools.context import ToolContext
from app.tools.workspace import (
    _read_workspace_text,
    _workspace_path,
    _workspace_relative,
    _workspace_root,
)

# 单个符号体最多返回的行数，超出截断并提示续读，避免超大符号抵消「省 token」收益。
SYMBOL_MAX_LINES = 300
OUTLINE_PAGE_SIZE = 40
FIND_SYMBOL_MAX_ROWS = 20
PR_CHANGED_MAX_ROWS = 40


class ReadSymbolParams(BaseModel):
    model_config = ConfigDict(extra="allow")

    path: str = Field(min_length=1, description="相对工作区的文件路径")
    name: str = Field(
        min_length=1,
        description="符号名，支持 Class.method 限定名；同名符号必须用限定名或 kind 消歧",
    )
    kind: str | None = Field(default=None, description="符号类型，用于同名符号消歧")
    pr_number: int | None = Field(
        default=None, description="指定 PR 快照，默认主分支快照"
    )


class OutlineParams(BaseModel):
    model_config = ConfigDict(extra="allow")

    path: str = Field(min_length=1, description="相对工作区的文件路径")
    offset: int = Field(
        default=0, ge=0, description="从第几个符号开始返回，用于分页续读"
    )
    limit: int = Field(
        default=OUTLINE_PAGE_SIZE,
        ge=1,
        # 上界放宽到 200 是为了不把超限变成校验错误（那会浪费模型一步）；
        # 工具内部会 clamp 到 OUTLINE_PAGE_SIZE，避免整份 JSON 超出观测预算。
        le=200,
        description=f"本次最多返回多少个符号，上限 {OUTLINE_PAGE_SIZE}",
    )
    pr_number: int | None = Field(
        default=None, description="指定 PR 快照，默认主分支快照"
    )


class FindSymbolParams(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(
        min_length=1,
        description="符号名；exact 模式支持 Class.method 限定名，prefix/contains 按字面前缀/子串匹配",
    )
    kind: str | None = Field(default=None, description="符号类型过滤")
    match: Literal["exact", "prefix", "contains"] = Field(
        default="exact",
        description="匹配方式：exact 精确匹配（默认）/ prefix 前缀匹配 / contains 子串匹配。prefix 与 contains 大小写敏感。",
    )
    limit: int = Field(default=20, ge=1, description="最多返回条数")
    pr_number: int | None = Field(
        default=None, description="指定 PR 快照，默认主分支快照"
    )


class PrChangedSymbolsParams(BaseModel):
    model_config = ConfigDict(extra="allow")

    pr_number: int = Field(ge=1, description="PR 编号")
    limit: int = Field(default=50, ge=1, description="最多返回符号条数")


def _no_repo() -> dict[str, Any]:
    return {
        "route": "code_symbol",
        "tool_calls": [],
        "answer": "当前会话未关联仓库，无法查询代码符号。",
        "citations": [],
    }


def _symbol_parent(symbol: CodeSymbol) -> str | None:
    """符号所属的类级容器名（``meta["parent"]``），顶层符号返回 None。"""
    meta = symbol.meta if isinstance(symbol.meta, dict) else {}
    parent = meta.get("parent")
    return str(parent) if parent else None


def _split_qualified(name: str) -> tuple[str | None, str]:
    """``"Class.method"`` → ``("Class", "method")``；无点号时 parent 为 None。"""
    parent, _, leaf = name.rpartition(".")
    if not parent or not leaf:
        return None, name
    return parent, leaf


def _qualified_name(symbol: CodeSymbol) -> str:
    parent = _symbol_parent(symbol)
    return f"{parent}.{symbol.name}" if parent else symbol.name


def _symbol_rows(
    ctx: ToolContext,
    *,
    path: str | None = None,
    name: str | None = None,
    kind: str | None = None,
    pr_number: int | None = None,
    limit: int = 100,
    name_match: Literal["exact", "prefix", "contains"] = "exact",
) -> list[CodeSymbol]:
    query = ctx.db.query(CodeSymbol).filter(CodeSymbol.repo_id == ctx.repo.id)
    if pr_number is not None:
        query = query.filter(CodeSymbol.pr_number == pr_number)
    else:
        query = query.filter(CodeSymbol.pr_id.is_(None))
    if path:
        query = query.filter(CodeSymbol.path == path)
    if name:
        # prefix/contains 走 startswith/contains（自动转义 %/_），exact 走 ==。
        if name_match == "prefix":
            query = query.filter(CodeSymbol.name.startswith(name))
        elif name_match == "contains":
            query = query.filter(CodeSymbol.name.contains(name))
        else:
            query = query.filter(CodeSymbol.name == name)
    if kind:
        query = query.filter(CodeSymbol.kind == kind)
    return (
        query.order_by(CodeSymbol.path.asc(), CodeSymbol.start_line.asc())
        .limit(limit)
        .all()
    )


def _symbol_brief(symbol: CodeSymbol) -> dict[str, Any]:
    brief: dict[str, Any] = {
        "path": symbol.path,
        "name": symbol.name,
        "kind": symbol.kind,
        "start": symbol.start_line,
        "end": symbol.end_line,
    }
    parent = _symbol_parent(symbol)
    if parent:
        # 同时给限定名，模型可以直接拿它回填 code.read_symbol 的 name。
        brief["parent"] = parent
        brief["qualified"] = f"{parent}.{symbol.name}"
    return brief


def _numbered_lines(lines: list[str], start: int, end: int) -> str:
    return "\n".join(
        f"{line_number}: {lines[line_number - 1]}"
        for line_number in range(start, end + 1)
    )


async def read_symbol_tool(
    ctx: ToolContext, input_data: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    if ctx.repo is None:
        return _no_repo()
    params = ReadSymbolParams.model_validate(input_data)
    workspace_root = _workspace_root(ctx.repo)
    file_path = _workspace_path(workspace_root, params.path)
    relative = _workspace_relative(file_path, workspace_root)

    parent, leaf = _split_qualified(params.name)
    rows = _symbol_rows(
        ctx, path=relative, name=leaf, pr_number=params.pr_number, limit=50
    )
    if parent:
        rows = [row for row in rows if _symbol_parent(row) == parent]
    if params.kind:
        rows = [row for row in rows if row.kind == params.kind]

    if not rows:
        qualified_hint = f"未在 {relative} 找到名为「{params.name}」的符号定义"
        if parent:
            qualified_hint += f"（限定名会被拆成 parent={parent}、name={leaf}）"
        answer = (
            f"{qualified_hint}"
            f"{f'（kind={params.kind}）' if params.kind else ''}。"
            "请用 code.outline 查看该文件已索引的符号，或改用 read_file 直接读文件。"
        )
        return {
            "route": "code_read_symbol",
            "tool_calls": [
                {
                    "tool_name": "code.read_symbol",
                    "arguments": params.model_dump(),
                    "status": "success",
                }
            ],
            "answer": answer,
            "citations": [
                {"type": "workspace_file", "id": relative, "title": relative}
            ],
        }

    if len(rows) > 1:
        briefs = [_symbol_brief(row) for row in rows]
        candidates = "、".join(dict.fromkeys(_qualified_name(row) for row in rows))
        answer = (
            f"{relative} 里有 {len(rows)} 个名为「{leaf}」的符号，"
            f"候选限定名：{candidates}。"
            "为避免读错符号体，请用 code.read_symbol 传入限定名"
            "（如 Class.method）或补充 kind 参数消歧：\n"
            + json.dumps(briefs, ensure_ascii=False)
        )
        return {
            "route": "code_read_symbol",
            "tool_calls": [
                {
                    "tool_name": "code.read_symbol",
                    "arguments": params.model_dump(),
                    "status": "success",
                }
            ],
            "answer": answer,
            "citations": [
                {"type": "workspace_file", "id": relative, "title": relative}
            ],
        }

    symbol = rows[0]
    if not symbol.start_line or not symbol.end_line:
        answer = (
            f"符号 {symbol.name}（{symbol.kind}）缺少行号信息，"
            "无法定位函数体。请用 code.outline 查看文件结构，或用 read_file 直接读。"
        )
        return {
            "route": "code_read_symbol",
            "tool_calls": [
                {
                    "tool_name": "code.read_symbol",
                    "arguments": params.model_dump(),
                    "status": "success",
                }
            ],
            "answer": answer,
            "citations": [
                {"type": "workspace_file", "id": relative, "title": relative}
            ],
        }

    text = _read_workspace_text(file_path)
    lines = text.splitlines()
    total = len(lines)
    start = max(symbol.start_line, 1)
    end = min(symbol.end_line, total)
    truncated = False
    if end - start + 1 > SYMBOL_MAX_LINES:
        end = start + SYMBOL_MAX_LINES - 1
        truncated = True

    # 新鲜度兜底：符号行号来自同步快照，实时 checkout 可能已有新提交。
    head = await asyncio.to_thread(_git_text, ["rev-parse", "HEAD"], workspace_root)
    stale = bool(symbol.commit_sha and head and symbol.commit_sha[:7] != head[:7])

    header = f"{relative}:{start}-{end}（符号 {symbol.name}[{symbol.kind}]）"
    if stale:
        header += (
            f"\n⚠️ 符号行号来自快照 commit {symbol.commit_sha[:7]}，"
            f"当前 checkout HEAD 是 {head[:7]}，行号可能已过期，请优先用 read_file 核对。"
        )
    if truncated:
        header += (
            f"\n（符号体超过 {SYMBOL_MAX_LINES} 行，已截断到 {end} 行；"
            f"续读请用 read_file start_line={end + 1}）"
        )
    answer = header + "\n" + _numbered_lines(lines, start, end)
    return {
        "route": "code_read_symbol",
        "tool_calls": [
            {
                "tool_name": "code.read_symbol",
                "arguments": params.model_dump(),
                "status": "success",
            }
        ],
        "answer": answer,
        "citations": [{"type": "workspace_file", "id": relative, "title": relative}],
        "read_range": {
            "path": relative,
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "truncated": end < total,
            "next_start_line": end + 1 if end < total else None,
        },
    }


async def outline_tool(
    ctx: ToolContext, input_data: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    if ctx.repo is None:
        return _no_repo()
    params = OutlineParams.model_validate(input_data)
    workspace_root = _workspace_root(ctx.repo)
    file_path = _workspace_path(workspace_root, params.path)
    relative = _workspace_relative(file_path, workspace_root)

    # 先在 SQL 侧取到上限（500），再在内存里分页：模型需要 total_symbols 才能
    # 判断「还要不要翻下一屏」。超过 500 个符号的文件 total 会封顶在 500。
    rows = _symbol_rows(ctx, path=relative, pr_number=params.pr_number, limit=500)
    if not rows:
        answer = (
            f"{relative} 没有已索引的符号。请确认仓库已同步代码图，"
            "或改用 read_file 直接读文件。"
        )
    else:
        # 调用方传再大的 limit 也只给一页：整份 JSON 被裁就是非法 JSON。
        page_size = min(params.limit, OUTLINE_PAGE_SIZE)
        page = rows[params.offset : params.offset + page_size]
        next_offset = params.offset + len(page)
        payload: dict[str, Any] = {
            "path": relative,
            "total_symbols": len(rows),
            "returned": len(page),
            "next_offset": next_offset if next_offset < len(rows) else None,
            "symbols": [_symbol_brief(row) for row in page],
        }
        if not page:
            payload["hint"] = (
                f"offset={params.offset} 超出符号总数 {len(rows)}，"
                "请从 offset=0 重新开始。"
            )
        elif payload["next_offset"] is not None:
            payload["hint"] = (
                f"还有 {len(rows) - next_offset} 个符号未返回，"
                f"续读请用 offset={next_offset}。"
            )
        answer = json.dumps(payload, ensure_ascii=False)
    return {
        "route": "code_outline",
        "tool_calls": [
            {
                "tool_name": "code.outline",
                "arguments": params.model_dump(),
                "status": "success",
            }
        ],
        "answer": answer,
        "citations": [{"type": "workspace_file", "id": relative, "title": relative}],
    }


async def find_symbol_tool(
    ctx: ToolContext, input_data: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    if ctx.repo is None:
        return _no_repo()
    params = FindSymbolParams.model_validate(input_data)
    parent: str | None = None
    leaf = params.name
    if params.match == "exact":
        parent, leaf = _split_qualified(params.name)
    # 多取一条用于探测「是否还有更多」，避免模型把「恰好 N 条」误当成全部命中。
    # max_rows 是本次真正允许返回的条数：既受调用方 limit 约束，也受系统上限约束。
    max_rows = min(params.limit, FIND_SYMBOL_MAX_ROWS)
    rows = _symbol_rows(
        ctx,
        name=leaf,
        kind=params.kind,
        pr_number=params.pr_number,
        limit=max_rows + 1,
        name_match=params.match,
    )
    if parent:
        rows = [row for row in rows if _symbol_parent(row) == parent]
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]
    if not rows:
        match_desc = {
            "exact": f"精确名为「{params.name}」",
            "prefix": f"以「{params.name}」开头",
            "contains": f"包含「{params.name}」",
        }[params.match]
        answer = (
            f"没有找到{match_desc}的符号定义"
            f"{f'（kind={params.kind}）' if params.kind else ''}。"
            "符号表只收录 tree-sitter 解析出的定义，不含注释、文档或调用点。"
            "请换一个符号名或放宽匹配方式（match=contains），"
            "或改用 workspace.search_code 做文本检索。"
        )
    else:
        # 返回对象而不是裸数组：truncated 必须和 symbols 在同一个 JSON 里，
        # 否则「结果不完整」这件事只能靠追加文本说明，反而破坏 JSON 可解析性。
        payload: dict[str, Any] = {
            "total_returned": len(rows),
            "truncated": truncated,
            "symbols": [_symbol_brief(row) for row in rows],
        }
        if truncated:
            payload["hint"] = (
                f"已达到单次返回上限 {max_rows} 条，结果可能不完整；"
                + (
                    f"请调大 limit（上限 {FIND_SYMBOL_MAX_ROWS}），"
                    if max_rows < FIND_SYMBOL_MAX_ROWS
                    else ""
                )
                + "或用更精确的名字（match=exact + Class.method 限定名）缩小范围。"
            )
        answer = json.dumps(payload, ensure_ascii=False)
    return {
        "route": "code_find_symbol",
        "tool_calls": [
            {
                "tool_name": "code.find_symbol",
                "arguments": params.model_dump(),
                "status": "success",
            }
        ],
        "answer": answer,
        "citations": [
            {"type": "workspace_file", "id": row.path, "title": row.path}
            for row in rows
        ],
    }


async def pr_changed_symbols_tool(
    ctx: ToolContext, input_data: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    if ctx.repo is None:
        return _no_repo()
    params = PrChangedSymbolsParams.model_validate(input_data)
    pr = (
        ctx.db.query(PullRequest)
        .options(selectinload(PullRequest.files))
        .filter(
            PullRequest.repo_id == ctx.repo.id,
            PullRequest.number == params.pr_number,
        )
        .one_or_none()
    )
    if pr is None:
        return {
            "route": "code_pr_changed_symbols",
            "tool_calls": [
                {
                    "tool_name": "code.pr_changed_symbols",
                    "arguments": params.model_dump(),
                    "status": "success",
                }
            ],
            "answer": f"仓库 {ctx.repo.full_name} 没有编号为 #{params.pr_number} 的 PR。",
            "citations": [],
        }

    # 多取一条探测截断：PR 变更文件多时符号可达数百个，一次全返回既超观测预算，
    # 又会在投影层被切成半截 JSON。
    max_rows = min(params.limit, PR_CHANGED_MAX_ROWS)
    rows = query_pr_symbols(ctx.db, pr, limit=max_rows + 1)
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]
    if not rows:
        answer = (
            f"PR #{pr.number} 的变更文件里没有已索引的符号"
            "（可能是 PR 快照尚未生成，请先在 PR 详情页准备快照）。"
        )
        citations = []
    else:
        answer = (
            f"PR #{pr.number} 涉及 {len(rows)} 个符号"
            "（touched-file 近似：变更文件内的所有符号，非精确增删改集）：\n"
            + json.dumps([_symbol_brief(row) for row in rows], ensure_ascii=False)
            + "\n\n要读某个符号体，请用 code.read_symbol(path, name)。"
        )
        if truncated:
            answer += (
                f"\n（已达到单次返回上限 {max_rows} 条，结果可能不完整；"
                "需要完整清单请按文件路径用 code.outline 逐个查看。）"
            )
        citations = [{"type": "pull_request", "id": str(pr.id), "title": pr.title}]
    return {
        "route": "code_pr_changed_symbols",
        "tool_calls": [
            {
                "tool_name": "code.pr_changed_symbols",
                "arguments": params.model_dump(),
                "status": "success",
            }
        ],
        "answer": answer,
        "citations": citations,
    }
