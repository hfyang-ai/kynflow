"""Regex-backed code parser (the fallback backend).

This is a faithful port of the regex logic that previously lived inline in
``app/services/code_analysis.py``. Behaviour is intentionally unchanged so the
regex path stays a zero-risk fallback while tree-sitter is rolled out.
"""

import re
from pathlib import Path

from app.services.code_parsing.base import (
    Call,
    ParseResult,
    Symbol,
    language_for,
)

PY_SYMBOL_RE = re.compile(r"^\s*(def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
TS_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|const|let)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.MULTILINE,
)
CALL_RE = re.compile(r"\b([A-Za-z_][$A-Za-z0-9_]*)\s*\(")
IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([\w.\/-]+)\s+import|import\s+([\w.\/-]+)|import\s+.*?\s+from\s+['\"]([^'\"]+)['\"])",
    re.MULTILINE,
)

GO_SYMBOL_RE = re.compile(
    r"^\s*(func|type)\s+(?:\([^)]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

RUST_SYMBOL_RE = re.compile(
    r"^\s*(?:pub(?:\s*\(\s*crate\s*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(fn|struct|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

SWIFT_SYMBOL_RE = re.compile(
    r"^\s*(?:(?:public|private|internal|fileprivate|open)\s+)?(?:override\s+|mutating\s+|static\s+|class\s+)?(func|class|struct|enum|protocol|extension)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

JAVA_SYMBOL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected)\s+)?(?:abstract\s+|final\s+|static\s+)*(class|interface|enum)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

# Java 方法（含构造器）。要求签名后紧跟 ``{``，因此字段声明、抽象方法（无方法体）
# 不会被误收；再用 ``(?<![.\w])`` 和 new 前缀过滤掉 ``list.forEach(...)`` 这类调用
# 与匿名类构造。
JAVA_METHOD_RE = re.compile(
    r"^[ \t]*(?:(?:public|private|protected|static|final|abstract|synchronized|native|default|strictfp)\s+)*"
    r"(?:<[^>\n]+>\s+)?"
    r"(?:[\w$.]+(?:<[^>\n]*>)?(?:\[\])?\s+)?"
    r"(?<![.\w])([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*(?:throws\s+[\w.,\s]+?)?\{",
    re.MULTILINE,
)

JAVA_KEYWORD_NOISE = {
    "if", "for", "while", "switch", "catch", "try", "do", "else",
    "return", "new", "synchronized", "assert", "throw", "finally", "case",
}

KOTLIN_SYMBOL_RE = re.compile(
    r"^\s*(?:(?:public|private|internal|protected)\s+)?(?:open\s+|abstract\s+|data\s+|sealed\s+)?(?:suspend\s+)?(?:override\s+)?(fun|class|interface|object|enum class)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

# Windows batch: the only "symbols" are jump labels (``:label``) referenced by
# ``goto``/``call :label``. No tree-sitter grammar exists, so regex covers it.
BATCH_SYMBOL_RE = re.compile(r"^\s*:([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)


def _line_for_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _match_line(text: str, match: "re.Match[str]") -> int:
    """匹配行号：跳过 ``^\\s*`` 吃进去的前导空行/空白，避免行号整体偏前。"""
    matched = match.group(0)
    offset = match.start() + (len(matched) - len(matched.lstrip()))
    return _line_for_offset(text, offset)


# 缩进语言（Python）用缩进回退判定块尾；大括号语言用花括号配平判定块尾。
_INDENT_SUFFIXES = {".py"}
_BRACE_SUFFIXES = {
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".swift", ".java", ".kt", ".kts",
    ".cs", ".php", ".c", ".cpp", ".h", ".hpp", ".scala",
}
# 跳转标签没有可靠的块范围，退化为单行。
_LABEL_SUFFIXES = {".bat", ".cmd"}


def _strip_brace_noise(line: str) -> str:
    """去掉字符串与注释，避免其中的 ``{}`` 干扰配平计数。

    只做单行粒度处理：跨行的模板字符串 / 块注释会退化，但这里只是 regex
    兜底后端，目标是「比 end_line=None 好」，不追求精确。
    """
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in ("'", '"', "`"):
            quote = char
            index += 1
            continue
        if line.startswith("//", index):
            break
        if line.startswith("/*", index):
            end = line.find("*/", index + 2)
            if end == -1:
                break
            index = end + 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _brace_end_line(lines: list[str], start_line: int) -> int:
    depth = 0
    seen_open = False
    for index in range(max(start_line - 1, 0), len(lines)):
        for char in _strip_brace_noise(lines[index]):
            if char == "{":
                depth += 1
                seen_open = True
            elif char == "}":
                depth -= 1
        if seen_open and depth <= 0:
            return index + 1
    return len(lines) if seen_open else start_line


def _indent_end_line(lines: list[str], start_line: int) -> int:
    if start_line < 1 or start_line > len(lines):
        return start_line
    declaration = lines[start_line - 1]
    indent = len(declaration) - len(declaration.lstrip())
    end = start_line
    for index in range(start_line, len(lines)):
        line = lines[index]
        if not line.strip():
            continue
        current = len(line) - len(line.lstrip())
        if current <= indent:
            break
        end = index + 1
    return end


def _fill_end_lines(path: Path, text: str, symbols: list[Symbol]) -> None:
    """给 regex 后端抽出的符号补 end_line。

    没有 end_line 时 ``code.read_symbol`` 会直接拒绝定位函数体（Go / Java /
    Rust / Swift / Kotlin 全部走 regex 兜底），所以这里必须补出一个可用区间。
    """
    if not symbols:
        return
    suffix = path.suffix.lower()
    if suffix in _INDENT_SUFFIXES:
        compute = _indent_end_line
    elif suffix in _BRACE_SUFFIXES:
        compute = _brace_end_line
    else:
        compute = None
    lines = text.splitlines()
    for symbol in symbols:
        if symbol.end_line is not None or symbol.start_line < 1:
            continue
        symbol.end_line = (
            compute(lines, symbol.start_line) if compute else symbol.start_line
        )


def _symbol_matches(path: Path, text: str) -> list[Symbol]:
    language = language_for(path)
    matches: list[Symbol] = []
    if path.suffix.lower() == ".py":
        for match in PY_SYMBOL_RE.finditer(text):
            matches.append(
                Symbol(
                    name=match.group(2),
                    # 与 tree-sitter 后端对齐：统一叫 "function"，不叫 "def"。
                    kind="class" if match.group(1) == "class" else "function",
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
        for match in TS_SYMBOL_RE.finditer(text):
            declaration = match.group(0)
            kind = (
                "class"
                if "class " in declaration
                else "interface"
                if "interface " in declaration
                else "type"
                if "type " in declaration
                else "function"
            )
            matches.append(
                Symbol(
                    name=match.group(1),
                    kind=kind,
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() == ".go":
        for match in GO_SYMBOL_RE.finditer(text):
            matches.append(
                Symbol(
                    name=match.group(2),
                    kind="function" if match.group(1) == "func" else "type",
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() == ".rs":
        for match in RUST_SYMBOL_RE.finditer(text):
            matches.append(
                Symbol(
                    name=match.group(2),
                    kind="function" if match.group(1) == "fn" else match.group(1),
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() == ".swift":
        for match in SWIFT_SYMBOL_RE.finditer(text):
            matches.append(
                Symbol(
                    name=match.group(2),
                    kind="function" if match.group(1) == "func" else match.group(1),
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() == ".java":
        for match in JAVA_SYMBOL_RE.finditer(text):
            matches.append(
                Symbol(
                    name=match.group(2),
                    kind=match.group(1),
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
        for match in JAVA_METHOD_RE.finditer(text):
            name = match.group(1)
            if name in JAVA_KEYWORD_NOISE:
                continue
            head = match.group(0)[: match.start(1) - match.start()]
            if head.rstrip().endswith("new"):
                continue
            matches.append(
                Symbol(
                    name=name,
                    kind="method",
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() in {".kt", ".kts"}:
        for match in KOTLIN_SYMBOL_RE.finditer(text):
            kind = match.group(1).replace(" ", "_")
            matches.append(
                Symbol(
                    name=match.group(2),
                    kind="function" if kind == "fun" else kind,
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    elif path.suffix.lower() in {".bat", ".cmd"}:
        for match in BATCH_SYMBOL_RE.finditer(text):
            matches.append(
                Symbol(
                    name=match.group(1),
                    kind="label",
                    language=language,
                    start_line=_match_line(text, match),
                )
            )
    return matches


class RegexParser:
    """Regex backend implementing :class:`CodeParser`."""

    def parse(self, path: Path, text: str) -> ParseResult:
        imports = [
            next((part for part in match.groups() if part), "")
            for match in IMPORT_RE.finditer(text)
        ]
        calls = [
            Call(name=match.group(1), line=_line_for_offset(text, match.start()))
            for match in CALL_RE.finditer(text)
        ]
        symbols = _symbol_matches(path, text)
        _fill_end_lines(path, text, symbols)
        return ParseResult(
            symbols=symbols,
            imports=[item for item in imports if item],
            calls=calls,
        )
