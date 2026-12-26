"""Split one source file into function/class sized fragments. Stdlib only: ``ast`` for Python, declaration regexes for the rest."""
from __future__ import annotations

import ast
import re
import warnings

MAX_CHARS = 1800
MIN_CHARS = 40

EXTENSIONS = ("py", "ts", "tsx", "js", "jsx", "mjs", "cjs", "ps1", "psm1", "go", "rs", "sh", "java", "kt", "cs", "swift", "sql")

_JS = [
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<n>[\w$]+)",
    r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|enum)\s+(?P<n>[\w$]+)",
    r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<n>[\w$]+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[\w$]+\s*=>|\(\s*$)",
    r"^\s+(?:(?:public|private|protected|static|readonly|async|get|set)\s+)*(?!(?:if|for|while|switch|catch|function|return)\b)(?P<n>[\w$]+)\s*\([^;]*\)\s*(?::\s*[^{;=]+)?\{\s*$",
]
_RULES = {
    "ts": _JS, "tsx": _JS, "js": _JS, "jsx": _JS, "mjs": _JS, "cjs": _JS,
    "rs": [r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(?P<n>\w+)",
           r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|mod)\s+(?P<n>\w+)",
           r"^\s*impl(?:<[^>]*>)?\s+(?P<n>[\w:<> ]+?)\s*(?:\{|where|$)"],
    "go": [r"^func\s+(?:\([^)]*\)\s*)?(?P<n>\w+)", r"^type\s+(?P<n>\w+)\s+(?:struct|interface)"],
    "ps1": [r"(?i)^\s*(?:function|filter)\s+(?P<n>[\w:-]+)"],
    "sh": [r"^\s*(?:function\s+)?(?P<n>[\w-]+)\s*\(\)\s*\{?"],
    "sql": [r"(?i)^\s*create\s+(?:or\s+replace\s+)?(?:(?:temp|temporary|unique|virtual)\s+)?(?:table|view|function|procedure|trigger|index)\s+(?:if\s+not\s+exists\s+)?(?P<n>[\w.\"]+)"],
}
_JVM = [r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|open|override|suspend|async|data|sealed)\s+)*(?:class|interface|enum|record|object|struct)\s+(?P<n>\w+)",
        r"^\s*(?:(?:public|private|protected|internal|open|override|suspend|static|mutating)\s+)*(?:fun|func)\s+(?:<[^>]*>\s*)?(?P<n>[\w.]+)",
        r"^\s*(?:(?:public|private|protected|internal|static|final|override|virtual|async|synchronized)\s+)+[\w<>\[\],.? ]+\s+(?P<n>\w+)\s*\([^;]*$"]
for _e in ("java", "kt", "cs", "swift"):
    _RULES[_e] = _JVM
_RULES["psm1"] = _RULES["ps1"]
_COMPILED = {k: [re.compile(p) for p in v] for k, v in _RULES.items()}
_COMMENT = re.compile(r"^\s*(//|/\*|\*|#|--|@|<#|\[)")

_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}"
    r"|\b\d{8,10}:AA[\w-]{30,}|xox[abprs]-[\w-]{10,}|eyJ[\w-]{15,}\.[\w-]{15,}\.[\w-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$))")
_ASSIGN = re.compile(r"(?i)((?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key)[\"']?\s*[:=]\s*[\"'])[^\"'\s{}$<>]{8,}([\"'])")


def redact(text: str) -> str:
    return _ASSIGN.sub(r"\1[REDACTED]\2", _SECRET.sub("[REDACTED]", text))


def _split(symbol: str, kind: str, lines: list[str], start: int, end: int) -> list[tuple]:
    """Cut lines[start:end] into parts of at most MAX_CHARS. Returns (symbol, kind, first_line, last_line, text)."""
    out, buf, size, first = [], [], 0, start
    for i in range(start, end):
        ln = lines[i][:400]
        if buf and size + len(ln) > MAX_CHARS:
            out.append((symbol, kind, first + 1, i, "\n".join(buf)))
            buf, size, first = [], 0, i
        buf.append(ln)
        size += len(ln) + 1
    if buf:
        out.append((symbol, kind, first + 1, end, "\n".join(buf)))
    return [c for c in out if len(c[4].strip()) >= MIN_CHARS][:12]


def _python(src: str, lines: list[str]) -> list[tuple] | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return None
    spans: list[tuple[str, str, int, int]] = []

    def first_line(node) -> int:
        return min([node.lineno] + [d.lineno for d in node.decorator_list]) - 1

    fn = (ast.FunctionDef, ast.AsyncFunctionDef)

    def visit(body, prefix: str) -> None:
        for node in body:
            if isinstance(node, fn):
                spans.append((prefix + node.name, "function", first_line(node), node.end_lineno))
            elif isinstance(node, ast.ClassDef):
                methods = [n for n in node.body if isinstance(n, (*fn, ast.ClassDef))]
                head_end = first_line(methods[0]) if methods else node.end_lineno
                spans.append((prefix + node.name, "class", first_line(node), head_end))
                visit(methods, prefix + node.name + ".")

    visit(tree.body, "")
    covered = set()
    for _s, _k, a, b in spans:
        covered.update(range(a, b))
    rest = [ln for i, ln in enumerate(lines) if i not in covered]
    out = []
    if len("\n".join(rest).strip()) >= MIN_CHARS:
        out += _split("<module>", "module", rest, 0, len(rest))[:3]
    for s, k, a, b in spans:
        out += _split(s, k, lines, a, b)
    return out


def chunk(path: str, src: str) -> list[tuple]:
    """-> [(symbol, kind, first_line, last_line, text)] with secrets removed."""
    ext = path.rsplit(".", 1)[-1].lower()
    src = redact(src.replace("\r\n", "\n"))
    lines = src.split("\n")
    if ext == "py":
        got = _python(src, lines)
        if got is not None:
            return got
    marks: list[tuple[int, str]] = []
    for i, ln in enumerate(lines):
        if len(ln) > 400:
            continue
        for rx in _COMPILED.get(ext, ()):
            m = rx.match(ln)
            if m:
                j = i
                while j > 0 and i - j < 15 and _COMMENT.match(lines[j - 1]):
                    j -= 1
                marks.append((max(j, marks[-1][0] + 1) if marks else j, m.group("n").strip()))
                break
    if not marks:
        return _split("<file>", "file", lines, 0, len(lines))
    out = _split("<module>", "module", lines, 0, marks[0][0])[:3]
    for (a, name), (b, _n) in zip(marks, marks[1:] + [(len(lines), "")]):
        out += _split(name, "function", lines, a, b)
    return out
