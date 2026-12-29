"""Понимание кода: структурный разбор файлов без внешних зависимостей.

Модуль самодостаточен (только stdlib) и не обращается к БД, сети или
``anamnesis``.  Он умеет определять язык по расширению, отсеивать секретные
пути и каталоги-мусор, разбирать Python через ``ast``, а для остальных
языков программирования — строить символы и рёбра эвристическим
структурным сканером (лексер + сопоставление скобок).

Публичный контракт:

* :func:`parse_file` возвращает словарь с ключами ``path``, ``language``,
  ``content_hash``, ``size_bytes``, ``line_count``, ``symbols``, ``edges``,
  ``parse_error``.  Он не бросает исключений на битом/огромном/двоичном
  файле: ошибка разбора попадает в ``parse_error``.
* :func:`split_identifier` / :func:`identifier_tokens` режут идентификаторы
  и обычный текст на lower-case слова (camelCase, аббревиатуры, snake_case,
  цифры, Unicode).

Ограничения эвристик: для не-Python языков это не полноценный парсер.
Он надёжно находит объявления на верхнем уровне и методы внутри тел
классов/структур, импорты и вызовы, но не претендует на полный разбор
выражений, макросов, шаблонов и условной компиляции.
"""
from __future__ import annotations

import ast
import bisect
import hashlib
import inspect
import os
import re
import unicodedata
from typing import Any, Iterable, NamedTuple

__all__ = [
    "CODE_EXTENSIONS",
    "SECRET_BASENAMES",
    "SECRET_EXTENSIONS",
    "IGNORED_DIRS",
    "MAX_FILE_BYTES",
    "LANGUAGE_ALIASES",
    "is_secret_path",
    "is_ignored_dir",
    "detect_language",
    "split_identifier",
    "identifier_tokens",
    "parse_file",
]


# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------

#: Расширение файла (в нижнем регистре, с точкой) -> канонический язык.
CODE_EXTENSIONS: dict[str, str] = {
    # Python
    ".py": "python",
    ".pyi": "python",
    ".pyw": "python",
    # JavaScript / TypeScript
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    # Go / Rust
    ".go": "go",
    ".rs": "rust",
    # JVM / .NET
    ".java": "java",
    ".cs": "csharp",
    ".kt": "kotlin",
    ".kts": "kotlin",
    # C / C++
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".ipp": "cpp",
    ".inl": "cpp",
    # Dynamic languages
    ".rb": "ruby",
    ".php": "php",
    ".swift": "swift",
    # Data / prose
    ".sql": "sql",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".md": "markdown",
    ".markdown": "markdown",
}

#: Псевдонимы, которые могут прийти от вызывающего кода или из внешних карт.
LANGUAGE_ALIASES: dict[str, str] = {
    "py": "python",
    "python3": "python",
    "js": "javascript",
    "jsx": "javascript",
    "ts": "typescript",
    "tsx": "typescript",
    "golang": "go",
    "rs": "rust",
    "c#": "csharp",
    "cs": "csharp",
    "c++": "cpp",
    "cxx": "cpp",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "yml": "yaml",
    "md": "markdown",
    "golang ": "go",
}

#: Точные basename'ы секретных файлов (без учёта регистра).
SECRET_BASENAMES = frozenset({
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    "credentials.json",
    "secrets.json",
    ".aws/credentials",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "id_ed25519.pub",
})

#: Суффиксы секретных файлов (без учёта регистра).
SECRET_EXTENSIONS = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keystore",
})

#: Имена каталогов, которые никогда не индексируются.
IGNORED_DIRS = frozenset({
    ".git",
    "node_modules",
    "vendor",
    ".venv",
    "venv",
    "dist",
    "build",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".idea",
    ".vscode",
    ".tox",
    "target",
    "coverage",
})

#: Файлы больше этого размера не разбираются (parse_error == "too_large").
MAX_FILE_BYTES = 800 * 1024

_ENV_EXAMPLES = frozenset({".env.example", ".env.sample", ".env.template"})
_SECRET_PREFIXES = ("id_rsa", "id_ed25519")
_EMPTY_LANGS = frozenset({
    "text", "json", "yaml", "markdown", "toml", "xml", "html", "css", "csv",
})


def _path_text(path: Any) -> str:
    """Безопасно превращает str/pathlib/bytes в строку пути."""
    if isinstance(path, str):
        return path
    try:
        return os.fsdecode(os.fspath(path))
    except Exception:
        return str(path)


def _path_components(path: Any) -> list[str]:
    raw = _path_text(path).replace("\\", "/")
    return [
        part.casefold()
        for part in raw.split("/")
        if part not in ("", ".", "..")
    ]


def is_secret_path(path: str) -> bool:
    """True, если путь похож на секрет и файл нельзя индексировать.

    Отсеиваются ``.env`` / ``.env.*`` (кроме ``.env.example``, ``.env.sample``,
    ``.env.template``), ``id_rsa*``, ``id_ed25519*``, ``*.pem``, ``*.key``,
    ``*.p12``, ``*.pfx``, ``*.keystore``, ``credentials.json``,
    ``secrets.json``, ``.npmrc``, ``.pypirc``, ``.netrc``,
    ``.git-credentials``, ``.aws/credentials``, всё внутри ``.ssh/`` и
    ``.git/``.  Регистр и разделитель путей не важны.
    """
    comps = _path_components(path)
    if not comps:
        return False
    name = comps[-1]

    # Точные имена и шаблоны .env.
    if name in SECRET_BASENAMES:
        return True
    if name.startswith(".env."):
        return name not in _ENV_EXAMPLES
    if name.startswith(_SECRET_PREFIXES):
        return True

    # Секретные расширения.
    if any(name.endswith(ext) for ext in SECRET_EXTENSIONS):
        return True

    # Целые каталоги .git и .ssh.
    if ".git" in comps or ".ssh" in comps:
        return True

    # AWS credentials (но не .aws/config).
    if name == "credentials" and ".aws" in comps[:-1]:
        return True
    return False


def is_ignored_dir(name: str) -> bool:
    """True для служебных/сгенерированных каталогов (``node_modules`` и т.п.).

    Принимает как просто имя каталога, так и путь: проверяются все его
    компоненты.  Регистр не важен.
    """
    if not name:
        return False
    raw = _path_text(name).replace("\\", "/").rstrip("/")
    if not raw:
        return False
    parts = [p.casefold() for p in raw.split("/") if p not in ("", ".")]
    return any(p in IGNORED_DIRS for p in parts)


def detect_language(path: str) -> str:
    """Определить язык по расширению файла (регистр не важен).

    Неизвестные расширения и файлы без расширения (включая ``Dockerfile``
    и ``Makefile``) считаются ``"text"``.  Для этого достаточно расширения:
    языки вроде Dockerfile/Makefile в структурный индекс не входят.
    """
    raw = _path_text(path).replace("\\", "/")
    base = raw.rsplit("/", 1)[-1].lower()
    ext = os.path.splitext(base)[1]
    return CODE_EXTENSIONS.get(ext, "text")


def _normalise_language(language: str | None, path: Any) -> str:
    if language is None or not str(language).strip():
        return detect_language(path)
    lang = str(language).strip().lower()
    return LANGUAGE_ALIASES.get(lang, lang)


# ---------------------------------------------------------------------------
# Токенизация идентификаторов и текста
# ---------------------------------------------------------------------------

_MARK_CATEGORIES = ("Mn", "Mc", "Me")


def _split_identifier_raw(text: str) -> list[str]:
    """Разбить строку на слова, сохраняя порядок и повторы.

    Разделители — всё, что не ``str.isalnum()`` (``_``, дефис, пробел,
    пунктуация).  Внутри alnum-серии режутся границы camelCase:

    * ``XMLHttpRequest`` -> ``xml http request`` (аббревиатура + слово);
    * ``getHTTPResponse`` -> ``get http response``;
    * ``parse_v1_file`` -> ``parse v1 file`` (буквы и цифры не разделяются);
    * ``PSU-450`` -> ``pf 450``.

    Комбинирующие Unicode-знаки остаются при своей букве.  Результат
    переводится в lower case через ``str.casefold()``.
    """
    if not text:
        return []
    if not isinstance(text, str):
        text = str(text)

    runs: list[str] = []
    current: list[str] = []
    for ch in text:
        if ch.isalnum():
            current.append(ch)
        elif unicodedata.category(ch) in _MARK_CATEGORIES and current:
            current.append(ch)
        else:
            if current:
                runs.append("".join(current))
                current = []
    if current:
        runs.append("".join(current))

    out: list[str] = []
    for run in runs:
        length = len(run)
        start = 0
        for i in range(1, length):
            ch = run[i]
            if not ch.isupper():
                continue
            # Предыдущая базовая буква (пропускаем комбинирующие знаки).
            p = i - 1
            while p > 0 and unicodedata.category(run[p]) in _MARK_CATEGORIES:
                p -= 1
            prev = run[p]
            # Следующая базовая буква.
            n = i + 1
            while n < length and unicodedata.category(run[n]) in _MARK_CATEGORIES:
                n += 1
            nxt = run[n] if n < length else ""
            boundary = False
            if prev.islower() or prev.isdigit():
                boundary = True
            elif prev.isupper() and nxt and nxt.islower():
                # Конец аббревиатуры: XML|Http, HTTP|Response.
                boundary = True
            if boundary:
                piece = run[start:i]
                if piece:
                    out.append(piece.casefold())
                start = i
        piece = run[start:]
        if piece:
            out.append(piece.casefold())
    return out


def split_identifier(text: str) -> list[str]:
    """Вернуть все lower-case слова идентификатора/текста (с повторами).

    Пример: ``split_identifier("XMLHttpRequest") == ["xml", "http", "request"]``.
    Для поисковых токенов с удалением повторов используйте
    :func:`identifier_tokens`.
    """
    return _split_identifier_raw(text)


def identifier_tokens(text: str) -> list[str]:
    """Вернуть уникальные lower-case токены, сохранив порядок первого появления.

    Режет camelCase, аббревиатуры, snake_case и дефисы, сохраняет цифры и
    Unicode/кириллицу (``str.isalnum`` + ``str.casefold``).  Примеры:
    ``"getHTTPResponse" -> ["get", "http", "response"]``,
    ``"PSU-450" -> ["pf", "450"]``.  Дубликаты убираются.
    """
    return list(dict.fromkeys(_split_identifier_raw(text)))


def _clip(text: str, limit: int) -> str:
    """Обрезать строку до limit символов (с многоточием, если помещается)."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _doc_clip(text: str | None) -> str:
    if not text:
        return ""
    cleaned = inspect.cleandoc(str(text)).strip()
    return _clip(cleaned, 800)


def _symbol_tokens(name: str, qualified_name: str, docstring: str, limit: int = 200) -> str:
    words = identifier_tokens(" ".join((name or "", qualified_name or "", docstring or "")))
    return " ".join(words[:limit])


def _clamp_confidence(value: Any, default: float = 1.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = default
    if num != num:  # NaN
        return default
    return max(0.0, min(1.0, num))


def _normalise_edges(edges: Iterable[dict]) -> list[dict]:
    """Привести рёбра к контракту, убрать точные дубли и отсортировать."""
    best: dict[tuple[str, str, str, int], dict] = {}
    for edge in edges:
        dst = edge.get("dst_name")
        if not isinstance(dst, str) or not dst.strip():
            continue
        src = edge.get("src_key", "")
        kind = edge.get("kind", "")
        try:
            line = int(edge.get("line", 1) or 1)
        except (TypeError, ValueError):
            line = 1
        key = (str(src), str(kind), dst.strip(), line)
        conf = _clamp_confidence(edge.get("confidence", 1.0))
        item = {
            "src_key": key[0],
            "kind": key[1],
            "dst_name": key[2],
            "line": key[3],
            "confidence": conf,
        }
        old = best.get(key)
        if old is None or conf > old["confidence"]:
            best[key] = item
    return sorted(
        best.values(),
        key=lambda e: (e["line"], e["kind"], e["dst_name"], e["src_key"]),
    )


# ---------------------------------------------------------------------------
# Python: настоящий AST + аварийный построчный fallback
# ---------------------------------------------------------------------------


class _PyScope:
    __slots__ = ("kind", "key", "qname", "assigned")

    def __init__(self, kind: str, key: str, qname: str) -> None:
        self.kind = kind
        self.key = key
        self.qname = qname
        self.assigned: set[str] = set()


def _py_unparse(node: ast.AST, default: str = "") -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return default


def _py_dotted(node: ast.AST | None) -> str:
    """Dotted-имя для Name/Attribute/Subscript/Call (насколько возможно)."""
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _py_dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Subscript):
        return _py_dotted(node.value)
    if isinstance(node, ast.Call):
        return _py_dotted(node.func)
    if isinstance(node, ast.Starred):
        return _py_dotted(node.value)
    return ""


def _py_doc(node: ast.AST) -> str:
    try:
        doc = ast.get_docstring(node, clean=False)  # type: ignore[arg-type]
    except Exception:
        doc = None
    return _doc_clip(doc)


def _py_function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = _py_unparse(node.args)
    type_params = ""
    params = getattr(node, "type_params", None)
    if params:
        try:
            type_params = "[" + ", ".join(ast.unparse(p) for p in params) + "]"
        except Exception:
            type_params = ""
    sig = f"{prefix} {node.name}{type_params}({args})"
    if getattr(node, "returns", None) is not None:
        ret = _py_unparse(node.returns, "")
        if ret:
            sig += " -> " + ret
    return sig


def _py_class_signature(node: ast.ClassDef) -> str:
    parts: list[str] = []
    for base in node.bases:
        text = _py_unparse(base, "")
        if text:
            parts.append(text)
    for kw in node.keywords:
        value = _py_unparse(kw.value, "")
        if kw.arg is None:
            parts.append("**" + value)
        else:
            parts.append(f"{kw.arg}={value}")
    type_params = ""
    params = getattr(node, "type_params", None)
    if params:
        try:
            type_params = "[" + ", ".join(ast.unparse(p) for p in params) + "]"
        except Exception:
            type_params = ""
    sig = f"class {node.name}{type_params}"
    if parts:
        sig += "(" + ", ".join(parts) + ")"
    return sig


def _py_assigned_names(target: ast.AST) -> list[ast.Name]:
    """Простые цели присваивания (Name, а также Tuple/List из Name)."""
    if isinstance(target, ast.Name):
        return [target]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[ast.Name] = []
        for elt in target.elts:
            out.extend(_py_assigned_names(elt))
        return out
    if isinstance(target, ast.Starred):
        return _py_assigned_names(target.value)
    return []


class _PythonVisitor(ast.NodeVisitor):
    """Собирает символы и рёбра Python-файла за один обход AST."""

    def __init__(self) -> None:
        self.symbols: list[dict] = []
        self.raw_edges: list[dict] = []
        self._key_counts: dict[str, int] = {}
        self._used_keys: set[str] = set()
        self.scope = _PyScope("module", "", "")

    # -- инфраструктура -----------------------------------------------------
    def _unique_key(self, qname: str) -> str:
        count = self._key_counts.get(qname, 0) + 1
        key = qname if count == 1 else f"{qname}#{count}"
        while key in self._used_keys:
            count += 1
            key = f"{qname}#{count}"
        self._key_counts[qname] = count
        self._used_keys.add(key)
        return key

    def _add_symbol(
        self,
        name: str,
        kind: str,
        node: ast.AST,
        signature: str,
        docstring: str,
        is_exported: bool,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> tuple[str, str]:
        scope = self.scope
        qname = f"{scope.qname}.{name}" if scope.qname else name
        key = self._unique_key(qname)
        doc = _doc_clip(docstring)
        lineno = int(getattr(node, "lineno", 1) or 1)
        last = getattr(node, "end_lineno", None) or lineno
        symbol = {
            "local_key": key,
            "parent_key": scope.key,
            "name": name,
            "qualified_name": qname,
            "kind": kind,
            "start_line": int(start_line if start_line is not None else lineno),
            "end_line": int(end_line if end_line is not None else last),
            "signature": _clip(_one_line(signature), 300),
            "docstring": doc,
            "tokens": _symbol_tokens(name, qname, doc),
            "is_exported": bool(is_exported),
        }
        self.symbols.append(symbol)
        return key, qname

    def _add_edge(
        self,
        kind: str,
        dst_name: str,
        line: int,
        confidence: float = 1.0,
        *,
        src_key: str | None = None,
    ) -> None:
        dst = (dst_name or "").strip()
        if not dst:
            return
        self.raw_edges.append({
            "src_key": self.scope.key if src_key is None else src_key,
            "kind": kind,
            "dst_name": dst,
            "line": int(line or 1),
            "confidence": float(confidence),
        })

    # -- объявления ---------------------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        parent = self.scope
        key, _qname = self._add_symbol(
            node.name,
            "class",
            node,
            _py_class_signature(node),
            _py_doc(node),
            not node.name.startswith("_"),
        )
        # Декораторы и базы вычисляются в объемлющем scope.
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            dst = _py_dotted(base)
            if dst:
                self._add_edge(
                    "inherits",
                    dst,
                    getattr(base, "lineno", node.lineno),
                    1.0,
                    src_key=key,
                )
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self.scope = _PyScope("class", key, (parent.qname + "." + node.name) if parent.qname else node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = parent

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        parent = self.scope
        kind = "method" if parent.kind == "class" else "function"
        key, qname = self._add_symbol(
            node.name,
            kind,
            node,
            _py_function_signature(node),
            _py_doc(node),
            not node.name.startswith("_"),
        )
        for dec in node.decorator_list:
            self.visit(dec)
        self.visit(node.args)
        if getattr(node, "returns", None) is not None:
            self.visit(node.returns)  # type: ignore[arg-type]
        self.scope = _PyScope("function", key, qname)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = parent

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    # -- присваивания: константы модуля и поля класса -----------------------
    def _collect_assignments(self, targets: Iterable[ast.AST], stmt: ast.AST) -> None:
        if self.scope.kind not in ("module", "class"):
            return
        is_module = self.scope.kind == "module"
        if is_module and not any(True for _ in ()):  # noqa: SIM223 - читаемость
            pass
        signature = _py_unparse(stmt, "")
        for target in targets:
            for name_node in _py_assigned_names(target):
                name = name_node.id
                if is_module and not name.isupper():
                    continue
                if name in self.scope.assigned:
                    continue
                self.scope.assigned.add(name)
                self._add_symbol(
                    name,
                    "const" if is_module else "field",
                    stmt,
                    signature,
                    "",
                    not name.startswith("_"),
                    start_line=getattr(stmt, "lineno", None),
                    end_line=getattr(stmt, "end_lineno", None),
                )

    def visit_Assign(self, node: ast.Assign) -> None:
        self._collect_assignments(node.targets, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._collect_assignments([node.target], node)
        self.generic_visit(node)

    # -- импорты и вызовы ---------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._add_edge("imports", alias.name, node.lineno, 1.0)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        dots = "." * (node.level or 0)
        module = node.module or ""
        for alias in node.names:
            if module:
                dst = f"{dots}{module}.{alias.name}" if alias.name != "*" else f"{dots}{module}.*"
            else:
                dst = f"{dots}{alias.name}"
            self._add_edge("imports", dst, node.lineno, 1.0)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        dst = _py_dotted(func)
        if dst:
            if isinstance(func, ast.Name):
                confidence = 1.0
            elif isinstance(func, ast.Attribute):
                confidence = 0.9
            else:
                confidence = 0.8
            self._add_edge("calls", dst, getattr(node, "lineno", 1), confidence)
        self.generic_visit(node)


def _parse_python_ast(text: str, path: str) -> tuple[list[dict], list[dict]]:
    tree = ast.parse(text, filename=path or "<code>")
    visitor = _PythonVisitor()
    for stmt in tree.body:
        visitor.visit(stmt)
    return visitor.symbols, _normalise_edges(visitor.raw_edges)


_PY_DEF_LINE_RE = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+([^\W\d]\w*)[ \t]*\(")
_PY_CLASS_LINE_RE = re.compile(r"^[ \t]*class[ \t]+([^\W\d]\w*)")


def _parse_python_fallback(text: str) -> tuple[list[dict], list[dict]]:
    """Аварийный разбор синтаксически битого Python по отступам.

    Полноценным парсером не является: извлекает только вложенные
    class/def, чтобы индекс не потерял файл целиком.  Рёбра не строятся.
    """
    symbols: list[dict] = []
    used: set[str] = set()
    counts: dict[str, int] = {}
    stack: list[dict] = []
    last_code_line = 1

    def close_scope(entry: dict, end_line: int) -> None:
        entry["symbol"]["end_line"] = max(entry["symbol"]["start_line"], int(end_line))

    state_triple: str | None = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.expandtabs(4)
        stripped = line.strip()
        if state_triple is not None:
            if state_triple in line:
                state_triple = None
            continue
        # Грубое отслеживание многострочных строк: не считаем их кодом.
        for quote in ('"""', "'''"):
            if line.count(quote) % 2 == 1:
                state_triple = quote
                break
        if state_triple is not None:
            continue
        if not stripped or stripped.startswith("#") or stripped.startswith("@"):
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        while stack and indent <= stack[-1]["indent"]:
            close_scope(stack.pop(), last_code_line)

        m_def = _PY_DEF_LINE_RE.match(line)
        m_class = None if m_def else _PY_CLASS_LINE_RE.match(line)
        if m_def or m_class:
            name = (m_def or m_class).group(1)  # type: ignore[union-attr]
            kind = "class" if m_class else ("method" if stack and stack[-1]["kind"] == "class" else "function")
            parent = stack[-1] if stack else None
            parent_key = parent["key"] if parent else ""
            qname = f"{parent['qname']}.{name}" if parent else name
            count = counts.get(qname, 0) + 1
            key = qname if count == 1 else f"{qname}#{count}"
            while key in used:
                count += 1
                key = f"{qname}#{count}"
            counts[qname] = count
            used.add(key)
            sym = {
                "local_key": key,
                "parent_key": parent_key,
                "name": name,
                "qualified_name": qname,
                "kind": kind,
                "start_line": lineno,
                "end_line": lineno,
                "signature": _clip(_one_line(stripped), 300),
                "docstring": "",
                "tokens": _symbol_tokens(name, qname, ""),
                "is_exported": not name.startswith("_"),
            }
            symbols.append(sym)
            stack.append({"indent": indent, "kind": kind, "key": key, "qname": qname, "symbol": sym})
        last_code_line = lineno

    for entry in stack:
        close_scope(entry, last_code_line)
    symbols.sort(key=lambda s: (s["start_line"], -s["end_line"]))
    return symbols, []


# ---------------------------------------------------------------------------
# Лексер C-подобных языков
# ---------------------------------------------------------------------------


class _Tok(NamedTuple):
    kind: str      # name | number | string | op
    value: str
    line: int
    start: int
    end: int


_CLIKE_LANGS = frozenset({
    "javascript", "typescript", "go", "rust", "java", "csharp",
    "c", "cpp", "kotlin", "swift", "php",
})
_TRIPLE_STRING_LANGS = frozenset({"java", "kotlin", "swift", "csharp"})

#: Многосимвольные операторы (сначала длинные).
_OPS = tuple(sorted((
    "<<=", ">>=", ">>>", "===", "!==", "<=>", "**=", "??=", "...",
    "=>", "->", "::", "==", "!=", "<=", ">=", "&&", "||", "++", "--",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<", ">>", "**",
    "..=", "..", ":=", "<-", "!!", "?:", "?.",
), key=len, reverse=True))

_JS_REGEX_PREV_OPS = frozenset({
    "=", "(", "[", "{", ",", ";", ":", "!", "?", "&", "|", "+", "-", "*",
    "%", "^", "~", "<", ">", "=>", "==", "===", "!=", "!==", "&&", "||",
    "??", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "~=", "return",
})
_JS_REGEX_PREV_WORDS = frozenset({
    "return", "case", "throw", "else", "do", "typeof", "instanceof", "in",
    "of", "new", "delete", "void", "yield", "await",
})


def _is_ident_start(ch: str) -> bool:
    return (
        ch == "_" or ch == "$" or ch.isalpha()
        or unicodedata.category(ch) == "Nl"
    )


def _is_ident_part(ch: str) -> bool:
    return (
        ch.isalnum() or ch in "_$"
        or unicodedata.category(ch) in ("Mn", "Mc", "Pc")
    )


def _rust_raw_string_end(text: str, i: int) -> tuple[int, int, int] | None:
    """Если в i начинается Rust raw-string, вернуть (конец, начало, конец тела)."""
    n = len(text)
    j = i
    if j < n and text[j] in "bc":
        j += 1
    if j >= n or text[j] != "r":
        return None
    j += 1
    hashes = 0
    while j < n and text[j] == "#":
        hashes += 1
        j += 1
    if j >= n or text[j] != '"':
        return None
    content_start = j + 1
    closing = '"' + "#" * hashes
    pos = text.find(closing, content_start)
    if pos == -1:
        return n, content_start, n
    return pos + len(closing), content_start, pos


def _rust_char_end(text: str, i: int) -> int | None:
    """Конец Rust char-литерала в i, либо None (это lifetime)."""
    n = len(text)
    if i + 1 >= n:
        return None
    if text[i + 1] == "\\":
        j = i + 2
        limit = min(n, i + 14)
        while j < limit and text[j] not in "'\n":
            j += 1
        return j + 1 if j < limit and text[j] == "'" else None
    if i + 2 < n and text[i + 1] != "\n" and text[i + 2] == "'":
        return i + 3
    return None


def _tokenize_clike(text: str, lang: str) -> list[_Tok]:
    """Лексер для C-подобных языков: строки/комментарии не ломают скобки."""
    n = len(text)
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
    tokens: list[_Tok] = []

    def line_at(pos: int) -> int:
        return bisect.bisect_right(line_starts, pos)

    def emit(kind: str, start: int, end: int, value: str | None = None) -> _Tok:
        tok = _Tok(kind, text[start:end] if value is None else value, line_at(start), start, end)
        tokens.append(tok)
        return tok

    def prev_tok() -> _Tok | None:
        return tokens[-1] if tokens else None

    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue

        # Комментарии // и /* */.
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            if lang == "rust":
                depth = 1
                j = i + 2
                while j < n and depth > 0:
                    if text.startswith("/*", j):
                        depth += 1
                        j += 2
                    elif text.startswith("*/", j):
                        depth -= 1
                        j += 2
                    else:
                        j += 1
                i = j
            else:
                j = text.find("*/", i + 2)
                i = n if j < 0 else j + 2
            continue

        # PHP: #-комментарии, но не PHP 8-атрибуты #[...].
        if lang == "php" and ch == "#":
            if i + 1 < n and text[i + 1] == "[":
                pass
            else:
                j = text.find("\n", i)
                i = n if j < 0 else j
                continue

        # Rust raw strings и char/lifetime.
        if lang == "rust" and ch in "bcr":
            raw = _rust_raw_string_end(text, i)
            if raw is not None:
                end, c_start, c_end = raw
                emit("string", i, end, text[c_start:c_end])
                i = end
                continue
        if lang == "rust" and ch == "'":
            char_end = _rust_char_end(text, i)
            if char_end is not None:
                emit("string", i, char_end, text[i + 1:char_end - 1])
                i = char_end
                continue
            emit("op", i, i + 1)
            i += 1
            continue

        # C# verbatim string @"...".
        if lang == "csharp" and ch == "@" and i + 1 < n and text[i + 1] == '"':
            j = i + 2
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            emit("string", i, j, text[i + 2:max(i + 2, j - 1)])
            i = j
            continue

        # Тройные кавычки (Java/Kotlin/Swift/C# text blocks).
        if lang in _TRIPLE_STRING_LANGS and text.startswith('"""', i):
            j = text.find('"""', i + 3)
            if j < 0:
                content_end = n
                end = n
            else:
                content_end = j
                end = j + 3
            emit("string", i, end, text[i + 3:content_end])
            i = end
            continue

        # JS/TS regex-литералы (эвристика по предыдущему токену).
        if lang in ("javascript", "typescript") and ch == "/":
            prev = prev_tok()
            regex_ok = prev is None
            if prev is not None:
                if prev.kind == "op":
                    regex_ok = prev.value in _JS_REGEX_PREV_OPS
                elif prev.kind == "name":
                    regex_ok = prev.value in _JS_REGEX_PREV_WORDS
            if regex_ok:
                j = i + 1
                in_class = False
                closed = False
                while j < n and text[j] not in "\n\r":
                    c = text[j]
                    if c == "\\":
                        j += 2
                        continue
                    if c == "[":
                        in_class = True
                    elif c == "]":
                        in_class = False
                    elif c == "/" and not in_class:
                        j += 1
                        closed = True
                        break
                    j += 1
                if closed:
                    while j < n and text[j].isalpha():
                        j += 1
                    emit("string", i, j, text[i:j])
                    i = j
                    continue

        # Обычные строки/символы/шаблоны.
        if ch in ('"', "'", "`"):
            quote = ch
            j = i + 1
            while j < n:
                c = text[j]
                if c == "\\":
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                if c == "\n" and quote != "`":
                    break
                j += 1
            end = min(j, n)
            if end > i + 1 and end <= n and text[end - 1] == quote and end - 1 >= i + 1:
                content = text[i + 1:end - 1]
            else:
                content = text[i + 1:end]
            emit("string", i, end, content)
            i = end
            continue

        # Идентификаторы.
        if _is_ident_start(ch):
            j = i + 1
            while j < n and _is_ident_part(text[j]):
                j += 1
            emit("name", i, j)
            i = j
            continue

        # Числа.
        if ch.isdigit():
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "._'"):
                j += 1
            emit("number", i, j)
            i = j
            continue

        # Операторы.
        matched = None
        for op in _OPS:
            if text.startswith(op, i):
                matched = op
                break
        if matched is not None:
            emit("op", i, i + len(matched))
            i += len(matched)
        else:
            emit("op", i, i + 1)
            i += 1

    return tokens


# ---------------------------------------------------------------------------
# Docstring из комментария перед объявлением
# ---------------------------------------------------------------------------


def _doc_line_markers(lang: str) -> tuple[str, ...]:
    if lang in ("ruby", "shell"):
        return ("#",)
    if lang == "sql":
        return ("--",)
    if lang == "php":
        return ("//", "#")
    if lang == "rust":
        return ("///", "//!")
    return ("//",)


def _clean_block_comment(raw: str) -> str:
    text = raw.strip()
    if text.startswith("/**"):
        text = text[3:]
    elif text.startswith("/*"):
        text = text[2:]
    if text.endswith("*/"):
        text = text[:-2]
    cleaned: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("*"):
            line = line[1:]
        if line.startswith(" "):
            line = line[1:]
        cleaned.append(line)
    return inspect.cleandoc("\n".join(cleaned)).strip()


def _extract_doc_comment(lines: list[str], start_line: int, lang: str) -> str:
    """Вернуть текст комментария непосредственно перед строкой start_line."""
    if not lines or start_line <= 1:
        return ""
    idx = min(start_line - 2, len(lines) - 1)
    markers = _doc_line_markers(lang)

    # Пропускаем пустые строки и строки аннотаций/атрибутов между
    # комментарием и объявлением.
    while idx >= 0:
        s = lines[idx].strip()
        if not s:
            idx -= 1
            continue
        if s.startswith("@") or s.startswith("#[") or s.startswith("#!["):
            idx -= 1
            continue
        if s.startswith("[[") or (s.startswith("[") and s.endswith("]")):
            idx -= 1
            continue
        break
    if idx < 0:
        return ""
    s = lines[idx].strip()

    is_line_comment = any(s.startswith(m) for m in markers)
    if s.endswith("*/") and not is_line_comment:
        collected: list[str] = []
        j = idx
        while j >= 0:
            line = lines[j]
            collected.append(line)
            if "/*" in line:
                if not line.lstrip().startswith("/*"):
                    return ""
                break
            j -= 1
        if j < 0:
            return ""
        raw = "\n".join(reversed(collected))
        return _clip(_clean_block_comment(raw), 800)

    marker = None
    for candidate in markers:
        if s.startswith(candidate):
            marker = candidate
            break
    if marker is None:
        return ""
    parts: list[str] = []
    j = idx
    while j >= 0:
        t = lines[j].strip()
        if t.startswith("#!"):
            break
        if t.startswith(marker):
            parts.append(t[len(marker):].strip())
            j -= 1
        else:
            break
    text = inspect.cleandoc("\n".join(reversed(parts))).strip()
    return _clip(text, 800)


# ---------------------------------------------------------------------------
# Черновики символов и общий финализатор для эвристических парсеров
# ---------------------------------------------------------------------------


class _Draft:
    __slots__ = (
        "name", "kind", "start_tok", "end_tok", "start_line", "end_line",
        "signature", "docstring", "exported", "parent", "parent_hint",
        "extra_prefix", "qualified_name", "local_key", "parent_key",
    )

    def __init__(
        self,
        name: str,
        kind: str,
        start_tok: int,
        end_tok: int,
        start_line: int,
        end_line: int,
        signature: str,
        docstring: str,
        exported: bool,
        parent: "_Draft | None",
        parent_hint: str,
        extra_prefix: str,
    ) -> None:
        self.name = name
        self.kind = kind
        self.start_tok = start_tok
        self.end_tok = end_tok
        self.start_line = start_line
        self.end_line = end_line
        self.signature = signature
        self.docstring = docstring
        self.exported = exported
        self.parent = parent
        self.parent_hint = parent_hint
        self.extra_prefix = extra_prefix
        self.qualified_name = ""
        self.local_key = ""
        self.parent_key = ""


class _Builder:
    def __init__(self, text: str, lang: str, tokens: list[_Tok]) -> None:
        self.text = text
        self.lang = lang
        self.tokens = tokens
        self.lines = text.splitlines()
        self.drafts: list[_Draft] = []
        self.edges: list[dict] = []
        self.call_skip: set[int] = set()

    def slice_signature(self, start: int, end_exclusive: int) -> str:
        if end_exclusive <= start or start >= len(self.tokens):
            return ""
        end_exclusive = min(end_exclusive, len(self.tokens))
        raw = self.text[self.tokens[start].start:self.tokens[end_exclusive - 1].end]
        return _clip(_one_line(raw), 300)

    def mark_skip(self, start: int, end_exclusive: int) -> None:
        for idx in range(max(0, start), min(end_exclusive, len(self.tokens))):
            self.call_skip.add(idx)

    def add(
        self,
        name: str,
        kind: str,
        start: int,
        end: int,
        *,
        parent: _Draft | None = None,
        parent_hint: str = "",
        extra_prefix: str = "",
        exported: bool = False,
        signature: str | None = None,
        doc: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> _Draft:
        tokens = self.tokens
        if start_line is None:
            start_line = tokens[start].line
        if end_line is None:
            end_line = tokens[end].line
        if signature is None:
            signature = self.slice_signature(start, end + 1)
        if doc is None:
            doc = _extract_doc_comment(self.lines, start_line, self.lang)
        draft = _Draft(
            name, kind, start, end, int(start_line), int(end_line),
            _clip(_one_line(signature), 300),
            _clip(inspect.cleandoc(doc).strip() if doc else "", 800),
            bool(exported), parent, parent_hint, extra_prefix,
        )
        self.drafts.append(draft)
        return draft

    def add_edge(
        self,
        kind: str,
        dst_name: str,
        line: int,
        confidence: float = 1.0,
        *,
        src: _Draft | None = None,
        src_hint: str = "",
        src_tok: int | None = None,
    ) -> None:
        if not dst_name:
            return
        self.edges.append({
            "kind": kind,
            "dst_name": dst_name,
            "line": int(line or 1),
            "confidence": float(confidence),
            "src": src,
            "src_hint": src_hint,
            "src_tok": src_tok,
        })

    # -- финализация --------------------------------------------------------
    def finish(self) -> tuple[list[dict], list[dict]]:
        drafts = self.drafts

        # 1. Разрешаем отложенные родительские ссылки (Rust impl, C++ Foo::bar).
        by_name: dict[str, list[_Draft]] = {}
        for d in drafts:
            by_name.setdefault(d.name, []).append(d)
        linkable = {"class", "struct", "interface", "trait", "enum", "type", "module"}
        for d in drafts:
            if d.parent is None and d.parent_hint:
                for cand in by_name.get(d.parent_hint, []):
                    if cand is not d and cand.kind in linkable:
                        d.parent = cand
                        break

        # 2. Полные имена.
        visiting: set[int] = set()

        def qname(d: _Draft) -> str:
            if d.qualified_name:
                return d.qualified_name
            marker = id(d)
            if marker in visiting:
                return d.name
            visiting.add(marker)
            try:
                if d.parent is not None:
                    base = qname(d.parent)
                else:
                    base = d.extra_prefix
                d.qualified_name = f"{base}.{d.name}" if base else d.name
            finally:
                visiting.discard(marker)
            return d.qualified_name

        for d in drafts:
            qname(d)

        # 3. Уникальные local_key в порядке исходника.
        ordered = sorted(drafts, key=lambda d: (d.start_tok, -d.end_tok, d.name))
        counts: dict[str, int] = {}
        used: set[str] = set()
        for d in ordered:
            base = d.qualified_name
            count = counts.get(base, 0) + 1
            key = base if count == 1 else f"{base}#{count}"
            while key in used:
                count += 1
                key = f"{base}#{count}"
            counts[base] = count
            used.add(key)
            d.local_key = key
            d.parent_key = d.parent.local_key if d.parent is not None else ""

        # 4. Рёбра: вычисляем src_key (явный draft / hint / вложенность по токену).
        edge_src_tokens = sorted({e["src_tok"] for e in self.edges if e["src"] is None and e["src_tok"] is not None})
        enclosing = _enclosing_drafts(ordered, edge_src_tokens)
        raw_edges: list[dict] = []
        for e in self.edges:
            src_key = ""
            if e["src"] is not None:
                src_key = e["src"].local_key
            elif e.get("src_hint"):
                for cand in by_name.get(e["src_hint"], []):
                    if cand.kind in linkable:
                        src_key = cand.local_key
                        break
            elif e["src_tok"] is not None:
                found = enclosing.get(e["src_tok"])
                if found is not None:
                    src_key = found.local_key
            raw_edges.append({
                "src_key": src_key,
                "kind": e["kind"],
                "dst_name": e["dst_name"],
                "line": e["line"],
                "confidence": e["confidence"],
            })

        symbols = [
            {
                "local_key": d.local_key,
                "parent_key": d.parent_key,
                "name": d.name,
                "qualified_name": d.qualified_name,
                "kind": d.kind,
                "start_line": d.start_line,
                "end_line": d.end_line,
                "signature": d.signature,
                "docstring": d.docstring,
                "tokens": _symbol_tokens(d.name, d.qualified_name, d.docstring),
                "is_exported": bool(d.exported),
            }
            for d in ordered
        ]
        return symbols, _normalise_edges(raw_edges)


def _enclosing_drafts(drafts: list[_Draft], points: list[int]) -> dict[int, _Draft | None]:
    """Для каждого индекса токена найти самого вложенного draft, его содержащего."""
    if not points:
        return {}
    ordered = sorted(drafts, key=lambda d: (d.start_tok, -d.end_tok))
    active: list[_Draft] = []
    result: dict[int, _Draft | None] = {}
    p = 0
    for point in points:
        while p < len(ordered) and ordered[p].start_tok <= point:
            active.append(ordered[p])
            p += 1
        active = [d for d in active if d.end_tok >= point]
        if active:
            result[point] = max(active, key=lambda d: (d.start_tok, -d.end_tok))
        else:
            result[point] = None
    return result


def _match_delim(tokens: list[_Tok], i: int, open_v: str, close_v: str, end: int | None = None) -> int | None:
    """Индекс закрывающей скобки для tokens[i] == open_v."""
    if end is None or end > len(tokens):
        end = len(tokens)
    if i < 0 or i >= end or tokens[i].value != open_v:
        return None
    depth = 0
    j = i
    while j < end:
        value = tokens[j].value
        if value == open_v:
            depth += 1
        elif value == close_v:
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return None


def _skip_angles_forward(tokens: list[_Tok], i: int, end: int | None = None) -> int | None:
    """Пропустить <...> с учётом вложенности; вернуть индекс после '>'."""
    if end is None or end > len(tokens):
        end = len(tokens)
    if i < 0 or i >= end or tokens[i].value != "<":
        return None
    depth = 0
    j = i
    while j < end:
        value = tokens[j].value
        if value == "<":
            depth += 1
        elif value == ">":
            depth -= 1
        elif value == ">>":
            depth -= 2
        elif value == ">>>":
            depth -= 3
        elif value in ("=>", "->", ">=", "<="):
            pass
        if depth == 0:
            return j + 1
        if depth < 0:
            return None
        j += 1
    return None


# ---------------------------------------------------------------------------
# JavaScript / TypeScript
# ---------------------------------------------------------------------------


_JS_TYPE_MODIFIERS = frozenset({"export", "default", "declare", "abstract"})
_JS_MEMBER_MODIFIERS = frozenset({
    "public", "private", "protected", "static", "readonly", "abstract",
    "override", "declare", "async", "get", "set", "accessor",
})
_JS_RESERVED = frozenset({
    "extends", "implements", "default", "class", "function", "return", "if",
    "else", "for", "while", "new", "delete", "typeof", "instanceof", "in",
    "of", "switch", "case", "throw", "try", "catch", "finally", "var", "let",
    "const", "import", "export", "await", "yield", "interface", "enum", "type",
    "namespace", "module", "declare", "abstract", "public", "private",
    "protected", "readonly", "static",
})
_JS_CONTINUATION_START = frozenset({
    ".", "?.", "+", "-", "*", "/", "%", "&&", "||", "??", "?", ":", "=>",
    "=", "==", "===", "!=", "!==", "<", ">", "<=", ">=", "&", "|", "^",
    ",", "instanceof", "in",
})
_JS_CONTINUATION_END = frozenset({
    "=", "+", "-", "*", "/", "%", "&&", "||", "??", "?", ":", ",", ".",
    "?.", "=>", "(", "[", "{", "==", "===", "!=", "!==", "<", ">", "<=",
    ">=", "&", "|", "^", "new", "typeof", "await",
})


def _find_top_level_brace(tokens: list[_Tok], start: int, end: int) -> int | None:
    j = start
    while j < end:
        value = tokens[j].value
        if value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "{":
            return j
        if value == ";":
            return None
        j += 1
    return None


def _find_js_terminator(tokens: list[_Tok], start: int, end: int) -> tuple[str | None, int | None]:
    """После ')' метода/функции: найти '{' тела или ';' прототипа."""
    j = start
    while j < end:
        value = tokens[j].value
        if value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            if close is None:
                return None, None
            j = close + 1
            continue
        if value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is None:
                return None, None
            j = close + 1
            continue
        if value == "{":
            return "brace", j
        if value == ";":
            return "semi", j
        j += 1
    return None, None


def _find_top_level_eq(tokens: list[_Tok], start: int, end: int) -> int | None:
    j = start
    while j < end:
        value = tokens[j].value
        if value == "=":
            return j
        if value in ("(", "[", "{"):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]", "{": "}"}[value], end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
                continue
        if value in (";", ","):
            return None
        j += 1
    return None


def _find_top_level_arrow(tokens: list[_Tok], start: int, end: int) -> int | None:
    j = start
    while j < end:
        value = tokens[j].value
        if value == "=>":
            return j
        if value in ("(", "[", "{"):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]", "{": "}"}[value], end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
                continue
        if value in (";", ","):
            return None
        j += 1
    return None


def _find_js_var_end(tokens: list[_Tok], start: int, end: int) -> int | None:
    """Конец инициализатора/выражения (по ';', ',' или ASI-переносу строки)."""
    j = start
    while j < end:
        value = tokens[j].value
        if value == ";":
            return j
        if value == ",":
            return j - 1 if j > start else start
        if value in ("(", "[", "{"):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]", "{": "}"}[value], end)
            if close is None:
                return end - 1
            j = close + 1
            continue
        if j > start and tokens[j].line > tokens[j - 1].line:
            if value not in _JS_CONTINUATION_START and tokens[j - 1].value not in _JS_CONTINUATION_END:
                return j - 1
        j += 1
    return end - 1 if end > start else None


def _js_arrow_prefix_ok(tokens: list[_Tok], rhs: int, arrow: int) -> bool:
    p = rhs
    if p < arrow and tokens[p].value == "async":
        p += 1
    if p >= arrow:
        return False
    if tokens[p].value == "<":
        after = _skip_angles_forward(tokens, p, arrow)
        if after is None or after > arrow:
            return False
        p = after
    if p < arrow and tokens[p].value == "(":
        close = _match_delim(tokens, p, "(", ")", arrow + 1)
        if close is None or close >= arrow:
            return False
        p = close + 1
        if p == arrow:
            return True
        return tokens[p].value == ":"
    if p + 1 == arrow and tokens[p].kind == "name":
        return True
    return False


def _js_member_boundary(tokens: list[_Tok], i: int, start: int) -> bool:
    if i == start:
        return True
    if tokens[i - 1].value in (";", "}"):
        return True
    return tokens[i].line > tokens[i - 1].line


def _js_member_exported(mods: Iterable[str], name: str) -> bool:
    mods = set(mods)
    if "private" in mods or "protected" in mods:
        return False
    return not (name.startswith("#") or name.startswith("_"))


def _js_add_header_edges(b: _Builder, draft: _Draft, m: int, body: int) -> None:
    tokens = b.tokens
    j = m
    while j < body:
        if tokens[j].kind == "name" and tokens[j].value in ("extends", "implements"):
            mode = "inherits" if tokens[j].value == "extends" else "implements"
            j += 1
            while j < body:
                if tokens[j].kind == "name" and tokens[j].value in ("extends", "implements"):
                    break
                if tokens[j].value in (",", "&"):
                    j += 1
                    continue
                if tokens[j].kind != "name":
                    j += 1
                    continue
                parts = [tokens[j].value]
                line = tokens[j].line
                j += 1
                while j + 1 < body and tokens[j].value == "." and tokens[j + 1].kind == "name":
                    parts.append(tokens[j + 1].value)
                    j += 2
                if j < body and tokens[j].value == "<":
                    after = _skip_angles_forward(tokens, j, body)
                    if after is not None:
                        j = after
                if j < body and tokens[j].value == "(":
                    close = _match_delim(tokens, j, "(", ")", body)
                    j = close + 1 if close is not None else body
                b.add_edge(mode, ".".join(parts), line, 1.0, src=draft)
            continue
        j += 1


def _js_parse_region(
    b: _Builder, start: int, end: int, ctx: str, parent: _Draft | None,
) -> int:
    tokens = b.tokens
    i = start
    while i < end:
        if ctx in ("class", "interface"):
            if _js_member_boundary(tokens, i, start):
                nxt = _try_js_member(b, i, end, ctx, parent)
                if nxt is not None:
                    i = nxt
                    continue
            value = tokens[i].value
            if value in ("{", "(", "["):
                close = _match_delim(tokens, i, value, {"{": "}", "(": ")", "[": "]"}[value], end)
                i = close + 1 if close is not None else i + 1
                continue
            i += 1
            continue

        nxt = _try_js_decl(b, i, end, ctx, parent)
        if nxt is not None:
            i = nxt
            continue
        value = tokens[i].value
        if value == "{":
            close = _match_delim(tokens, i, "{", "}", end)
            if close is None:
                i += 1
                continue
            child_ctx = "function" if ctx == "function" else "block"
            _js_parse_region(b, i + 1, close, child_ctx, parent)
            i = close + 1
            continue
        i += 1
    return i


def _try_js_decl(b: _Builder, i: int, end: int, ctx: str, parent: _Draft | None) -> int | None:
    nxt = _try_js_type_decl(b, i, end, parent)
    if nxt is not None:
        return nxt
    nxt = _try_js_function_decl(b, i, end, parent)
    if nxt is not None:
        return nxt
    return _try_js_var_decl(b, i, end, ctx, parent)


def _try_js_type_decl(b: _Builder, i: int, end: int, parent: _Draft | None) -> int | None:
    tokens = b.tokens
    j = i
    exported = False
    while j < end and tokens[j].kind == "name" and tokens[j].value in _JS_TYPE_MODIFIERS:
        if tokens[j].value == "export":
            exported = True
        j += 1
    if j >= end or tokens[j].value not in ("class", "interface", "enum", "type"):
        return None
    keyword = tokens[j].value
    k = j + 1
    if k >= end or tokens[k].kind != "name" or tokens[k].value in _JS_RESERVED:
        return None
    name = tokens[k].value
    line = tokens[k].line

    if keyword == "type":
        m = k + 1
        if m < end and tokens[m].value == "<":
            after = _skip_angles_forward(tokens, m, end)
            if after is None:
                return None
            m = after
        if m >= end or tokens[m].value != "=":
            return None
        alias_end = _find_js_var_end(tokens, m + 1, end)
        if alias_end is None:
            return None
        b.add(
            name, "type", i, alias_end, parent=parent, exported=exported,
            signature=b.slice_signature(i, alias_end + 1),
        )
        b.mark_skip(i, alias_end + 1)
        return alias_end + 1

    m = k + 1
    if m < end and tokens[m].value == "<":
        after = _skip_angles_forward(tokens, m, end)
        if after is None:
            return None
        m = after
    body = _find_top_level_brace(tokens, m, end)
    if body is None:
        return None
    close = _match_delim(tokens, body, "{", "}", end)
    if close is None:
        close = end - 1
    kind = {"class": "class", "interface": "interface", "enum": "enum"}[keyword]
    draft = b.add(
        name, kind, i, close, parent=parent, exported=exported,
        signature=b.slice_signature(i, body),
    )
    b.mark_skip(i, body + 1)
    if keyword in ("class", "interface"):
        _js_add_header_edges(b, draft, m, body)
        if close > body + 1:
            _js_parse_region(b, body + 1, close, kind, draft)
    return close + 1


def _try_js_function_decl(
    b: _Builder, i: int, end: int, parent: _Draft | None,
) -> int | None:
    tokens = b.tokens
    j = i
    exported = False
    while j < end and tokens[j].kind == "name" and tokens[j].value in ("export", "default", "declare"):
        if tokens[j].value == "export":
            exported = True
        j += 1
    if j < end and tokens[j].value == "async":
        j += 1
    if j >= end or tokens[j].value != "function":
        return None
    j += 1
    if j < end and tokens[j].value == "*":
        j += 1
    if j >= end or tokens[j].kind != "name" or tokens[j].value in _JS_RESERVED:
        return None
    name = tokens[j].value
    j += 1
    if j < end and tokens[j].value == "<":
        after = _skip_angles_forward(tokens, j, end)
        if after is None:
            return None
        j = after
    if j >= end or tokens[j].value != "(":
        return None
    close = _match_delim(tokens, j, "(", ")", end)
    if close is None:
        return None
    term_kind, term = _find_js_terminator(tokens, close + 1, end)
    if term_kind is None or term is None:
        return None
    if term_kind == "semi":
        b.add(
            name, "function", i, term, parent=parent, exported=exported,
            signature=b.slice_signature(i, term + 1),
        )
        b.mark_skip(i, term + 1)
        return term + 1
    body = term
    close_body = _match_delim(tokens, body, "{", "}", end)
    if close_body is None:
        close_body = end - 1
    draft = b.add(
        name, "function", i, close_body, parent=parent, exported=exported,
        signature=b.slice_signature(i, body),
    )
    b.mark_skip(i, body + 1)
    if close_body > body + 1:
        _js_parse_region(b, body + 1, close_body, "function", draft)
    return close_body + 1


def _js_finish_function_expr(
    b: _Builder, start: int, end: int, fpos: int, name: str,
    exported: bool, parent: _Draft | None, kind: str,
) -> int | None:
    tokens = b.tokens
    j = fpos + 1
    if j < end and tokens[j].value == "*":
        j += 1
    if j < end and tokens[j].kind == "name":
        j += 1
    if j < end and tokens[j].value == "<":
        after = _skip_angles_forward(tokens, j, end)
        if after is None:
            return None
        j = after
    if j >= end or tokens[j].value != "(":
        return None
    close = _match_delim(tokens, j, "(", ")", end)
    if close is None:
        return None
    term_kind, term = _find_js_terminator(tokens, close + 1, end)
    if term_kind != "brace" or term is None:
        return None
    body = term
    close_body = _match_delim(tokens, body, "{", "}", end)
    if close_body is None:
        return None
    draft = b.add(
        name, kind, start, close_body, parent=parent, exported=exported,
        signature=b.slice_signature(start, body),
    )
    b.mark_skip(start, body + 1)
    if close_body > body + 1:
        _js_parse_region(b, body + 1, close_body, "function", draft)
    return close_body + 1


def _js_finish_arrow_binding(
    b: _Builder, start: int, end: int, name: str, exported: bool,
    parent: _Draft | None, arrow_idx: int, kind: str,
) -> int:
    tokens = b.tokens
    after = arrow_idx + 1
    if after < end and tokens[after].value == "{":
        close = _match_delim(tokens, after, "{", "}", end)
        if close is None:
            close = end - 1
        draft = b.add(
            name, kind, start, close, parent=parent, exported=exported,
            signature=b.slice_signature(start, arrow_idx + 1),
        )
        b.mark_skip(start, arrow_idx + 1)
        if close > after + 1:
            _js_parse_region(b, after + 1, close, "function", draft)
        return close + 1
    if after >= end:
        end_tok = arrow_idx
    else:
        found = _find_js_var_end(tokens, after, end)
        if found is None or found < after:
            found = end - 1
        end_tok = max(arrow_idx, found)
    b.add(
        name, kind, start, end_tok, parent=parent, exported=exported,
        signature=b.slice_signature(start, arrow_idx + 1),
    )
    b.mark_skip(start, arrow_idx + 1)
    return end_tok + 1


def _try_js_var_decl(
    b: _Builder, i: int, end: int, ctx: str, parent: _Draft | None,
) -> int | None:
    tokens = b.tokens
    j = i
    exported = False
    while j < end and tokens[j].kind == "name" and tokens[j].value in ("export", "default", "declare"):
        if tokens[j].value == "export":
            exported = True
        j += 1
    if j >= end or tokens[j].value not in ("const", "let", "var"):
        return None
    decl_kw = tokens[j].value
    k = j + 1
    if k >= end or tokens[k].kind != "name" or tokens[k].value in _JS_RESERVED:
        return None
    name = tokens[k].value
    m = k + 1
    if m < end and tokens[m].value in ("!",):
        m += 1
    if m < end and tokens[m].value == ":":
        eq = _find_top_level_eq(tokens, m + 1, end)
        if eq is None:
            return None
        m = eq
    if m >= end or tokens[m].value != "=":
        return None
    rhs = m + 1
    fpos = rhs
    if fpos < end and tokens[fpos].value == "async":
        fpos += 1
    if fpos < end and tokens[fpos].value == "function":
        return _js_finish_function_expr(b, i, end, fpos, name, exported, parent, "function")
    arrow_idx = _find_top_level_arrow(tokens, rhs, end)
    if arrow_idx is not None and not _js_arrow_prefix_ok(tokens, rhs, arrow_idx):
        arrow_idx = None
    if arrow_idx is not None:
        return _js_finish_arrow_binding(b, i, end, name, exported, parent, arrow_idx, "function")

    # Обычная константа/переменная: только экспортируемые или UPPER_CASE
    # на верхнем уровне (не тащим в граф все локальные const).
    if ctx in ("module", "block") and (exported or name.isupper()):
        var_end = _find_js_var_end(tokens, rhs, end)
        if var_end is None:
            var_end = end - 1
        kind = "const" if decl_kw == "const" else "variable"
        b.add(
            name, kind, i, var_end, parent=parent, exported=exported,
            signature=b.slice_signature(i, var_end + 1),
        )
        return var_end + 1
    return None


def _try_js_member(
    b: _Builder, i: int, end: int, ctx: str, parent: _Draft | None,
) -> int | None:
    tokens = b.tokens
    j = i
    mods: list[str] = []
    while j < end and tokens[j].kind == "name" and tokens[j].value in _JS_MEMBER_MODIFIERS:
        if j + 1 >= end:
            break
        if tokens[j + 1].value in ("(", "<", "?", "!", "=", ":", ";", ",", ")"):
            break
        mods.append(tokens[j].value)
        j += 1
    if j < end and tokens[j].value == "*":
        j += 1
    hashed = False
    if j < end and tokens[j].value == "#":
        hashed = True
        j += 1
    if j >= end or tokens[j].kind != "name":
        return None
    name = ("#" + tokens[j].value) if hashed else tokens[j].value
    k = j + 1
    if k < end and tokens[k].value in ("?", "!"):
        k += 1
    if k < end and tokens[k].value == "<":
        after = _skip_angles_forward(tokens, k, end)
        if after is None:
            return None
        k = after
    if k >= end or tokens[k].value != "(":
        if ctx == "class":
            return _try_js_field_arrow(b, i, end, j, parent, mods, hashed)
        return None
    close = _match_delim(tokens, k, "(", ")", end)
    if close is None:
        return None
    term_kind, term = _find_js_terminator(tokens, close + 1, end)
    if term_kind is None or term is None:
        return None
    exported = _js_member_exported(mods, name)
    if term_kind == "semi":
        has_colon = any(tokens[t].value == ":" for t in range(close + 1, term))
        allowed = (
            ctx == "interface" or "abstract" in mods or "declare" in mods or has_colon
        )
        if ctx == "class" and not allowed:
            return None
        b.add(
            name, "method", i, term, parent=parent, exported=exported,
            signature=b.slice_signature(i, term + 1),
        )
        b.mark_skip(i, term + 1)
        return term + 1
    body = term
    close_body = _match_delim(tokens, body, "{", "}", end)
    if close_body is None:
        close_body = end - 1
    draft = b.add(
        name, "method", i, close_body, parent=parent, exported=exported,
        signature=b.slice_signature(i, body),
    )
    b.mark_skip(i, body + 1)
    if close_body > body + 1:
        _js_parse_region(b, body + 1, close_body, "function", draft)
    return close_body + 1


def _try_js_field_arrow(
    b: _Builder, i: int, end: int, name_idx: int, parent: _Draft | None,
    mods: list[str], hashed: bool,
) -> int | None:
    tokens = b.tokens
    name = ("#" if hashed else "") + tokens[name_idx].value
    j = name_idx + 1
    if j < end and tokens[j].value in ("?", "!"):
        j += 1
    if j < end and tokens[j].value == ":":
        eq = _find_top_level_eq(tokens, j + 1, end)
        if eq is None:
            return None
        j = eq
    if j >= end or tokens[j].value != "=":
        return None
    rhs = j + 1
    exported = _js_member_exported(mods, name)
    fpos = rhs
    if fpos < end and tokens[fpos].value == "async":
        fpos += 1
    if fpos < end and tokens[fpos].value == "function":
        return _js_finish_function_expr(b, i, end, fpos, name, exported, parent, "method")
    arrow = _find_top_level_arrow(tokens, rhs, end)
    if arrow is None or not _js_arrow_prefix_ok(tokens, rhs, arrow):
        return None
    return _js_finish_arrow_binding(b, i, end, name, exported, parent, arrow, "method")


def _parse_js(b: _Builder) -> None:
    tokens = b.tokens
    _js_parse_region(b, 0, len(tokens), "module", None)
    _js_scan_imports(b)
    _js_apply_export_lists(b)


def _js_scan_imports(b: _Builder) -> None:
    tokens = b.tokens
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        if tok.kind == "name" and tok.value == "import":
            prev = tokens[i - 1] if i > 0 else None
            nxt = tokens[i + 1] if i + 1 < n else None
            if (
                (prev is not None and prev.value == ".")
                or (nxt is not None and nxt.value in ("(", "."))
                or (nxt is not None and nxt.value in (":", "=", ",", ")", "]", "}", "?"))
            ):
                i += 1
                continue
            # import ... from 'mod'  /  import 'mod'  /  import x = require('mod')
            j = i + 1
            module = None
            module_line = tok.line
            stmt_end = i
            # import "mod";
            if j < n and tokens[j].kind == "string":
                module = tokens[j].value
                module_line = tokens[j].line
                stmt_end = j
            else:
                while j < n:
                    value = tokens[j].value
                    if value == ";":
                        stmt_end = j
                        break
                    if value == "from" and j + 1 < n and tokens[j + 1].kind == "string":
                        module = tokens[j + 1].value
                        module_line = tokens[j + 1].line
                        stmt_end = j + 1
                        break
                    if value == "require" and j + 1 < n and tokens[j + 1].value == "(":
                        close = _match_delim(tokens, j + 1, "(", ")", n)
                        if close is not None and j + 2 < close and tokens[j + 2].kind == "string":
                            module = tokens[j + 2].value
                            module_line = tokens[j + 2].line
                            stmt_end = close
                        break
                    j += 1
            if module:
                b.add_edge("imports", module, module_line, 1.0, src_tok=i)
                b.mark_skip(i, stmt_end + 1)
            i = max(i + 1, stmt_end + 1 if module else i + 1)
            continue
        if tok.kind == "name" and tok.value == "require":
            nxt = tokens[i + 1] if i + 1 < n else None
            if nxt is not None and nxt.value == "(":
                close = _match_delim(tokens, i + 1, "(", ")", n)
                if close is not None and i + 2 < close and tokens[i + 2].kind == "string":
                    module = tokens[i + 2].value
                    b.add_edge("imports", module, tokens[i + 2].line, 0.95, src_tok=i)
                    b.mark_skip(i, i + 1)
            i += 1
            continue
        i += 1


def _js_apply_export_lists(b: _Builder) -> None:
    """Пометить is_exported для ``export { a, b as c }`` и ``export default a``."""
    tokens = b.tokens
    by_name: dict[str, list[_Draft]] = {}
    for d in b.drafts:
        by_name.setdefault(d.name, []).append(d)
    n = len(tokens)
    i = 0
    while i < n:
        if tokens[i].value == "export":
            j = i + 1
            if j < n and tokens[j].value == "{":
                close = _match_delim(tokens, j, "{", "}", n)
                if close is not None:
                    k = j + 1
                    while k < close:
                        if tokens[k].kind == "name":
                            local = tokens[k].value
                            # a as b: экспортируется локальное имя a.
                            for d in by_name.get(local, []):
                                d.exported = True
                            # пропустить "as alias"
                            if k + 1 < close and tokens[k + 1].value == "as":
                                k += 2
                                continue
                        k += 1
            elif j < n and tokens[j].value == "default":
                name_tok = tokens[j + 1] if j + 1 < n else None
                if name_tok is not None and name_tok.kind == "name":
                    for d in by_name.get(name_tok.value, []):
                        d.exported = True
        i += 1


# ---------------------------------------------------------------------------
# Вызовы (эвристический скан токенов) — общий для C-подобных языков
# ---------------------------------------------------------------------------


_CALL_KEYWORDS: dict[str, frozenset[str]] = {
    "javascript": frozenset({
        "if", "else", "for", "while", "do", "switch", "case", "default",
        "return", "break", "continue", "throw", "try", "catch", "finally",
        "new", "delete", "typeof", "instanceof", "in", "of", "void", "await",
        "yield", "function", "class", "extends", "implements", "import",
        "export", "from", "as", "with", "debugger", "super", "this",
    }),
    "typescript": frozenset({
        "if", "else", "for", "while", "do", "switch", "case", "default",
        "return", "break", "continue", "throw", "try", "catch", "finally",
        "new", "delete", "typeof", "instanceof", "in", "of", "void", "await",
        "yield", "function", "class", "extends", "implements", "import",
        "export", "from", "as", "with", "debugger", "super", "this",
        "interface", "type", "enum", "namespace", "declare", "abstract",
        "keyof", "infer", "is", "asserts", "readonly", "public", "private",
        "protected", "satisfies", "unique", "override",
    }),
    "go": frozenset({
        "break", "default", "func", "interface", "select", "case", "defer",
        "go", "map", "struct", "chan", "else", "goto", "package", "switch",
        "const", "fallthrough", "if", "range", "type", "continue", "for",
        "import", "return", "var",
    }),
    "rust": frozenset({
        "as", "break", "const", "continue", "crate", "else", "enum",
        "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop",
        "match", "mod", "move", "mut", "pub", "ref", "return", "self", "Self",
        "static", "struct", "super", "trait", "true", "type", "unsafe",
        "use", "where", "while", "async", "await", "dyn", "abstract",
        "become", "box", "do", "final", "macro", "override", "priv", "typeof",
        "unsized", "virtual", "yield", "try",
    }),
    "java": frozenset({
        "abstract", "assert", "boolean", "break", "byte", "case", "catch",
        "char", "class", "const", "continue", "default", "do", "double",
        "else", "enum", "extends", "final", "finally", "float", "for", "goto",
        "if", "implements", "import", "instanceof", "int", "interface",
        "long", "native", "new", "package", "private", "protected", "public",
        "return", "short", "static", "strictfp", "super", "switch",
        "synchronized", "this", "throw", "throws", "transient", "try",
        "void", "volatile", "while", "true", "false", "null", "var",
        "record", "sealed", "permits", "yield",
    }),
    "csharp": frozenset({
        "abstract", "as", "base", "bool", "break", "byte", "case", "catch",
        "char", "checked", "class", "const", "continue", "decimal", "default",
        "delegate", "do", "double", "else", "enum", "event", "explicit",
        "extern", "false", "finally", "fixed", "float", "for", "foreach",
        "goto", "if", "implicit", "in", "int", "interface", "internal", "is",
        "lock", "long", "namespace", "new", "null", "object", "operator",
        "out", "override", "params", "private", "protected", "public",
        "readonly", "ref", "return", "sbyte", "sealed", "sizeof", "stackalloc",
        "static", "string", "struct", "switch", "this", "throw", "true",
        "try", "typeof", "uint", "ulong", "unchecked", "unsafe", "ushort",
        "using", "virtual", "void", "volatile", "while", "async", "await",
        "var", "dynamic", "nameof", "when", "where", "yield", "record",
        "init", "required",
    }),
    "c": frozenset({
        "auto", "break", "case", "char", "const", "continue", "default", "do",
        "double", "else", "enum", "extern", "float", "for", "goto", "if",
        "inline", "int", "long", "register", "restrict", "return", "short",
        "signed", "sizeof", "static", "struct", "switch", "typedef", "union",
        "unsigned", "void", "volatile", "while", "_Alignas", "_Alignof",
        "_Atomic", "_Bool", "_Complex", "_Generic", "_Imaginary", "_Noreturn",
        "_Static_assert", "_Thread_local", "true", "false", "nullptr",
    }),
    "cpp": frozenset({
        "alignas", "alignof", "and", "and_eq", "asm", "auto", "bitand",
        "bitor", "bool", "break", "case", "catch", "char", "char8_t",
        "char16_t", "char32_t", "class", "compl", "concept", "const",
        "consteval", "constexpr", "constinit", "const_cast", "continue",
        "co_await", "co_return", "co_yield", "decltype", "default", "delete",
        "do", "double", "dynamic_cast", "else", "enum", "explicit", "export",
        "extern", "false", "float", "for", "friend", "goto", "if", "inline",
        "int", "long", "mutable", "namespace", "new", "noexcept", "not",
        "not_eq", "nullptr", "operator", "or", "or_eq", "private",
        "protected", "public", "register", "reinterpret_cast", "requires",
        "return", "short", "signed", "sizeof", "static", "static_assert",
        "static_cast", "struct", "switch", "template", "this", "thread_local",
        "throw", "true", "try", "typedef", "typeid", "typename", "union",
        "unsigned", "using", "virtual", "void", "volatile", "wchar_t",
        "while", "xor", "xor_eq", "override", "final",
    }),
    "kotlin": frozenset({
        "as", "break", "class", "continue", "do", "else", "false", "for",
        "fun", "if", "in", "interface", "is", "null", "object", "package",
        "return", "super", "this", "throw", "true", "try", "typealias",
        "typeof", "val", "var", "when", "while", "by", "catch", "constructor",
        "delegate", "dynamic", "field", "file", "finally", "import", "init",
        "param", "property", "receiver", "setparam", "where", "actual",
        "abstract", "annotation", "companion", "const", "crossinline", "data",
        "enum", "expect", "external", "final", "infix", "inline", "inner",
        "internal", "lateinit", "noinline", "open", "operator", "out",
        "override", "private", "protected", "public", "reified", "sealed",
        "suspend", "tailrec", "vararg",
    }),
    "swift": frozenset({
        "associatedtype", "class", "deinit", "enum", "extension",
        "fileprivate", "func", "import", "init", "inout", "internal", "let",
        "open", "operator", "private", "precedencegroup", "protocol", "public",
        "rethrows", "static", "struct", "subscript", "typealias", "var",
        "break", "case", "catch", "continue", "default", "defer", "do",
        "else", "fallthrough", "for", "guard", "if", "in", "repeat", "return",
        "throw", "switch", "where", "while", "as", "false", "is", "nil",
        "self", "Self", "super", "throws", "true", "try", "async", "await",
    }),
    "php": frozenset({
        "abstract", "and", "array", "as", "break", "callable", "case", "catch",
        "class", "clone", "const", "continue", "declare", "default", "die",
        "do", "echo", "else", "elseif", "empty", "enddeclare", "endfor",
        "endforeach", "endif", "endswitch", "endwhile", "eval", "exit",
        "extends", "final", "finally", "fn", "for", "foreach", "function",
        "global", "goto", "if", "implements", "include", "include_once",
        "instanceof", "insteadof", "interface", "isset", "list", "match",
        "namespace", "new", "or", "print", "private", "protected", "public",
        "readonly", "require", "require_once", "return", "static", "switch",
        "throw", "trait", "try", "unset", "use", "var", "while", "xor",
        "yield", "true", "false", "null", "self", "parent",
    }),
}


def _callee_path(tokens: list[_Tok], i: int, seps: set[str]) -> str:
    """Собрать цепочку вида ``this.db.get`` / ``pkg::foo`` для имени в i."""
    prefix: list[tuple[str, str]] = []
    j = i - 1
    while j >= 1:
        sep = tokens[j].value
        if sep not in seps:
            break
        k = j - 1
        if tokens[k].value in (">", ">>") and sep == "::":
            depth = 0
            p = k
            while p >= 0:
                value = tokens[p].value
                if value == ">":
                    depth += 1
                elif value == ">>":
                    depth += 2
                elif value == "<":
                    depth -= 1
                elif value in (";", "{", "}", "=", "=>", ","):
                    depth = 999
                    break
                if depth == 0:
                    break
                p -= 1
            if depth == 0 and p >= 0 and tokens[p].value == "<":
                k = p - 1
        if k >= 0 and (tokens[k].kind == "name" or tokens[k].value in ("this", "super", "self", "Self", "$this", "cls")):
            prefix.append((sep, tokens[k].value))
            j = k - 1
        else:
            break
    out = tokens[i].value
    for sep, name in prefix:
        out = name + sep + out
    return out


def _looks_like_type_args(tokens: list[_Tok], start: int, after: int) -> bool:
    if after <= start + 2:
        return False
    banned = {
        ";", "{", "}", "=", "==", "!=", "===", "!==", "&&", "||", "+", "-",
        "/", "%", "&", "|", "^", "!", "~", ":=", "<-", "=>",
    }
    for k in range(start + 1, after - 1):
        if tokens[k].value in banned:
            return False
        if tokens[k].kind == "name" and tokens[k].value in (
            "return", "if", "while", "for", "new", "const", "let", "var",
        ):
            return False
    return True


def _scan_clike_calls(b: _Builder) -> None:
    tokens = b.tokens
    n = len(tokens)
    lang = b.lang
    skip = set(b.call_skip)

    # Rust attributes: #[derive(...)] и т.п. — не вызовы.
    if lang == "rust":
        i = 0
        while i < n:
            if tokens[i].value == "#":
                bracket = i + 1
                if bracket < n and tokens[bracket].value == "!":
                    bracket += 1
                if bracket < n and tokens[bracket].value == "[":
                    close = _match_delim(tokens, bracket, "[", "]", n)
                    if close is not None:
                        skip.update(range(i, close + 1))
                        i = close + 1
                        continue
            i += 1

    # Java/Kotlin/Swift/JS/TS аннотации и декораторы: @Foo(...) — не вызов.
    if lang in ("java", "kotlin", "swift", "typescript", "javascript"):
        i = 0
        while i < n:
            if tokens[i].value == "@":
                j = i + 1
                if j < n and tokens[j].kind == "name":
                    j += 1
                    while j + 1 < n and tokens[j].value == "." and tokens[j + 1].kind == "name":
                        j += 2
                    if j < n and tokens[j].value == "(":
                        close = _match_delim(tokens, j, "(", ")", n)
                        if close is not None:
                            skip.update(range(i, close + 1))
                            i = close + 1
                            continue
                    skip.update(range(i, j))
                    i = j
                    continue
            i += 1

    # C/C++: строки препроцессора (включая продолжения) — не код вызовов.
    if lang in ("c", "cpp"):
        directive_lines: set[int] = set()
        continued = False
        for lineno, line in enumerate(b.text.splitlines(), 1):
            stripped = line.lstrip()
            if continued or stripped.startswith("#"):
                directive_lines.add(lineno)
                continued = line.rstrip().endswith("\\")
            else:
                continued = False
        for idx, tok in enumerate(tokens):
            if tok.line in directive_lines:
                skip.add(idx)

    seps = {"."}
    if lang in ("javascript", "typescript", "java", "csharp", "kotlin", "swift", "go"):
        seps.add("?.")
    if lang in ("c", "cpp", "php"):
        seps.add("->")
    if lang in ("rust", "cpp", "php"):
        seps.add("::")
    keywords = _CALL_KEYWORDS.get(lang, frozenset())
    generic_langs = {"javascript", "typescript", "java", "csharp", "rust", "kotlin", "swift"}
    prev_decl_words = {"function", "fn", "func", "fun", "def", "class", "interface", "struct", "trait", "enum"}

    for i, tok in enumerate(tokens):
        if tok.kind != "name" or i in skip:
            continue
        name = tok.value
        prev_value = tokens[i - 1].value if i > 0 else ""
        if prev_value == "@":
            continue
        if prev_value in prev_decl_words:
            continue
        j = i + 1
        if lang == "rust" and j + 1 < n and tokens[j].value == "::" and tokens[j + 1].value == "<":
            after = _skip_angles_forward(tokens, j + 1, n)
            if after is not None and after < n and tokens[after].value == "(":
                j = after
        elif lang in generic_langs and j < n and tokens[j].value == "<":
            after = _skip_angles_forward(tokens, j, n)
            if after is not None and after < n and tokens[after].value == "(" and _looks_like_type_args(tokens, j, after):
                j = after
        if j >= n or tokens[j].value != "(":
            continue
        path = _callee_path(tokens, i, seps)
        dotted = path != name
        if not dotted and name in keywords:
            continue
        if path == "new" or path == "return":
            continue
        confidence = 0.9 if not dotted else 0.85
        b.add_edge("calls", path, tok.line, confidence, src_tok=i)


# ---------------------------------------------------------------------------
# Диспетчер не-Python парсеров (Go/Rust/... добавляются ниже)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Go
# ---------------------------------------------------------------------------


def _go_exported(name: str) -> bool:
    return bool(name) and name[0].isupper()


def _go_decl_end(tokens: list[_Tok], start: int, end: int) -> int | None:
    """Конец Go-декларации/типа по ';' или правилу ASI (перенос строки)."""
    if start >= end:
        return None
    j = start
    while j < end:
        if j > start and tokens[j].line > tokens[j - 1].line:
            prev = tokens[j - 1]
            if prev.kind in ("name", "number", "string") or prev.value in (")", "]", "}", "++", "--"):
                return j - 1
        value = tokens[j].value
        if value == ";":
            return j
        if value in ("(", "[", "{"):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]", "{": "}"}[value], end)
            if close is None:
                return end - 1
            j = close + 1
            continue
        j += 1
    return end - 1


def _go_receiver_type(tokens: list[_Tok], open_i: int, close_i: int) -> str:
    names: list[str] = []
    j = open_i + 1
    while j < close_i:
        value = tokens[j].value
        if value == "[":
            close = _match_delim(tokens, j, "[", "]", close_i)
            if close is None:
                break
            j = close + 1
            continue
        if tokens[j].kind == "name":
            names.append(tokens[j].value)
        j += 1
    return names[-1] if names else ""


def _go_scan_imports(b: _Builder) -> None:
    tokens = b.tokens
    n = len(tokens)
    i = 0
    while i < n:
        if tokens[i].kind == "name" and tokens[i].value == "import":
            j = i + 1
            if j < n and tokens[j].value == "(":
                close = _match_delim(tokens, j, "(", ")", n)
                if close is not None:
                    for k in range(j + 1, close):
                        if tokens[k].kind == "string":
                            b.add_edge("imports", tokens[k].value, tokens[k].line, 1.0, src_tok=i)
                    b.mark_skip(i, close + 1)
                    i = close + 1
                    continue
            k = j
            imported = False
            while k < n and tokens[k].line == tokens[i].line and tokens[k].value != ";":
                if tokens[k].kind == "string":
                    b.add_edge("imports", tokens[k].value, tokens[k].line, 1.0, src_tok=i)
                    b.mark_skip(i, k + 1)
                    imported = True
                    break
                k += 1
            i = max(i + 1, (k + 1) if imported else i + 1)
            continue
        i += 1


def _go_parse_interface_body(
    b: _Builder, body_open: int, close: int, iface: _Draft,
) -> None:
    tokens = b.tokens
    i = body_open + 1
    while i < close:
        tok = tokens[i]
        if tok.kind != "name":
            i += 1
            continue
        j = i + 1
        if j < close and tokens[j].value == "(":
            pclose = _match_delim(tokens, j, "(", ")", close)
            if pclose is None:
                i += 1
                continue
            if pclose + 1 >= close or tokens[pclose + 1].line > tokens[pclose].line or tokens[pclose + 1].value == ";":
                decl_end = pclose
            else:
                found = _go_decl_end(tokens, pclose + 1, close)
                decl_end = found if found is not None and found >= pclose else pclose
            b.add(
                tok.value, "method", i, decl_end, parent=iface,
                exported=_go_exported(tok.value),
                signature=b.slice_signature(i, decl_end + 1),
            )
            b.mark_skip(i, decl_end + 1)
            i = decl_end + 1
            continue
        # Встроенный тип/ограничение типа: просто пропускаем строку.
        decl_end = _go_decl_end(tokens, i, close)
        i = (decl_end if decl_end is not None else i) + 1


def _go_parse_type_spec(
    b: _Builder, name_idx: int, end: int, start: int,
) -> int | None:
    tokens = b.tokens
    name = tokens[name_idx].value
    k = name_idx + 1
    if k < end and tokens[k].value == "[":
        close = _match_delim(tokens, k, "[", "]", end)
        if close is None:
            return None
        k = close + 1
    if k < end and tokens[k].value == "=":
        k += 1
    if k < end and tokens[k].value in ("struct", "interface"):
        kind = tokens[k].value
        body = k + 1
        if body < end and tokens[body].value == "{":
            close = _match_delim(tokens, body, "{", "}", end)
            if close is None:
                return None
            draft = b.add(
                name, kind, start, close, exported=_go_exported(name),
                signature=b.slice_signature(start, body),
            )
            b.mark_skip(start, body + 1)
            if kind == "struct":
                # В теле struct нет исполняемого кода.
                b.mark_skip(body, close + 1)
            else:
                _go_parse_interface_body(b, body, close, draft)
            return close + 1
    decl_end = _go_decl_end(tokens, k, end)
    if decl_end is None:
        decl_end = k - 1 if k > 0 else name_idx
    b.add(
        name, "type", start, decl_end, exported=_go_exported(name),
        signature=b.slice_signature(start, decl_end + 1),
    )
    b.mark_skip(start, decl_end + 1)
    return decl_end + 1


def _parse_go_type_decl(b: _Builder, i: int, end: int) -> int | None:
    tokens = b.tokens
    j = i + 1
    if j >= end:
        return None
    if tokens[j].value == "(":
        close = _match_delim(tokens, j, "(", ")", end)
        if close is None:
            return None
        k = j + 1
        while k < close:
            if tokens[k].value == ";":
                k += 1
                continue
            if tokens[k].kind == "name":
                nxt = _go_parse_type_spec(b, k, close, k)
                if nxt is not None and nxt > k:
                    k = nxt
                    continue
            k += 1
        b.mark_skip(i, close + 1)
        return close + 1
    if tokens[j].kind != "name":
        return None
    return _go_parse_type_spec(b, j, end, i)


def _go_find_body(tokens: list[_Tok], start: int, end: int) -> int | None:
    j = start
    while j < end:
        if j > start and tokens[j].line > tokens[j - 1].line:
            prev = tokens[j - 1]
            if prev.kind in ("name", "number", "string") or prev.value in (")", "]", "}"):
                return None
        value = tokens[j].value
        if value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "{":
            return j
        if value == ";":
            return None
        j += 1
    return None


def _parse_go_func_decl(b: _Builder, i: int, end: int) -> int | None:
    tokens = b.tokens
    j = i + 1
    receiver = ""
    if j < end and tokens[j].value == "(":
        rclose = _match_delim(tokens, j, "(", ")", end)
        if rclose is None:
            return None
        receiver = _go_receiver_type(tokens, j, rclose)
        j = rclose + 1
    if j >= end or tokens[j].kind != "name":
        return None
    name = tokens[j].value
    if name in _CALL_KEYWORDS["go"]:
        return None
    j += 1
    if j < end and tokens[j].value == "[":
        close = _match_delim(tokens, j, "[", "]", end)
        if close is None:
            return None
        j = close + 1
    if j >= end or tokens[j].value != "(":
        return None
    pclose = _match_delim(tokens, j, "(", ")", end)
    if pclose is None:
        return None

    body = _go_find_body(tokens, pclose + 1, end)
    kind = "method" if receiver else "function"
    if body is None:
        if pclose + 1 >= end or tokens[pclose + 1].line > tokens[pclose].line or tokens[pclose + 1].value == ";":
            decl_end = pclose
        else:
            found = _go_decl_end(tokens, pclose + 1, end)
            decl_end = found if found is not None and found >= pclose else pclose
        b.add(
            name, kind, i, decl_end, parent_hint=receiver, extra_prefix=receiver,
            exported=_go_exported(name),
            signature=b.slice_signature(i, decl_end + 1),
        )
        b.mark_skip(i, decl_end + 1)
        return decl_end + 1
    close_body = _match_delim(tokens, body, "{", "}", end)
    if close_body is None:
        close_body = end - 1
    b.add(
        name, kind, i, close_body, parent_hint=receiver, extra_prefix=receiver,
        exported=_go_exported(name),
        signature=b.slice_signature(i, body),
    )
    b.mark_skip(i, body + 1)
    return close_body + 1


def _parse_go(b: _Builder) -> None:
    _go_scan_imports(b)
    tokens = b.tokens
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        nxt = None
        if tok.kind == "name":
            if tok.value == "type":
                nxt = _parse_go_type_decl(b, i, n)
            elif tok.value == "func":
                nxt = _parse_go_func_decl(b, i, n)
        if nxt is not None and nxt > i:
            i = nxt
        else:
            i += 1


# ---------------------------------------------------------------------------
# Rust
# ---------------------------------------------------------------------------


def _rust_skip_attrs(tokens: list[_Tok], i: int, end: int) -> int:
    j = i
    while j < end and tokens[j].value == "#":
        bracket = j + 1
        if bracket < end and tokens[bracket].value == "!":
            bracket += 1
        if bracket < end and tokens[bracket].value == "[":
            close = _match_delim(tokens, bracket, "[", "]", end)
            if close is None:
                break
            j = close + 1
            continue
        break
    return j


def _rust_consume_pub(tokens: list[_Tok], i: int, end: int) -> tuple[int, bool]:
    """i указывает на pub. Вернуть (новый индекс, является ли pub публичным)."""
    j = i + 1
    plain = True
    if j < end and tokens[j].value == "(":
        close = _match_delim(tokens, j, "(", ")", end)
        if close is not None:
            j = close + 1
            plain = False
    return j, plain


def _rust_parse_path(tokens: list[_Tok], start: int, end: int) -> tuple[str, str, int]:
    """Путь вида std::fmt::Debug<T>; вернуть (полный, последний сегмент, индекс)."""
    j = start
    while j < end:
        value = tokens[j].value
        if value == "'":
            j += 1
            if j < end and tokens[j].kind == "name":
                j += 1
            continue
        if value in ("&", "mut", "dyn", "impl", "?", "*", "const", "for"):
            j += 1
            continue
        break
    parts: list[str] = []
    while j < end:
        if tokens[j].kind != "name":
            break
        parts.append(tokens[j].value)
        j += 1
        if j < end and tokens[j].value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
            break
        if j + 1 < end and tokens[j].value == "::" and tokens[j + 1].kind == "name":
            j += 1
            continue
        if j < end and tokens[j].value == "::":
            # ::* или ::{...} — путь заканчивается
            break
        break
    full = "::".join(parts)
    return full, (parts[-1] if parts else ""), j


def _rust_find_top_level_word(
    tokens: list[_Tok], start: int, end: int, word: str, stop_words: set[str] | None = None,
) -> int | None:
    stop_words = stop_words or set()
    j = start
    while j < end:
        tok = tokens[j]
        value = tok.value
        if tok.kind == "name" and value == word:
            return j
        if tok.kind == "name" and value in stop_words:
            return None
        if value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
                continue
        if value in ("(", "["):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]"}[value], end)
            if close is None:
                return None
            j = close + 1
            continue
        j += 1
    return None


def _rust_parse_use(b: _Builder, use_idx: int, end: int, src: _Draft | None) -> int | None:
    tokens = b.tokens
    semi = None
    depth = 0
    j = use_idx + 1
    while j < end:
        value = tokens[j].value
        if value == "{":
            depth += 1
        elif value == "}":
            depth = max(0, depth - 1)
        elif value == ";" and depth == 0:
            semi = j
            break
        j += 1
    if semi is None:
        return None

    def parse_tree(i: int, prefix: str) -> tuple[list[str], int]:
        paths: list[str] = []
        if i >= semi:
            return paths, i
        if tokens[i].value == "{":
            i += 1
            while i < semi and tokens[i].value != "}":
                if tokens[i].value == ",":
                    i += 1
                    continue
                sub, i = parse_tree(i, prefix)
                paths.extend(sub)
            if i < semi and tokens[i].value == "}":
                i += 1
            return paths, i
        if tokens[i].value == "*":
            return [(prefix + "::*") if prefix else "*"], i + 1
        segments: list[str] = []
        j = i
        while j < semi:
            if tokens[j].kind == "name":
                segments.append(tokens[j].value)
                j += 1
                if j < semi and tokens[j].value == "::":
                    if j + 1 < semi and tokens[j + 1].value == "{":
                        j += 1
                        break
                    if j + 1 < semi and (tokens[j + 1].kind == "name" or tokens[j + 1].value == "*"):
                        j += 1
                        continue
                    j += 1
                    break
                break
            if tokens[j].value == "::":
                j += 1
                continue
            break
        seg_path = "::".join(segments)
        if segments and segments[-1] == "self":
            full = prefix if prefix else "self"
            if prefix and len(segments) > 1:
                full = prefix + "::" + "::".join(segments[:-1])
        elif prefix and seg_path:
            full = prefix + "::" + seg_path
        elif seg_path:
            full = seg_path
        else:
            full = prefix
        if j < semi and tokens[j].value == "{":
            j += 1
            while j < semi and tokens[j].value != "}":
                if tokens[j].value == ",":
                    j += 1
                    continue
                sub, j = parse_tree(j, full)
                paths.extend(sub)
            if j < semi and tokens[j].value == "}":
                j += 1
            return paths, j
        if j < semi and tokens[j].value == "as":
            j += 1
            if j < semi and (tokens[j].kind == "name" or tokens[j].value == "_"):
                j += 1
        if j + 1 < semi and tokens[j].value == "::" and tokens[j + 1].value == "*":
            full += "::*"
            j += 2
        if full:
            paths.append(full)
        return paths, j

    paths: list[str] = []
    k = use_idx + 1
    while k < semi:
        if tokens[k].value == ",":
            k += 1
            continue
        sub, k = parse_tree(k, "")
        paths.extend(sub)
        if k >= semi:
            break
        # защита от зацикливания на неожиданном токене
        if tokens[k].value not in (",", "}"):
            k += 1
    for path in paths:
        b.add_edge("imports", path, tokens[use_idx].line, 1.0, src=src)
    b.mark_skip(use_idx, semi + 1)
    return semi + 1


def _rust_parse_fn(
    b: _Builder, start: int, end: int, fn_idx: int, exported: bool,
    ctx: str, parent: _Draft | None, parent_hint: str, extra_prefix: str,
) -> int | None:
    tokens = b.tokens
    name_idx = fn_idx + 1
    if name_idx >= end or tokens[name_idx].kind != "name":
        return None
    name = tokens[name_idx].value
    k = name_idx + 1
    if k < end and tokens[k].value == "<":
        after = _skip_angles_forward(tokens, k, end)
        if after is None:
            return None
        k = after
    if k >= end or tokens[k].value != "(":
        return None
    pclose = _match_delim(tokens, k, "(", ")", end)
    if pclose is None:
        return None
    j = pclose + 1
    body = None
    semi = None
    while j < end:
        value = tokens[j].value
        if value in ("(", "["):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]"}[value], end)
            if close is None:
                break
            j = close + 1
            continue
        if value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
                continue
        if value == "{":
            body = j
            break
        if value == ";":
            semi = j
            break
        j += 1
    if body is None and semi is None:
        return None
    kind = "method" if ctx in ("impl", "trait") else "function"
    if semi is not None:
        b.add(
            name, kind, start, semi, parent=parent, parent_hint=parent_hint,
            extra_prefix=extra_prefix, exported=exported,
            signature=b.slice_signature(start, semi + 1),
        )
        b.mark_skip(start, semi + 1)
        return semi + 1
    close_body = _match_delim(tokens, body, "{", "}", end)
    if close_body is None:
        close_body = end - 1
    b.add(
        name, kind, start, close_body, parent=parent, parent_hint=parent_hint,
        extra_prefix=extra_prefix, exported=exported,
        signature=b.slice_signature(start, body),
    )
    b.mark_skip(start, body + 1)
    return close_body + 1


def _rust_parse_impl(b: _Builder, i: int, end: int) -> int | None:
    tokens = b.tokens
    j = i
    if tokens[j].value == "unsafe":
        j += 1
    if j >= end or tokens[j].value != "impl":
        return None
    line = tokens[j].line
    j += 1
    if j < end and tokens[j].value == "<":
        after = _skip_angles_forward(tokens, j, end)
        if after is None:
            return None
        j = after
    body = None
    k = j
    while k < end:
        value = tokens[k].value
        if value == "{":
            body = k
            break
        if value == ";":
            return None
        if value == "<":
            after = _skip_angles_forward(tokens, k, end)
            if after is not None:
                k = after
                continue
        if value in ("(", "["):
            close = _match_delim(tokens, k, value, {"(": ")", "[": "]"}[value], end)
            if close is None:
                return None
            k = close + 1
            continue
        k += 1
    if body is None:
        return None
    for_idx = _rust_find_top_level_word(tokens, j, body, "for", {"where"})
    if for_idx is not None:
        trait_full, _trait_simple, _ = _rust_parse_path(tokens, j, for_idx)
        type_start = for_idx + 1
    else:
        trait_full = ""
        type_start = j
    where_idx = _rust_find_top_level_word(tokens, type_start, body, "where")
    type_end = where_idx if where_idx is not None else body
    _type_full, type_name, _ = _rust_parse_path(tokens, type_start, type_end)

    target: _Draft | None = None
    if type_name:
        for cand in b.drafts:
            if cand.name == type_name and cand.kind in ("struct", "enum", "trait", "type"):
                target = cand
                break
    if trait_full:
        b.add_edge(
            "implements", trait_full, line, 1.0,
            src=target, src_hint=type_name if target is None else "",
        )
    b.mark_skip(i, body + 1)
    close = _match_delim(tokens, body, "{", "}", end)
    if close is None:
        close = end - 1
    _rust_parse_item_region(
        b, body + 1, close, "impl", target,
        parent_hint=type_name, extra_prefix=type_name,
    )
    return close + 1


def _rust_parse_item_region(
    b: _Builder, start: int, end: int, ctx: str, parent: _Draft | None,
    parent_hint: str = "", extra_prefix: str = "",
) -> None:
    tokens = b.tokens
    i = start
    while i < end:
        i = _rust_skip_attrs(tokens, i, end)
        if i >= end:
            break
        value = tokens[i].value
        if value == "impl" or (
            value == "unsafe" and i + 1 < end and tokens[i + 1].value == "impl"
        ):
            nxt = _rust_parse_impl(b, i, end)
            if nxt is not None and nxt > i:
                i = nxt
                continue
        nxt = _rust_try_item(b, i, end, ctx, parent, parent_hint, extra_prefix)
        if nxt is not None and nxt > i:
            i = nxt
            continue
        if value == "{":
            close = _match_delim(tokens, i, "{", "}", end)
            i = close + 1 if close is not None else i + 1
            continue
        i += 1


def _rust_try_item(
    b: _Builder, i: int, end: int, ctx: str, parent: _Draft | None,
    parent_hint: str, extra_prefix: str,
) -> int | None:
    tokens = b.tokens
    j = i
    exported: bool | None = None
    if j < end and tokens[j].value == "pub":
        j, plain = _rust_consume_pub(tokens, j, end)
        exported = plain

    # Ищем fn после модификаторов (async/unsafe/const/default/extern "ABI").
    k = j
    fn_idx = None
    while k < end:
        value = tokens[k].value
        if value in ("async", "unsafe", "const", "default"):
            k += 1
            continue
        if value == "extern":
            k += 1
            if k < end and tokens[k].kind == "string":
                k += 1
            elif k < end and tokens[k].kind == "name" and tokens[k].value != "fn":
                k += 1
            continue
        if value == "fn":
            fn_idx = k
            break
        break
    if fn_idx is not None:
        if exported is None and ctx == "trait" and parent is not None:
            fn_exported = bool(parent.exported)
        else:
            fn_exported = bool(exported)
        return _rust_parse_fn(
            b, i, end, fn_idx, fn_exported, ctx, parent, parent_hint, extra_prefix,
        )

    k = j
    while k < end and tokens[k].kind == "name" and tokens[k].value in ("unsafe", "auto"):
        k += 1
    if k >= end or tokens[k].kind != "name":
        return None
    keyword = tokens[k].value
    exp = bool(exported)

    if keyword in ("struct", "enum", "union"):
        name_idx = k + 1
        if name_idx >= end or tokens[name_idx].kind != "name":
            return None
        name = tokens[name_idx].value
        q = name_idx + 1
        if q < end and tokens[q].value == "<":
            after = _skip_angles_forward(tokens, q, end)
            if after is None:
                return None
            q = after
        body = None
        semi = None
        scan = q
        while scan < end:
            value = tokens[scan].value
            if value == "{":
                body = scan
                break
            if value == ";":
                semi = scan
                break
            if value == "<":
                after = _skip_angles_forward(tokens, scan, end)
                if after is not None:
                    scan = after
                    continue
            if value in ("(", "["):
                close = _match_delim(tokens, scan, value, {"(": ")", "[": "]"}[value], end)
                if close is None:
                    return None
                scan = close + 1
                continue
            scan += 1
        if body is None and semi is None:
            return None
        kind = "enum" if keyword == "enum" else "struct"
        if body is not None:
            close = _match_delim(tokens, body, "{", "}", end)
            if close is None:
                close = end - 1
            b.add(
                name, kind, i, close, parent=parent, parent_hint=parent_hint,
                extra_prefix=extra_prefix, exported=exp,
                signature=b.slice_signature(i, body),
            )
            b.mark_skip(i, body + 1)
            b.mark_skip(body, close + 1)
            return close + 1
        assert semi is not None
        b.add(
            name, kind, i, semi, parent=parent, parent_hint=parent_hint,
            extra_prefix=extra_prefix, exported=exp,
            signature=b.slice_signature(i, semi + 1),
        )
        b.mark_skip(i, semi + 1)
        return semi + 1

    if keyword == "trait":
        name_idx = k + 1
        if name_idx >= end or tokens[name_idx].kind != "name":
            return None
        name = tokens[name_idx].value
        q = name_idx + 1
        if q < end and tokens[q].value == "<":
            after = _skip_angles_forward(tokens, q, end)
            if after is None:
                return None
            q = after
        body = None
        # Ищем тело, пропуская супертрейты/where (без пропуска самого '{').
        scan = q
        while scan < end:
            value = tokens[scan].value
            if value == "{":
                body = scan
                break
            if value == ";":
                break
            if value == "<":
                after = _skip_angles_forward(tokens, scan, end)
                if after is not None:
                    scan = after
                    continue
            if value in ("(", "["):
                close = _match_delim(tokens, scan, value, {"(": ")", "[": "]"}[value], end)
                if close is None:
                    break
                scan = close + 1
                continue
            scan += 1
        if body is None:
            return None
        close = _match_delim(tokens, body, "{", "}", end)
        if close is None:
            close = end - 1
        draft = b.add(
            name, "trait", i, close, parent=parent, parent_hint=parent_hint,
            extra_prefix=extra_prefix, exported=exp,
            signature=b.slice_signature(i, body),
        )
        b.mark_skip(i, body + 1)
        # Супертрейты: trait Foo: Bar + crate::Baz
        bounds_start = q
        colon = None
        scan = q
        while scan < body:
            value = tokens[scan].value
            if value == ":":
                colon = scan
                break
            if value == "where":
                break
            if value == "<":
                after = _skip_angles_forward(tokens, scan, body)
                if after is not None:
                    scan = after
                    continue
            scan += 1
        if colon is not None:
            bound_end = _rust_find_top_level_word(tokens, colon + 1, body, "where")
            if bound_end is None:
                bound_end = body
            p = colon + 1
            while p < bound_end:
                if tokens[p].value in ("+", ","):
                    p += 1
                    continue
                if tokens[p].value == "?":
                    p += 1
                    continue
                full, _simple, nxt_p = _rust_parse_path(tokens, p, bound_end)
                if full:
                    b.add_edge("inherits", full, tokens[colon].line, 1.0, src=draft)
                p = max(nxt_p, p + 1)
        _rust_parse_item_region(b, body + 1, close, "trait", draft)
        return close + 1

    if keyword == "type":
        name_idx = k + 1
        if name_idx >= end or tokens[name_idx].kind != "name":
            return None
        semi = None
        scan = name_idx + 1
        while scan < end:
            value = tokens[scan].value
            if value == ";":
                semi = scan
                break
            if value in ("(", "[", "{"):
                close = _match_delim(tokens, scan, value, {"(": ")", "[": "]", "{": "}"}[value], end)
                if close is None:
                    return None
                scan = close + 1
                continue
            if value == "<":
                after = _skip_angles_forward(tokens, scan, end)
                if after is not None:
                    scan = after
                    continue
            scan += 1
        if semi is None:
            return None
        b.add(
            tokens[name_idx].value, "type", i, semi, parent=parent,
            parent_hint=parent_hint, extra_prefix=extra_prefix, exported=exp,
            signature=b.slice_signature(i, semi + 1),
        )
        b.mark_skip(i, semi + 1)
        return semi + 1

    if keyword in ("const", "static"):
        name_idx = k + 1
        if keyword == "static" and name_idx < end and tokens[name_idx].value == "mut":
            name_idx += 1
        if name_idx >= end or tokens[name_idx].kind != "name":
            return None
        name = tokens[name_idx].value
        semi = None
        eq = None
        scan = name_idx + 1
        while scan < end:
            value = tokens[scan].value
            if value == ";" :
                semi = scan
                break
            if value == "=" and eq is None:
                eq = scan
            if value in ("(", "[", "{"):
                close = _match_delim(tokens, scan, value, {"(": ")", "[": "]", "{": "}"}[value], end)
                if close is None:
                    return None
                scan = close + 1
                continue
            if value == "<":
                after = _skip_angles_forward(tokens, scan, end)
                if after is not None:
                    scan = after
                    continue
            scan += 1
        if semi is None:
            return None
        b.add(
            name, "const" if keyword == "const" else "variable", i, semi,
            parent=parent, parent_hint=parent_hint, extra_prefix=extra_prefix,
            exported=exp, signature=b.slice_signature(i, semi + 1),
        )
        b.mark_skip(i, (eq + 1) if eq is not None else (semi + 1))
        return semi + 1

    if keyword == "mod":
        name_idx = k + 1
        if name_idx >= end or tokens[name_idx].kind != "name":
            return None
        name = tokens[name_idx].value
        q = name_idx + 1
        if q < end and tokens[q].value == "{":
            close = _match_delim(tokens, q, "{", "}", end)
            if close is None:
                close = end - 1
            draft = b.add(
                name, "module", i, close, parent=parent, parent_hint=parent_hint,
                extra_prefix=extra_prefix, exported=exp,
                signature=b.slice_signature(i, q),
            )
            b.mark_skip(i, q + 1)
            _rust_parse_item_region(b, q + 1, close, "module", draft)
            return close + 1
        if q < end and tokens[q].value == ";":
            b.add(
                name, "module", i, q, parent=parent, parent_hint=parent_hint,
                extra_prefix=extra_prefix, exported=exp,
                signature=b.slice_signature(i, q + 1),
            )
            b.mark_skip(i, q + 1)
            return q + 1
        return None

    if keyword == "use":
        return _rust_parse_use(b, k, end, parent)

    if keyword == "extern" and k + 1 < end:
        # extern crate foo;  /  extern "C" { ... }
        if tokens[k + 1].value == "crate":
            j2 = k + 2
            name = ""
            if j2 < end and tokens[j2].kind == "name":
                name = tokens[j2].value
                j2 += 1
            if j2 < end and tokens[j2].value == "as" and j2 + 1 < end and tokens[j2 + 1].kind == "name":
                j2 += 2
            semi = None
            while j2 < end:
                if tokens[j2].value == ";":
                    semi = j2
                    break
                j2 += 1
            if semi is None:
                return None
            if name:
                b.add_edge("imports", name, tokens[k].line, 1.0, src=parent)
            b.mark_skip(i, semi + 1)
            return semi + 1
        q = k + 1
        if tokens[q].kind == "string":
            q += 1
        elif tokens[q].kind == "name":
            q += 1
        if q < end and tokens[q].value == "{":
            close = _match_delim(tokens, q, "{", "}", end)
            if close is None:
                close = end - 1
            b.mark_skip(i, q + 1)
            _rust_parse_item_region(b, q + 1, close, ctx, parent, parent_hint, extra_prefix)
            return close + 1
    return None


def _parse_rust(b: _Builder) -> None:
    tokens = b.tokens
    _rust_parse_item_region(b, 0, len(tokens), "module", None)


# ---------------------------------------------------------------------------
# Java / C#
# ---------------------------------------------------------------------------


_JVM_TYPE_KEYWORDS = frozenset({"class", "interface", "enum", "record", "struct"})
_JVM_TYPE_MODIFIERS = frozenset({
    "public", "private", "protected", "static", "final", "abstract", "sealed",
    "non-sealed", "strictfp", "default", "partial", "readonly", "ref",
    "unsafe", "file", "private", "protected", "internal", "export", "open",
})
_JVM_METHOD_MODIFIERS = frozenset({
    "public", "private", "protected", "static", "final", "abstract", "sealed",
    "non-sealed", "strictfp", "default", "synchronized", "native", "transient",
    "volatile", "strictfp", "async", "virtual", "override", "sealed", "new",
    "extern", "unsafe", "partial", "readonly", "ref", "internal", "required",
    "abstract", "final",
})


def _jvm_skip_annotation(tokens: list[_Tok], i: int, end: int) -> int:
    j = i + 1
    if j < end and tokens[j].kind == "name":
        j += 1
        while j + 1 < end and tokens[j].value == "." and tokens[j + 1].kind == "name":
            j += 2
        if j < end and tokens[j].value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            if close is not None:
                j = close + 1
    return j


def _jvm_skip_prefix(
    tokens: list[_Tok], i: int, end: int, lang: str, mods: list[str] | None = None,
) -> tuple[int, list[str]]:
    """Пропустить ведущие аннотации/атрибуты и модификаторы."""
    found: list[str] = [] if mods is None else mods
    j = i
    while j < end:
        value = tokens[j].value
        if value == "@":
            j = _jvm_skip_annotation(tokens, j, end)
            continue
        if lang == "csharp" and value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is not None:
                j = close + 1
                continue
        if tokens[j].kind == "name" and value in _JVM_METHOD_MODIFIERS:
            found.append(value)
            j += 1
            continue
        break
    return j, found


def _jvm_body_brace(tokens: list[_Tok], start: int, end: int) -> int | None:
    j = start
    while j < end:
        value = tokens[j].value
        if value in ("(", "["):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]"}[value], end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
                continue
        if value == "{":
            return j
        if value == ";":
            return None
        j += 1
    return None


def _jvm_member_sep(tokens: list[_Tok], start: int, end: int) -> tuple[str | None, int | None]:
    j = start
    while j < end:
        value = tokens[j].value
        if value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            if close is None:
                return None, None
            j = close + 1
            continue
        if value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is None:
                return None, None
            j = close + 1
            continue
        if value == "{":
            return "brace", j
        if value == ";":
            return "semi", j
        j += 1
    return None, None


def _jvm_type_refs(tokens: list[_Tok], start: int, end: int) -> list[str]:
    refs: list[str] = []
    j = start
    while j < end:
        if tokens[j].value == ",":
            j += 1
            continue
        if tokens[j].kind != "name":
            j += 1
            continue
        parts = [tokens[j].value]
        j += 1
        while j + 1 < end and tokens[j].value == "." and tokens[j + 1].kind == "name":
            parts.append(tokens[j + 1].value)
            j += 2
        if j < end and tokens[j].value == "<":
            after = _skip_angles_forward(tokens, j, end)
            if after is not None:
                j = after
        if j < end and tokens[j].value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            j = close + 1 if close is not None else end
        refs.append(".".join(parts))
    return refs


def _jvm_add_type_edges(
    b: _Builder, draft: _Draft, keyword: str, start: int, body: int, lang: str,
) -> None:
    tokens = b.tokens
    if lang == "java":
        mode = None
        j = start
        while j < body:
            tok = tokens[j]
            if tok.kind == "name" and tok.value in ("extends", "implements"):
                mode = "inherits" if tok.value == "extends" else "implements"
                j += 1
                # Собираем ссылки до следующего ключевого слова/тела.
                ref_start = j
                while j < body and not (
                    tokens[j].kind == "name" and tokens[j].value in ("extends", "implements")
                ):
                    if tokens[j].value == "<":
                        after = _skip_angles_forward(tokens, j, body)
                        if after is not None:
                            j = after
                            continue
                    j += 1
                for ref in _jvm_type_refs(tokens, ref_start, j):
                    b.add_edge(mode, ref, tok.line, 1.0, src=draft)
                continue
            j += 1
        return

    # C#: class C : Base, IFoo, IBar — первая ссылка у class/record считается
    # базовым классом (inherits), остальные/интерфейсы — implements.
    colon = None
    j = start
    while j < body:
        value = tokens[j].value
        if value == "<":
            after = _skip_angles_forward(tokens, j, body)
            if after is not None:
                j = after
                continue
        if value == ":":
            colon = j
            break
        j += 1
    if colon is None:
        return
    refs = _jvm_type_refs(tokens, colon + 1, body)
    for idx, ref in enumerate(refs):
        is_iface = keyword in ("interface",) or (
            keyword == "class" and idx > 0
        ) or keyword == "struct"
        b.add_edge("implements" if is_iface else "inherits", ref, tokens[colon].line, 1.0, src=draft)


def _try_jvm_type(
    b: _Builder, i: int, end: int, parent: _Draft | None, lang: str,
) -> int | None:
    tokens = b.tokens
    p, _mods = _jvm_skip_prefix(tokens, i, end, lang, [])
    # У @interface аннотационный тип: пропускаем и считаем interface.
    if p >= end or tokens[p].kind != "name" or tokens[p].value not in _JVM_TYPE_KEYWORDS:
        return None
    keyword = tokens[p].value
    if keyword == "interface" and i != p and tokens[i].value == "@":
        keyword = "interface"
    name_idx = p + 1
    if name_idx >= end or tokens[name_idx].kind != "name":
        return None
    name = tokens[name_idx].value
    k = name_idx + 1
    if k < end and tokens[k].value == "<":
        after = _skip_angles_forward(tokens, k, end)
        if after is None:
            return None
        k = after
    if keyword == "record" and k < end and tokens[k].value == "(":
        close = _match_delim(tokens, k, "(", ")", end)
        if close is None:
            return None
        k = close + 1
    body = _jvm_body_brace(tokens, k, end)
    if body is None:
        return None
    close = _match_delim(tokens, body, "{", "}", end)
    if close is None:
        close = end - 1
    # C# `record struct Foo(...)`: keyword record, далее struct — это не имя.
    if keyword == "record" and name == "struct":
        return None
    kind = {
        "class": "class", "interface": "interface", "enum": "enum",
        "record": "class", "struct": "struct",
    }[keyword]
    mods_list = [t.value for t in tokens[i:p] if t.kind == "name" and t.value in _JVM_METHOD_MODIFIERS]
    exported = ("public" in mods_list) or (parent is not None and parent.kind == "interface")
    if keyword == "interface" and parent is None and "public" not in mods_list:
        exported = False
    draft = b.add(
        name, kind, i, close, parent=parent, exported=exported,
        signature=b.slice_signature(i, body),
    )
    b.mark_skip(i, body + 1)
    _jvm_add_type_edges(b, draft, keyword, name_idx + 1, body, lang)
    _jvm_parse_class_body(b, body, close, draft, keyword, lang)
    return close + 1


def _jvm_analyze_header(
    tokens: list[_Tok], start: int, end: int, class_name: str, lang: str,
) -> dict | None:
    """Разобрать заголовок члена класса; вернуть параметры метода или None."""
    p, mods = _jvm_skip_prefix(tokens, start, end, lang, [])
    decl_start = p
    if p >= end:
        return None
    if tokens[p].value == "~":
        return None
    if tokens[p].value == "<":
        after = _skip_angles_forward(tokens, p, end)
        if after is None:
            return None
        p = after
    scan = p
    open_paren = None
    while scan < end:
        value = tokens[scan].value
        if value == "(":
            open_paren = scan
            break
        if value == "=":
            return None
        if value == "<":
            after = _skip_angles_forward(tokens, scan, end)
            if after is not None:
                scan = after
                continue
        scan += 1
    if open_paren is None:
        return None
    name_idx = open_paren - 1
    if name_idx < p or tokens[name_idx].kind != "name":
        return None
    name = tokens[name_idx].value
    if name in _CALL_KEYWORDS.get(lang, frozenset()) and name not in ("this", "base"):
        return None
    ret_tokens = tokens[p:name_idx]
    if not ret_tokens:
        if name != class_name:
            return None
    else:
        if any(t.value in ("=", "return", "if", "for", "while", "switch", "catch", "new", "=>", "throw") for t in ret_tokens):
            return None
    close_paren = _match_delim(tokens, open_paren, "(", ")", end)
    if close_paren is None:
        return None
    return {
        "name": name,
        "mods": mods,
        "decl_start": decl_start,
        "open_paren": open_paren,
        "close_paren": close_paren,
    }


def _jvm_parse_class_body(
    b: _Builder, body_open: int, close: int, cls: _Draft, keyword: str, lang: str,
) -> None:
    tokens = b.tokens
    i = body_open + 1
    while i < close:
        if tokens[i].value == ";":
            i += 1
            continue
        if tokens[i].value == "}":
            break
        nxt = _try_jvm_type(b, i, close, cls, lang)
        if nxt is not None and nxt > i:
            i = nxt
            continue
        sep_kind, sep = _jvm_member_sep(tokens, i, close)
        if sep is None or sep_kind is None:
            i += 1
            continue
        if sep_kind == "semi":
            info = _jvm_analyze_header(tokens, i, sep, cls.name, lang)
            if info is not None:
                mods = set(info["mods"])
                if keyword == "interface":
                    exported = "private" not in mods
                else:
                    exported = "public" in mods
                start = info["decl_start"]
                b.add(
                    info["name"], "method", start, sep, parent=cls, exported=exported,
                    signature=b.slice_signature(start, sep + 1),
                )
                b.mark_skip(start, sep + 1)
            i = sep + 1
            continue
        # Блок { ... }: либо метод, либо вложенный тип, либо инициализатор.
        close_body = _match_delim(tokens, sep, "{", "}", close)
        if close_body is None:
            close_body = close - 1
        info = _jvm_analyze_header(tokens, i, sep, cls.name, lang)
        if info is not None:
            mods = set(info["mods"])
            if keyword == "interface":
                exported = "private" not in mods
            else:
                exported = "public" in mods
            start = info["decl_start"]
            b.add(
                info["name"], "method", start, close_body, parent=cls, exported=exported,
                signature=b.slice_signature(start, sep),
            )
            b.mark_skip(start, sep + 1)
        i = close_body + 1


def _jvm_parse_region(
    b: _Builder, start: int, end: int, parent: _Draft | None, lang: str,
) -> None:
    tokens = b.tokens
    i = start
    while i < end:
        value = tokens[i].value
        if lang == "csharp" and value == "namespace":
            j = i + 1
            while j < end and tokens[j].value not in ("{", ";"):
                j += 1
            if j >= end:
                break
            if tokens[j].value == ";":
                i = j + 1
                continue
            close = _match_delim(tokens, j, "{", "}", end)
            if close is None:
                break
            _jvm_parse_region(b, j + 1, close, parent, lang)
            i = close + 1
            continue
        nxt = _try_jvm_type(b, i, end, parent, lang)
        if nxt is not None and nxt > i:
            i = nxt
            continue
        if value == "{":
            close = _match_delim(tokens, i, "{", "}", end)
            i = close + 1 if close is not None else i + 1
            continue
        i += 1


def _jvm_scan_imports(b: _Builder) -> None:
    tokens = b.tokens
    n = len(tokens)
    lang = b.lang
    i = 0
    if lang == "java":
        while i < n:
            if tokens[i].kind == "name" and tokens[i].value == "import":
                j = i + 1
                if j < n and tokens[j].value == "static":
                    j += 1
                parts: list[str] = []
                line = tokens[i].line
                semi = None
                while j < n:
                    value = tokens[j].value
                    if value == ";":
                        semi = j
                        break
                    if tokens[j].kind == "name" or value in (".", "*"):
                        parts.append(value)
                    j += 1
                if semi is not None:
                    dst = "".join(parts).strip(".")
                    if dst:
                        b.add_edge("imports", dst, line, 1.0, src_tok=i)
                    b.mark_skip(i, semi + 1)
                    i = semi + 1
                    continue
            i += 1
        return

    # C#: using System; using static X; using F = A.B; global using ...
    while i < n:
        if tokens[i].kind == "name" and tokens[i].value == "using":
            nxt = tokens[i + 1] if i + 1 < n else None
            if nxt is not None and nxt.value in ("(", "var"):
                i += 1
                continue
            j = i + 1
            if j < n and tokens[j].kind == "name" and tokens[j].value == "static":
                j += 1
            parts: list[str] = []
            line = tokens[i].line
            semi = None
            while j < n:
                value = tokens[j].value
                if value == ";":
                    semi = j
                    break
                if tokens[j].kind == "name" or value in (".", "=", "*", "::"):
                    parts.append(value)
                j += 1
            if semi is not None:
                text = "".join(parts).strip(".")
                if text:
                    # using Alias = Target; берём Target.
                    if "=" in text:
                        text = text.split("=", 1)[1].strip(".")
                    if text and not text.startswith("("):
                        b.add_edge("imports", text, line, 1.0, src_tok=i)
                    b.mark_skip(i, semi + 1)
                i = semi + 1
                continue
        i += 1


def _parse_jvm(b: _Builder) -> None:
    tokens = b.tokens
    _jvm_scan_imports(b)
    _jvm_parse_region(b, 0, len(tokens), None, b.lang)


# ---------------------------------------------------------------------------
# C / C++
# ---------------------------------------------------------------------------


_C_STORAGE = frozenset({
    "typedef", "static", "extern", "inline", "const", "volatile", "mutable",
    "register", "auto", "virtual", "explicit", "friend", "constexpr",
    "consteval", "constinit", "thread_local", "restrict", "_Noreturn",
})
_C_NOT_NAMES = frozenset({
    "if", "for", "while", "switch", "case", "return", "sizeof", "catch",
    "else", "do", "try", "throw", "new", "delete", "alignof", "decltype",
    "noexcept", "static_assert", "assert",
})


def _c_skip_preproc(tokens: list[_Tok], i: int, end: int) -> int:
    j = i + 1
    line = tokens[i].line
    last = tokens[i]
    while j < end:
        if tokens[j].line != line:
            if last.value == "\\":
                line = tokens[j].line
                last = tokens[j]
                j += 1
                continue
            break
        last = tokens[j]
        j += 1
    return j


def _c_scan_includes(b: _Builder) -> None:
    tokens = b.tokens
    n = len(tokens)
    i = 0
    while i < n:
        if tokens[i].value == "#" and i + 1 < n and tokens[i + 1].kind == "name" and tokens[i + 1].value == "include":
            j = i + 2
            dst = ""
            end_j = j
            if j < n and tokens[j].kind == "string":
                dst = tokens[j].value
                end_j = j + 1
            elif j < n and tokens[j].value == "<":
                parts: list[str] = []
                k = j + 1
                while k < n and tokens[k].value != ">":
                    parts.append(tokens[k].value)
                    k += 1
                dst = "".join(parts)
                end_j = k + 1
            if dst:
                b.add_edge("imports", dst, tokens[i].line, 1.0, src_tok=i)
                b.mark_skip(i, min(end_j, n))
                i = max(end_j, i + 1)
                continue
        i += 1


def _c_skip_attr_prefix(tokens: list[_Tok], i: int, end: int) -> int:
    j = i
    while j < end:
        value = tokens[j].value
        if value in ("__attribute__", "__declspec", "alignas") and j + 1 < end and tokens[j + 1].value == "(":
            close = _match_delim(tokens, j + 1, "(", ")", end)
            if close is None:
                break
            j = close + 1
            continue
        if value == "[" and j + 1 < end and tokens[j + 1].value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is None:
                break
            j = close + 1
            continue
        if value == "__extension__":
            j += 1
            continue
        break
    return j


def _try_c_type(b: _Builder, i: int, end: int, parent: _Draft | None) -> int | None:
    tokens = b.tokens
    p = i
    while p < end and tokens[p].value in _C_STORAGE:
        p += 1
    p = _c_skip_attr_prefix(tokens, p, end)
    if p >= end or tokens[p].kind != "name":
        return None
    keyword = tokens[p].value
    if keyword not in ("class", "struct", "union", "enum"):
        return None
    k = p + 1
    if keyword == "enum" and k < end and tokens[k].value in ("class", "struct"):
        k += 1
    # Анонимные/безымянные типы пропускаем.
    while k < end and tokens[k].value in ("__attribute__", "__declspec", "alignas"):
        k = _c_skip_attr_prefix(tokens, k, end)
    if k >= end or tokens[k].kind != "name":
        return None
    name = tokens[k].value
    if name in _C_NOT_NAMES:
        return None
    q = k + 1
    if q < end and tokens[q].value in ("final", "sealed", "abstract"):
        q += 1
    if q < end and tokens[q].value == "<":
        after = _skip_angles_forward(tokens, q, end)
        if after is not None:
            q = after
    body = None
    scan = q
    while scan < end:
        value = tokens[scan].value
        if value == "{":
            body = scan
            break
        if value == ";":
            return None
        if value == "<":
            after = _skip_angles_forward(tokens, scan, end)
            if after is not None:
                scan = after
                continue
        if value == "(":
            close = _match_delim(tokens, scan, "(", ")", end)
            if close is None:
                return None
            scan = close + 1
            continue
        scan += 1
    if body is None:
        return None
    close = _match_delim(tokens, body, "{", "}", end)
    if close is None:
        close = end - 1
    kind = {
        "class": "class", "struct": "struct", "union": "struct", "enum": "enum",
    }[keyword]
    exported = parent is None or True
    draft = b.add(
        name, kind, i, close, parent=parent, exported=exported,
        signature=b.slice_signature(i, body),
    )
    b.mark_skip(i, body + 1)
    # Базовые классы C++: `class Foo : public Bar, private Baz {`.
    if keyword in ("class", "struct"):
        colon = None
        scan = q
        while scan < body:
            value = tokens[scan].value
            if value == ":":
                colon = scan
                break
            if value == "<":
                after = _skip_angles_forward(tokens, scan, body)
                if after is not None:
                    scan = after
                    continue
            scan += 1
        if colon is not None:
            for ref in _jvm_type_refs(tokens, colon + 1, body):
                if ref not in ("public", "private", "protected", "virtual"):
                    b.add_edge("inherits", ref, tokens[colon].line, 1.0, src=draft)
    if kind == "enum":
        b.mark_skip(body, close + 1)
    else:
        _c_parse_class_body(b, body, close, draft, keyword != "class")
    # В C/C++ определение типа заканчивается ';' (возможно, с именами
    # переменных/typedef-алиасов после закрывающей скобки).
    scan = close + 1
    while scan < end:
        value = tokens[scan].value
        if value == ";":
            return scan + 1
        if value == "}":
            break
        if value == "{":
            break
        if value in ("(", "["):
            after_close = _match_delim(tokens, scan, value, {"(": ")", "[": "]"}[value], end)
            if after_close is None:
                break
            scan = after_close + 1
            continue
        scan += 1
    return close + 1


def _c_analyze_header(
    tokens: list[_Tok], start: int, end: int, class_name: str | None,
) -> dict | None:
    p = _c_skip_attr_prefix(tokens, start, end)
    # Ведущие квалификаторы (virtual, inline, static, constexpr, explicit...).
    while p < end and tokens[p].value in _C_STORAGE:
        p += 1
    p = _c_skip_attr_prefix(tokens, p, end)
    if p >= end:
        return None
    if tokens[p].value == "template" and p + 1 < end and tokens[p + 1].value == "<":
        after = _skip_angles_forward(tokens, p + 1, end)
        if after is not None:
            p = _c_skip_attr_prefix(tokens, after, end)
    decl_start = p
    scan = p
    open_paren = None
    while scan < end:
        value = tokens[scan].value
        if value == "(":
            open_paren = scan
            break
        if value == "=":
            return None
        if value == "<":
            after = _skip_angles_forward(tokens, scan, end)
            if after is not None:
                scan = after
                continue
        scan += 1
    if open_paren is None:
        return None
    name_idx = open_paren - 1
    if name_idx < p or tokens[name_idx].kind != "name":
        return None
    name = tokens[name_idx].value
    if name in _C_NOT_NAMES:
        return None
    ret_tokens = tokens[p:name_idx]
    if ret_tokens and any(t.value in ("=", "return", "if", "for", "while", "switch", "new", "delete") for t in ret_tokens):
        return None
    destructor = False
    if ret_tokens and ret_tokens[-1].value == "~":
        destructor = True
    if class_name is not None:
        if not ret_tokens and name != class_name and not destructor:
            return None
        if destructor:
            name = "~" + name
    elif not ret_tokens:
        return None
    close_paren = _match_delim(tokens, open_paren, "(", ")", end)
    if close_paren is None:
        return None
    return {
        "name": name,
        "decl_start": decl_start,
        "open_paren": open_paren,
        "close_paren": close_paren,
        "mods": [t.value for t in tokens[start:p] if t.kind == "name"],
    }


def _c_member_sep(tokens: list[_Tok], start: int, end: int) -> tuple[str | None, int | None]:
    j = start
    while j < end:
        value = tokens[j].value
        if value == "(":
            close = _match_delim(tokens, j, "(", ")", end)
            if close is None:
                return None, None
            j = close + 1
            continue
        if value == "[":
            close = _match_delim(tokens, j, "[", "]", end)
            if close is None:
                return None, None
            j = close + 1
            continue
        if value == "{":
            return "brace", j
        if value == ";":
            return "semi", j
        j += 1
    return None, None


def _c_parse_class_body(
    b: _Builder, body_open: int, close: int, cls: _Draft, default_public: bool,
) -> None:
    tokens = b.tokens
    access_public = default_public
    i = body_open + 1
    while i < close:
        value = tokens[i].value
        if value == ";":
            i += 1
            continue
        if value == "#":
            i = _c_skip_preproc(tokens, i, close)
            continue
        if tokens[i].kind == "name" and value in ("public", "private", "protected") and i + 1 < close and tokens[i + 1].value == ":":
            access_public = value == "public"
            i += 2
            continue
        nxt = _try_c_type(b, i, close, cls)
        if nxt is not None and nxt > i:
            i = nxt
            continue
        sep_kind, sep = _c_member_sep(tokens, i, close)
        if sep is None or sep_kind is None:
            i += 1
            continue
        info = _c_analyze_header(tokens, i, sep, cls.name)
        if sep_kind == "semi":
            if info is not None:
                b.add(
                    info["name"], "method", info["decl_start"], sep, parent=cls,
                    exported=access_public,
                    signature=b.slice_signature(info["decl_start"], sep + 1),
                )
                b.mark_skip(info["decl_start"], sep + 1)
            i = sep + 1
            continue
        close_body = _match_delim(tokens, sep, "{", "}", close)
        if close_body is None:
            close_body = close - 1
        if info is not None:
            b.add(
                info["name"], "method", info["decl_start"], close_body, parent=cls,
                exported=access_public,
                signature=b.slice_signature(info["decl_start"], sep),
            )
            b.mark_skip(info["decl_start"], sep + 1)
        i = close_body + 1


def _try_c_function(b: _Builder, i: int, end: int) -> int | None:
    tokens = b.tokens
    info = _c_analyze_header(tokens, i, end, None)
    if info is None:
        return None
    start = i
    # После сигнатуры ищем тело или ';', пропуская хвостовые квалификаторы
    # (const, noexcept, override, = 0, = default, -> type, initializer list).
    j = info["close_paren"] + 1
    body = None
    semi = None
    while j < end:
        value = tokens[j].value
        if value in ("(", "["):
            close = _match_delim(tokens, j, value, {"(": ")", "[": "]"}[value], end)
            if close is None:
                return None
            j = close + 1
            continue
        if value == "{":
            body = j
            break
        if value == ";":
            semi = j
            break
        if value == "}":
            return None
        if value == "=":
            k = j + 1
            while k < end and tokens[k].value != ";":
                k += 1
            if k < end:
                semi = k
            j = k
            break
        j += 1
    if body is None and semi is None:
        return None
    mods = info["mods"]
    exported = "static" not in mods
    if semi is not None:
        b.add(
            info["name"], "function", start, semi, exported=exported,
            signature=b.slice_signature(start, semi + 1),
        )
        b.mark_skip(start, semi + 1)
        return semi + 1
    assert body is not None
    close_body = _match_delim(tokens, body, "{", "}", end)
    if close_body is None:
        close_body = end - 1
    b.add(
        info["name"], "function", start, close_body, exported=exported,
        signature=b.slice_signature(start, body),
    )
    b.mark_skip(start, body + 1)
    return close_body + 1


def _c_parse_region(
    b: _Builder, start: int, end: int, parent: _Draft | None,
) -> None:
    tokens = b.tokens
    i = start
    while i < end:
        value = tokens[i].value
        if value == "#":
            i = _c_skip_preproc(tokens, i, end)
            continue
        if value == "}":
            break
        if tokens[i].kind == "name" and value == "namespace":
            j = i + 1
            while j < end and tokens[j].value not in ("{", ";"):
                j += 1
            if j >= end:
                break
            if tokens[j].value == ";":
                i = j + 1
                continue
            close = _match_delim(tokens, j, "{", "}", end)
            if close is None:
                break
            _c_parse_region(b, j + 1, close, parent)
            i = close + 1
            continue
        if tokens[i].kind == "name" and value == "extern" and i + 1 < end and tokens[i + 1].value == "{":
            close = _match_delim(tokens, i + 1, "{", "}", end)
            if close is None:
                break
            _c_parse_region(b, i + 2, close, parent)
            i = close + 1
            continue
        if tokens[i].kind == "name" and value == "extern" and i + 2 < end and tokens[i + 1].kind == "string" and tokens[i + 2].value == "{":
            close = _match_delim(tokens, i + 2, "{", "}", end)
            if close is None:
                break
            _c_parse_region(b, i + 3, close, parent)
            i = close + 1
            continue
        if tokens[i].kind == "name" and value == "template" and i + 1 < end and tokens[i + 1].value == "<":
            after = _skip_angles_forward(tokens, i + 1, end)
            if after is not None:
                i = after
                continue
        nxt = _try_c_type(b, i, end, parent)
        if nxt is not None and nxt > i:
            i = nxt
            continue
        nxt = _try_c_function(b, i, end)
        if nxt is not None and nxt > i:
            i = nxt
            continue
        # Неизвестная конструкция: до ';' или сбалансированного блока.
        j = i
        while j < end:
            value = tokens[j].value
            if value == ";":
                j += 1
                break
            if value == "{":
                close = _match_delim(tokens, j, "{", "}", end)
                j = close + 1 if close is not None else end
                break
            if value == "(":
                close = _match_delim(tokens, j, "(", ")", end)
                if close is None:
                    j += 1
                    break
                j = close + 1
                continue
            if value == "}":
                break
            j += 1
        i = max(j, i + 1)


def _parse_c(b: _Builder) -> None:
    _c_scan_includes(b)
    _c_parse_region(b, 0, len(b.tokens), None)


# ---------------------------------------------------------------------------
# Минимальные строчные сканеры: Ruby, PHP, Swift, Kotlin, SQL, shell
# ---------------------------------------------------------------------------


class _LineCollector:
    """Собирает символы/рёбра для простых строчных парсеров."""

    def __init__(self, text: str, lang: str) -> None:
        self.lang = lang
        self.lines = text.splitlines()
        self.symbols: list[dict] = []
        self.edges: list[dict] = []
        self.by_key: dict[str, dict] = {}

    def add(
        self, name: str, kind: str, start_line: int, end_line: int | None = None,
        parent_key: str = "", signature: str = "", docstring: str = "",
        exported: bool = True,
    ) -> str:
        name = _clip(_one_line(name.strip()), 200)
        if not name:
            return ""
        start_line = max(1, int(start_line))
        end_line = max(start_line, int(end_line or start_line))
        parent_key = parent_key if parent_key in self.by_key else ""
        parent_q = self.by_key[parent_key]["qualified_name"] if parent_key else ""
        qualified = f"{parent_q}.{name}" if parent_q else name
        key = qualified
        n = 2
        while key in self.by_key:
            key = f"{qualified}#{n}"
            n += 1
        doc = _doc_clip(docstring or "")
        symbol = {
            "local_key": key, "parent_key": parent_key, "name": name,
            "qualified_name": qualified, "kind": kind,
            "start_line": start_line, "end_line": end_line,
            "signature": _clip(_one_line(signature), 300),
            "docstring": doc,
            "tokens": _symbol_tokens(name, qualified, doc),
            "is_exported": bool(exported),
        }
        self.symbols.append(symbol)
        self.by_key[key] = symbol
        return key

    def edge(self, src_key: str, kind: str, dst_name: str, line: int, confidence: float = 1.0) -> None:
        dst_name = _clip(_one_line(dst_name.strip()), 300)
        if not dst_name:
            return
        if src_key not in self.by_key:
            src_key = ""
        self.edges.append({
            "src_key": src_key, "kind": kind, "dst_name": dst_name,
            "line": max(1, int(line)), "confidence": confidence,
        })

    def finish(self) -> tuple[list[dict], list[dict]]:
        order = {id(s): i for i, s in enumerate(self.symbols)}
        self.symbols.sort(key=lambda s: (s["start_line"], order[id(s)]))
        return self.symbols, _normalise_edges(self.edges)


def _simple_strip_comment(line: str, lang: str) -> str:
    out = line
    for marker in (("//",) if lang in ("php", "swift", "kotlin") else ()) + (("#",) if lang in ("php", "ruby", "shell") else ()) + (("--",) if lang == "sql" else ()):
        pos = out.find(marker)
        if pos >= 0:
            out = out[:pos]
    return out


def _brace_end_line(lines: list[str], start_idx: int, lang: str) -> int:
    """Номер строки (1-based) конца блока, начинающегося с start_idx (0-based)."""
    depth = 0
    started = False
    last = start_idx + 1
    limit = min(len(lines), start_idx + 500)
    decl_hint = re.compile(
        r"\b(?:func|fun|function|class|struct|interface|protocol|enum|object|trait|def)\b"
    )
    for j in range(start_idx, limit):
        code = _simple_strip_comment(lines[j], lang)
        if j > start_idx and not started and decl_hint.search(code):
            return start_idx + 1
        for ch in code:
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                if started:
                    depth -= 1
                    if depth <= 0:
                        return j + 1
                elif j > start_idx:
                    return start_idx + 1
        if started:
            last = j + 1
    return last if started else start_idx + 1


_BRACE_LANG_SPECS = {
    "php": {
        "containers": re.compile(
            r"^[ \t]*(?:(?:abstract|final|readonly)[ \t]+)*(class|interface|trait|enum)[ \t]+([A-Za-z_]\w*)",
            re.M,
        ),
        "functions": re.compile(
            r"^[ \t]*(?:(?:public|private|protected|static|final|abstract|readonly)[ \t]+)*function[ \t]+&?[ \t]*([A-Za-z_]\w*)[ \t]*\(",
            re.M,
        ),
        "imports": re.compile(r"^[ \t]*use[ \t]+\\?([A-Za-z_][\w\\]*)[ \t]*;", re.M),
    },
    "swift": {
        "containers": re.compile(
            r"^[ \t]*(?:(?:@\w+(?:\([^)]*\))?|public|private|fileprivate|internal|open|final|indirect|nonisolated|distributed|actor|package)[ \t]+)*(class|struct|enum|protocol|extension|actor)[ \t]+([A-Za-z_]\w*)",
            re.M,
        ),
        "functions": re.compile(
            r"^[ \t]*(?:(?:@\w+(?:\([^)]*\))?|public|private|fileprivate|internal|open|final|static|class|mutating|nonmutating|override|convenience|required|dynamic|optional|lazy|weak|unowned|nonisolated|isolated|distributed)[ \t]+)*func[ \t]+([A-Za-z_]\w*)",
            re.M,
        ),
        "imports": re.compile(r"^[ \t]*import[ \t]+([\w.]+)", re.M),
    },
    "kotlin": {
        "containers": re.compile(
            r"^[ \t]*(?:(?:public|private|protected|internal|open|final|abstract|sealed|data|enum|annotation|inner|value|expect|actual|external|inline|operator|infix|suspend|tailrec|companion)[ \t]+)*(class|interface|object)[ \t]+([A-Za-z_]\w*)",
            re.M,
        ),
        "functions": re.compile(
            r"^[ \t]*(?:(?:public|private|protected|internal|open|final|abstract|override|suspend|inline|operator|infix|external|tailrec|expect|actual)[ \t]+)*fun[ \t]+(?:<[^>]*>[ \t]*)?(?:([A-Za-z_][\w.]*)\.)?([A-Za-z_]\w*)[ \t]*\(",
            re.M,
        ),
        "imports": re.compile(r"^[ \t]*import[ \t]+([\w.]+)", re.M),
    },
}


def _parse_brace_lang(text: str, lang: str) -> tuple[list[dict], list[dict]]:
    spec = _BRACE_LANG_SPECS[lang]
    lines = text.splitlines()
    col = _LineCollector(text, lang)

    # Контейнеры (классы/интерфейсы/...): сначала все, чтобы функции нашли родителя.
    containers: list[tuple[dict, str]] = []
    for m in spec["containers"].finditer(text):
        start_line = text.count("\n", 0, m.start()) + 1
        keyword = m.group(1)
        name = m.group(2)
        start_idx = start_line - 1
        end_line = _brace_end_line(lines, start_idx, lang)
        kind = {
            "class": "class", "struct": "struct", "enum": "enum",
            "interface": "interface", "trait": "trait", "protocol": "interface",
            "extension": "type", "actor": "class", "object": "class",
        }.get(keyword, "class")
        parent = None
        for c, _n in containers:
            if c["start_line"] < start_line <= c["end_line"] and c is not None:
                if parent is None or c["start_line"] > parent["start_line"]:
                    parent = c
        line_text = lines[start_idx].strip() if start_idx < len(lines) else m.group(0)
        exported = not re.match(r"^[ \t]*(?:private|fileprivate|protected)[ \t]", line_text)
        doc_lang = "rust" if lang in ("swift", "kotlin") else lang
        key = col.add(
            name, kind, start_line, end_line,
            parent_key=parent["local_key"] if parent else "",
            signature=line_text,
            docstring=_extract_doc_comment(lines, start_line, doc_lang),
            exported=exported,
        )
        symbol = col.by_key.get(key)
        if symbol is not None:
            containers.append((symbol, keyword))
            # Наследование/реализация из заголовка (простые случаи).
            header = _simple_strip_comment(line_text, lang)
            if lang == "swift" and ":" in header and keyword in ("class", "struct", "enum", "protocol", "actor"):
                tail = header.split(":", 1)[1].split("where", 1)[0]
                for ref in tail.split(","):
                    ref = re.sub(r"<.*", "", ref).strip().split("(")[0].strip()
                    if re.match(r"^[A-Za-z_][\w.]*$", ref):
                        col.edge(key, "inherits", ref, start_line)
            elif lang == "php":
                em = re.search(r"\bextends\s+([\w\\]+)", header)
                if em:
                    col.edge(key, "inherits", em.group(1).lstrip("\\"), start_line)
                im = re.search(r"\bimplements\s+([\w\\,\s]+)", header)
                if im:
                    for ref in im.group(1).split(","):
                        ref = ref.strip().lstrip("\\")
                        if ref:
                            col.edge(key, "implements", ref, start_line)
    # Конструкторы/инициализаторы.
    if lang == "swift":
        ctor_re = re.compile(r"^[ \t]*(?:(?:public|private|fileprivate|internal|open|required|convenience|override)[ \t]+)*init[?!]?[ \t]*\(", re.M)
    else:
        ctor_re = re.compile(r"^[ \t]*(?:(?:public|private|protected|internal)[ \t]+)*constructor[ \t]*\(", re.M)
    for m in ctor_re.finditer(text):
        start_line = text.count("\n", 0, m.start()) + 1
        start_idx = start_line - 1
        parent = None
        for c, _n in containers:
            if c["start_line"] < start_line <= c["end_line"]:
                if parent is None or c["start_line"] > parent["start_line"]:
                    parent = c
        line_text = lines[start_idx].strip()
        exported = not re.match(r"^[ \t]*(?:private|fileprivate|protected)[ \t]", line_text)
        col.add(
            "init" if lang == "swift" else "constructor", "method",
            start_line, _brace_end_line(lines, start_idx, lang),
            parent_key=parent["local_key"] if parent else "",
            signature=line_text,
            docstring=_extract_doc_comment(lines, start_line, "rust" if lang != "php" else lang),
            exported=exported,
        )

    for m in spec["functions"].finditer(text):
        start_line = text.count("\n", 0, m.start()) + 1
        start_idx = start_line - 1
        name = m.group(m.lastindex) if m.lastindex else m.group(1)
        if not name:
            continue
        parent = None
        for c, _n in containers:
            if c["start_line"] < start_line <= c["end_line"]:
                if parent is None or c["start_line"] > parent["start_line"]:
                    parent = c
        line_text = lines[start_idx].strip() if start_idx < len(lines) else m.group(0)
        kind = "method" if parent else "function"
        exported = not re.match(r"^[ \t]*(?:private|fileprivate|protected)[ \t]", line_text)
        doc_lang = "rust" if lang in ("swift", "kotlin") else lang
        col.add(
            name, kind, start_line, _brace_end_line(lines, start_idx, lang),
            parent_key=parent["local_key"] if parent else "",
            signature=line_text,
            docstring=_extract_doc_comment(lines, start_line, doc_lang),
            exported=exported,
        )

    for m in spec["imports"].finditer(text):
        start_line = text.count("\n", 0, m.start()) + 1
        col.edge("", "imports", m.group(1), start_line)
    return col.finish()


def _parse_ruby(text: str) -> tuple[list[dict], list[dict]]:
    lines = text.splitlines()
    col = _LineCollector(text, "ruby")
    stack: list[dict] = []

    def container_key() -> str:
        for entry in reversed(stack):
            if entry.get("key") and entry.get("kind") in ("class", "module"):
                return entry["key"]
        return ""

    for idx, line in enumerate(lines, 1):
        code = line.strip()
        if not code or code.startswith("#"):
            continue
        req = re.match(r"^require(?:_relative)?\s+['\"]([^'\"]+)['\"]", code)
        if req:
            col.edge("", "imports", req.group(1), idx)
        m_cls = re.match(r"^(class|module)\s+([A-Za-z_][\w:]*)", code)
        if m_cls and "<<" not in code.split()[0:2]:
            keyword, name = m_cls.group(1), m_cls.group(2)
            parent = container_key()
            key = col.add(
                name, "class" if keyword == "class" else "module", idx, idx,
                parent_key=parent, signature=code,
                docstring=_extract_doc_comment(lines, idx, "ruby"),
                exported=not name.startswith("_"),
            )
            stack.append({"key": key, "kind": keyword})
            if keyword == "class":
                base = re.search(r"<\s*([A-Za-z_][\w:]*)", code)
                if base:
                    col.edge(key, "inherits", base.group(1), idx)
            continue
        m_def = re.match(r"^def\s+(?:self\.)?([A-Za-z_]\w*[!?=]?)", code)
        if m_def:
            name = m_def.group(1)
            parent = container_key()
            endless = bool(re.search(r"\)\s*=|\bdef\s+[\w!?]+\s*=\s*", code))
            end_inline = code.endswith(" end") or "; end" in code
            key = col.add(
                name, "method" if parent else "function", idx, idx,
                parent_key=parent, signature=code,
                docstring=_extract_doc_comment(lines, idx, "ruby"),
                exported=not name.startswith("_"),
            )
            if not endless and not end_inline:
                stack.append({"key": key, "kind": "def"})
            continue
        m_attr = re.match(r"^attr_(?:reader|writer|accessor)\s+(.+)", code)
        if m_attr:
            for raw_name in m_attr.group(1).split(","):
                raw_name = raw_name.strip().lstrip(":").strip("'\"")
                if re.match(r"^[A-Za-z_]\w*$", raw_name):
                    col.add(raw_name, "field", idx, idx, parent_key=container_key(), signature=code, exported=True)
            continue
        if re.match(r"^end\b", code):
            if stack:
                entry = stack.pop()
                if entry.get("key") and entry["key"] in col.by_key:
                    col.by_key[entry["key"]]["end_line"] = idx
            continue
        if re.match(r"^(if|unless|while|until|for|case|begin)\b", code):
            stack.append({"key": "", "kind": "block"})
        elif re.search(r"\bdo\b(\s*\|[^|]*\|)?\s*$", code):
            stack.append({"key": "", "kind": "block"})
    return col.finish()


def _parse_shell(text: str) -> tuple[list[dict], list[dict]]:
    lines = text.splitlines()
    col = _LineCollector(text, "shell")
    for idx, line in enumerate(lines, 1):
        m = re.match(r"^[ \t]*(?:function[ \t]+)?([A-Za-z_]\w*)[ \t]*\(\s*\)[ \t]*(?:\{|$)", line)
        if not m:
            m = re.match(r"^[ \t]*function[ \t]+([A-Za-z_]\w*)\b", line)
        if m:
            col.add(
                m.group(1), "function", idx, _brace_end_line(lines, idx - 1, "shell"),
                signature=line.strip(),
                docstring=_extract_doc_comment(lines, idx, "shell"),
                exported=True,
            )
        src = re.match(r"^[ \t]*(?:source|\.)[ \t]+(['\"]?)([^'\"\s;]+)\1", line)
        if src:
            col.edge("", "imports", src.group(2), idx)
    return col.finish()


def _parse_sql(text: str) -> tuple[list[dict], list[dict]]:
    lines = text.splitlines()
    col = _LineCollector(text, "sql")
    pattern = re.compile(
        r"^[ \t]*CREATE[ \t]+(?:OR[ \t]+REPLACE[ \t]+)?"
        r"(?:(?:TEMP|TEMPORARY|UNLOGGED|GLOBAL|LOCAL|MATERIALIZED|UNIQUE)[ \t]+)*"
        r"(TABLE|VIEW|FUNCTION|PROCEDURE|TRIGGER|TYPE|SCHEMA|INDEX|SEQUENCE)[ \t]+"
        r"(?:IF[ \t]+NOT[ \t]+EXISTS[ \t]+)?([A-Za-z_\"\[][\w$.\"\[\]]*)",
        re.I | re.M,
    )
    kind_map = {
        "TABLE": "class", "VIEW": "class", "FUNCTION": "function",
        "PROCEDURE": "function", "TRIGGER": "function", "TYPE": "type",
        "SCHEMA": "module", "INDEX": "variable", "SEQUENCE": "variable",
    }
    for m in pattern.finditer(text):
        keyword = m.group(1).upper()
        if keyword in ("INDEX", "SEQUENCE"):
            continue
        raw_name = m.group(2).strip().strip('"[]')
        name = raw_name.split(".")[-1].strip('"[]')
        if not name:
            continue
        start_line = text.count("\n", 0, m.start()) + 1
        end_line = start_line
        for j in range(start_line - 1, min(len(lines), start_line + 200)):
            if ";" in lines[j]:
                end_line = j + 1
                break
        col.add(
            name, kind_map.get(keyword, "symbol"), start_line, end_line,
            signature=lines[start_line - 1].strip() if start_line - 1 < len(lines) else m.group(0),
            docstring=_extract_doc_comment(lines, start_line, "sql"),
            exported=True,
        )
    return col.finish()


def _parse_simple_language(text: str, lang: str) -> tuple[list[dict], list[dict]]:
    if lang == "ruby":
        return _parse_ruby(text)
    if lang == "shell":
        return _parse_shell(text)
    if lang == "sql":
        return _parse_sql(text)
    return _parse_brace_lang(text, lang)


def _parse_nonpython(text: str, lang: str) -> tuple[list[dict], list[dict]]:
    if lang in ("ruby", "php", "swift", "kotlin", "sql", "shell"):
        return _parse_simple_language(text, lang)
    if lang not in _CLIKE_LANGS:
        return [], []
    tokens = _tokenize_clike(text, lang)
    b = _Builder(text, lang, tokens)
    if lang in ("javascript", "typescript"):
        _parse_js(b)
    elif lang == "go":
        _parse_go(b)
    elif lang == "rust":
        _parse_rust(b)
    elif lang in ("java", "csharp"):
        _parse_jvm(b)
    elif lang in ("c", "cpp"):
        _parse_c(b)
    else:
        return [], []
    _scan_clike_calls(b)
    return b.finish()


# ---------------------------------------------------------------------------
# Публичный entrypoint
# ---------------------------------------------------------------------------


def _python_error_text(exc: BaseException) -> str:
    name = type(exc).__name__
    if isinstance(exc, SyntaxError):
        msg = exc.msg or "invalid syntax"
        line = exc.lineno
        return f"{name}: {msg}" + (f" (line {line})" if line else "")
    return _clip(_one_line(f"{name}: {exc}"), 500)


def parse_file(path: str, text: str, language: str | None = None) -> dict:
    """Разобрать один файл и вернуть словарь по контракту модуля.

    Никогда не бросает исключений на содержимом файла: синтаксическая
    ошибка Python, битые байты, слишком большой файл и т.п. отражаются
    в ``parse_error``.  ``text`` — уже декодированный текст; для bytes
    выполняется best-effort UTF-8 decode.  ``language`` (если задан)
    важнее расширения; поддерживаются псевдонимы (``py``, ``ts``, ...).

    ``symbols`` и ``edges`` возвращаются в стабильном порядке исходника.
    Для ``json``/``yaml``/``markdown``/``text`` списки пусты и ошибки нет.
    Файлы больше :data:`MAX_FILE_BYTES` получают ``parse_error="too_large"``.
    """
    path_str = _path_text(path)
    if text is None:
        text = ""
    elif isinstance(text, (bytes, bytearray, memoryview)):
        text = bytes(text).decode("utf-8", "replace")
    elif not isinstance(text, str):
        text = str(text)

    data = text.encode("utf-8", "replace")
    lang = _normalise_language(language, path_str)
    result: dict[str, Any] = {
        "path": path_str,
        "language": lang,
        "content_hash": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "line_count": text.count("\n") + 1,
        "symbols": [],
        "edges": [],
        "parse_error": "",
    }
    if len(data) > MAX_FILE_BYTES:
        result["parse_error"] = "too_large"
        return result

    symbols: list[dict] = []
    edges: list[dict] = []
    error = ""

    if lang == "python":
        try:
            symbols, edges = _parse_python_ast(text, path_str)
        except SyntaxError as exc:
            error = _python_error_text(exc)
            try:
                symbols, edges = _parse_python_fallback(text)
            except Exception:
                symbols, edges = [], []
        except Exception as exc:  # noqa: BLE001 - индекс не должен падать
            error = _python_error_text(exc)
            try:
                symbols, edges = _parse_python_fallback(text)
            except Exception:
                symbols, edges = [], []
    elif (lang in _CLIKE_LANGS or lang in ("ruby", "shell", "sql")) and lang not in _EMPTY_LANGS:
        try:
            symbols, edges = _parse_nonpython(text, lang)
        except Exception as exc:  # noqa: BLE001
            error = _python_error_text(exc)
            symbols, edges = [], []

    result["symbols"] = symbols
    result["edges"] = edges
    result["parse_error"] = error
    return result
