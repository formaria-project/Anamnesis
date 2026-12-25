"""Коннекторы Anamnesis для Python (без внешних зависимостей).

Два независимых сценария:

* :class:`CodeRepoConnector` — собрать исходники каталога и отправить их
  одним запросом ``POST /code/index`` (``client.code_index(...)``).
* :class:`MemoryDirectoryConnector` — разбить markdown/text-документы на
  чанки и записать их в память батчами через ``client.remember_bulk(...)``.

Подключение::

    import sys
    sys.path.insert(0, "sdk/python")
    from anamnesis import AnamnesisClient
    from anamnesis_connectors import CodeRepoConnector, MemoryDirectoryConnector

    client = AnamnesisClient("http://127.0.0.1:8090", token="...")

    repo = CodeRepoConnector(".")                  # repo по умолчанию — имя каталога
    print(repo.sync(client))                       # один POST /code/index

    docs = MemoryDirectoryConnector(client, "docs", topic="docs")
    print(docs.sync())                             # батчи POST /remember_bulk

Правила безопасности (одинаковые у обоих коннекторов):

* не обходятся каталоги ``.git``, ``node_modules``, ``vendor``, ``.venv``,
  ``venv``, ``dist``, ``build``, ``__pycache__``, ``target``;
* симлинки (и на файлы, и на каталоги) пропускаются;
* секретные пути пропускаются: ``.env``, любые ``.env.*`` кроме
  ``*.example`` / ``*.sample`` / ``*.template``, ``*.pem``, ``*.key``,
  ``id_rsa*``, ``id_ed25519*`` (а также ``id_ecdsa*``, ``id_dsa*``),
  ``credentials.json``, ``secrets.json``, ``.npmrc``, ``.pypirc``,
  ``.netrc``, ``.git-credentials``, всё внутри ``.ssh/`` и
  ``.aws/credentials``;
* бинарные файлы (с байтом NUL) и нечитаемые файлы пропускаются;
* текст декодируется как UTF-8 с заменой ошибочных байтов.

Ограничения:

* ``CodeRepoConnector`` умеет отправлять только один запрос за раз:
  если подходящих файлов больше ``max_files``, ``collect()``/``sync()``
  поднимают ``ValueError`` ещё до обращения к сети — так индекс не будет
  случайно подчищён (``prune=True``) или обновлён наполовину. Для очень
  больших деревьев есть явный ``sync_batched(client, prune=False)``,
  который шлёт батчи по ``batch_files`` без prune; с ``prune=True`` и
  несколькими батчами он отказывается работать (это небезопасно).
* ``MemoryDirectoryConnector`` режет текст без перекрытия и без семантики:
  сначала по абзацам (пустая строка), длинный абзац — по строкам,
  слишком длинная строка — жёстко по ``max_chars``. Каждый чанк
  гарантированно не длиннее ``max_chars`` (в символах Python).
* Сетевых ретраев и параллельных запросов нет; ошибки клиента
  (``AnamnesisError``) пробрасываются вызывающему.
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

__all__ = [
    "CodeRepoConnector",
    "MemoryDirectoryConnector",
    "DEFAULT_EXTENSIONS",
    "IGNORED_DIRS",
    "chunk_text",
    "is_secret_path",
]

#: Расширения, которые индексирует ``CodeRepoConnector`` по умолчанию
#: (те же, что поддерживает парсер кода Anamnesis). Регистр не важен.
DEFAULT_EXTENSIONS = (
    "py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "go", "rs", "java",
    "c", "h", "cc", "cpp", "cxx", "hpp", "hh", "cs", "kt", "kts", "rb",
    "php", "swift", "sql", "sh", "bash", "zsh", "json", "yml", "yaml", "md",
)

#: Каталоги, которые коннекторы не обходят ни на одном уровне вложенности.
IGNORED_DIRS = frozenset({
    ".git", "node_modules", "vendor", ".venv", "venv", "dist", "build",
    "__pycache__", "target",
})

_SAFE_ENV_SUFFIXES = frozenset({"example", "sample", "template"})
_SECRET_NAMES = frozenset({
    "credentials.json", "secrets.json", ".npmrc", ".pypirc", ".netrc",
    ".git-credentials",
})
_SECRET_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_SECRET_GLOBS = ("*.pem", "*.key")


def _posix_parts(rel_path: Any) -> list[str]:
    return [part for part in str(rel_path).replace("\\", "/").split("/")
            if part not in ("", ".")]


def is_secret_path(rel_path: Any) -> bool:
    """True, если путь (относительный, ``/`` или ``\\``) похож на секрет.

    Проверяются имена каталогов (``.ssh``) и имя файла. Это эвристика
    «лучше перестраховаться»: лишний файл не проиндексируется, зато
    приватный ключ или ``.env`` не утекут в индекс.
    """
    parts = _posix_parts(rel_path)
    if not parts:
        return False
    lowered = [part.lower() for part in parts]
    if ".ssh" in lowered:
        return True
    for index in range(len(lowered) - 1):
        if lowered[index] == ".aws" and lowered[index + 1] == "credentials":
            return True
    name = lowered[-1]
    if name == ".env":
        return True
    if name.startswith(".env."):
        # Разрешены только шаблоны вроде .env.example / .env.local.example.
        if name.rsplit(".", 1)[-1] not in _SAFE_ENV_SUFFIXES:
            return True
    if name in _SECRET_NAMES:
        return True
    if name.startswith(_SECRET_PREFIXES):
        return True
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in _SECRET_GLOBS):
        return True
    return False


def _normalize_extensions(extensions: Optional[Iterable[str]],
                          default: Iterable[str] = DEFAULT_EXTENSIONS) -> frozenset[str]:
    if extensions is None:
        raw: Iterable[str] = default
    elif isinstance(extensions, str):
        raw = [extensions]
    else:
        raw = extensions
    result: set[str] = set()
    for extension in raw:
        value = str(extension).strip().lower()
        if value.startswith("."):
            value = value[1:]
        result.add(value)
    return frozenset(result)


def _normalize_excludes(excludes: Any) -> tuple[str, ...]:
    if excludes is None:
        return ()
    if isinstance(excludes, str):
        excludes = [excludes]
    patterns: list[str] = []
    for raw in excludes:
        pattern = str(raw).replace("\\", "/").strip()
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.strip("/")
        if pattern:
            patterns.append(pattern)
    return tuple(patterns)


def _matches_excludes(rel_posix: str, name: str, is_dir: bool,
                      patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        if "/" not in pattern:
            if name == pattern or fnmatch.fnmatchcase(name, pattern):
                return True
        else:
            if rel_posix == pattern or fnmatch.fnmatchcase(rel_posix, pattern):
                return True
            if is_dir and rel_posix.startswith(pattern + "/"):
                return True
    return False


def _scan_files(root: Path, extensions: frozenset[str], excludes: Sequence[str],
                max_file_bytes: Optional[int]) -> list[tuple[str, Path]]:
    """Вернуть отсортированные ``(posix_path, absolute_path)`` кандидатов.

    Здесь только фильтры по пути/расширению/размеру; содержимое (NUL,
    декодирование) проверяется при чтении.
    """
    found: list[tuple[str, Path]] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        rel_dir = current_path.relative_to(root).as_posix()
        prefix = "" if rel_dir == "." else rel_dir + "/"
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            child_rel = prefix + dirname
            child_abs = current_path / dirname
            try:
                if child_abs.is_symlink():
                    continue
            except OSError:
                continue
            if dirname in IGNORED_DIRS:
                continue
            if is_secret_path(child_rel):
                continue
            if _matches_excludes(child_rel, dirname, True, excludes):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            rel = prefix + filename
            child_abs = current_path / filename
            try:
                if child_abs.is_symlink() or not child_abs.is_file():
                    continue
            except OSError:
                continue
            if is_secret_path(rel):
                continue
            if _matches_excludes(rel, filename, False, excludes):
                continue
            if Path(filename).suffix.lower().lstrip(".") not in extensions:
                continue
            if max_file_bytes is not None:
                try:
                    if child_abs.stat().st_size > max_file_bytes:
                        continue
                except OSError:
                    continue
            found.append((rel, child_abs))
    found.sort(key=lambda item: item[0])
    return found


def _read_text_file(path: Path, max_file_bytes: Optional[int] = None) -> Optional[str]:
    """Прочитать UTF-8 текст; None — нечитаемо, бинарно (NUL) или слишком велико."""
    try:
        if max_file_bytes is not None and path.stat().st_size > max_file_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    return data.decode("utf-8", errors="replace")


# --- CodeRepoConnector ------------------------------------------------------


class CodeRepoConnector:
    """Собрать исходники каталога для ``POST /code/index``.

    Аргументы:
        root: корень репозитория.
        repo: имя репозитория на сервере; по умолчанию ``Path(root).name``.
        extensions: разрешённые расширения (с точкой или без, регистр не
            важен). ``None`` — ``DEFAULT_EXTENSIONS``; ``[]`` — не брать ничего.
        max_file_bytes: файлы строго больше этого размера пропускаются.
        max_files: предохранитель от случайной отправки огромного дерева:
            при большем числе подходящих файлов ``collect()``/``sync()``
            поднимают ``ValueError``.
        excludes: имена/шаблоны каталогов (``generated``, ``*.min.js``) или
            пути/шаблоны относительно ``root`` (``docs/private``,
            ``src/*/gen``). Совпадение с именем каталога исключает всё
            его поддерево.
        batch_files: размер батча для необязательного ``sync_batched``.
    """

    def __init__(self, root: Any, repo: Optional[str] = None,
                 extensions: Optional[Iterable[str]] = None,
                 max_file_bytes: int = 262144, max_files: int = 2000,
                 excludes: Optional[Iterable[str]] = None,
                 batch_files: int = 100) -> None:
        root_path = Path(root)
        if not root_path.is_dir():
            raise ValueError(f"root is not a directory: {root!r}")
        self.root = root_path.resolve()
        self.repo = str(repo) if repo else (self.root.name or "repo")
        self.extensions = _normalize_extensions(extensions, DEFAULT_EXTENSIONS)
        self.max_file_bytes = int(max_file_bytes)
        self.max_files = int(max_files)
        self.excludes = _normalize_excludes(excludes)
        self.batch_files = int(batch_files)
        if self.max_file_bytes < 0:
            raise ValueError("max_file_bytes must be >= 0")
        if self.max_files < 1:
            raise ValueError("max_files must be >= 1")
        if self.batch_files < 1:
            raise ValueError("batch_files must be >= 1")

    def collect(self) -> list[dict[str, str]]:
        """Список ``{"path": "posix/rel", "text": "..."}``, отсортированный по path."""
        candidates = _scan_files(self.root, self.extensions, self.excludes,
                                 self.max_file_bytes)
        files: list[dict[str, str]] = []
        for rel, abs_path in candidates:
            text = _read_text_file(abs_path, self.max_file_bytes)
            if text is None:
                continue
            files.append({"path": rel, "text": text})
            if len(files) > self.max_files:
                raise ValueError(
                    f"too many files to index: more than max_files={self.max_files}; "
                    "narrow the repository or raise max_files "
                    "(sync_batched(client, prune=False) can send large trees in batches)")
        return files

    def payload(self, prune: bool = True) -> dict[str, Any]:
        """Тело запроса ``/code/index``: ``{repo, files, prune}``."""
        return {"repo": self.repo, "files": self.collect(), "prune": bool(prune)}

    def sync(self, client: Any, prune: bool = True) -> Any:
        """Отправить ровно один ``POST /code/index`` через ``client.code_index``.

        ``prune=True`` — зеркалировать индекс репозитория (сервер удалит из
        индекса файлы, которых нет в ``collect()``). Если файлов больше
        ``max_files``, поднимается ``ValueError`` до запроса — индекс не
        меняется.
        """
        files = self.collect()
        return client.code_index(self.repo, files, prune=bool(prune))

    def sync_batched(self, client: Any, prune: bool = False) -> list[Any]:
        """Необязательный вариант для больших деревьев: батчи по ``batch_files``.

        Возвращает список ответов ``/code/index`` (по одному на батч).
        С ``prune=True`` допустим только один батч (либо пустой набор файлов,
        когда нужно очистить индекс): иначе ранний батч удалил бы из индекса
        файлы, которые ещё не отправлены следующими. При ``prune=False``
        можно отправлять сколько угодно батчей; устаревшие файлы в индексе
        при этом не удаляются.
        """
        files = self.collect()
        size = self.batch_files
        batches = [files[i:i + size] for i in range(0, len(files), size)]
        if prune and len(batches) > 1:
            raise ValueError(
                "prune=True is unsafe with several batches: an early batch would "
                "prune files indexed by later batches; use prune=False or sync()")
        if not batches:
            if prune:
                return [client.code_index(self.repo, [], prune=True)]
            return []
        return [client.code_index(self.repo, batch, prune=bool(prune))
                for batch in batches]


# --- MemoryDirectoryConnector ----------------------------------------------


def _validate_max_chars(max_chars: Any) -> int:
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    return max_chars


def _chunk_text_with_lines(text: str, max_chars: int) -> list[tuple[str, int]]:
    """Вернуть ``(chunk, start_line)``; start_line — 1-based строка начала чанка."""
    _validate_max_chars(max_chars)
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    # Атомарные единицы (строка параграфа, строка длинного абзаца или кусок
    # длинной строки) и разделитель, который ставится перед единицей, если
    # чанк уже не пуст.
    units: list[tuple[int, str, str]] = []
    paragraph: list[tuple[int, str]] = []

    def flush_paragraph() -> None:
        if not paragraph:
            return
        joined = "\n".join(line for _line_no, line in paragraph)
        if len(joined) <= max_chars:
            units.append((paragraph[0][0], "\n\n", joined))
        else:
            for index, (line_no, line) in enumerate(paragraph):
                sep = "\n\n" if index == 0 else "\n"
                if len(line) <= max_chars:
                    units.append((line_no, sep, line))
                else:
                    for piece_index, start in enumerate(range(0, len(line), max_chars)):
                        units.append((line_no, sep if piece_index == 0 else "",
                                      line[start:start + max_chars]))
        paragraph.clear()

    for line_no, line in enumerate(lines, start=1):
        if line.strip() == "":
            flush_paragraph()
        else:
            paragraph.append((line_no, line))
    flush_paragraph()

    chunks: list[tuple[str, int]] = []
    current = ""
    current_line = 0
    for line_no, sep, unit in units:
        if not unit:
            continue
        if not current:
            current = unit
            current_line = line_no
            continue
        candidate = current + sep + unit
        if len(candidate) <= max_chars:
            current = candidate
        else:
            flushed = current.rstrip()
            if flushed:
                chunks.append((flushed, current_line))
            current = unit
            current_line = line_no
    flushed = current.rstrip()
    if flushed:
        chunks.append((flushed, current_line))
    return chunks


def chunk_text(text: str, max_chars: int = 1800) -> list[str]:
    """Разбить текст на чанки длиной не более ``max_chars`` (без перекрытия).

    Абзацы (разделённые пустыми строками) по возможности остаются целыми и
    пакуются в один чанк, пока помещаются. Длинный абзац режется по строкам,
    слишком длинная строка — на куски по ``max_chars``. Переводы строк
    нормализуются в ``\\n``; хвостовые пробелы в конце чанка отбрасываются;
    пустые/пробельные чанки не возвращаются. Для пустого/пробельного текста
    возвращается ``[]``.
    """
    return [chunk for chunk, _line in _chunk_text_with_lines(text, max_chars)]


class MemoryDirectoryConnector:
    """Записать markdown/text-файлы каталога в память Anamnesis чанками.

    Аргументы:
        client: объект с методом ``remember_bulk(items)`` (обычно
            ``AnamnesisClient``).
        root: каталог с документами.
        topic: тема для всех чанков.
        extensions: расширения файлов (с точкой или без); ``None`` —
            ``(".md", ".txt")``.
        max_chars: максимальная длина одного чанка в символах Python.
        source: поле ``source`` для записей (например, ``connector-files``).
        batch_size: сколько чанков отправлять в одном ``remember_bulk``.
        kind: поле ``kind`` для записей (по умолчанию ``document``).

    Каждый чанк отправляется как ``{"text", "topic", "kind", "source",
    "source_path", "source_line"}``: путь относительный, в posix-виде,
    ``source_line`` — 1-based номер строки начала чанка. Секретные пути,
    игнорируемые каталоги, симлинки, бинарные (NUL) и пустые файлы
    пропускаются; UTF-8 декодируется с заменой ошибочных байтов.
    """

    def __init__(self, client: Any, root: Any, topic: str = "docs",
                 extensions: Optional[Iterable[str]] = (".md", ".txt"),
                 max_chars: int = 1800, source: str = "connector-files",
                 batch_size: int = 100, kind: str = "document") -> None:
        root_path = Path(root)
        if not root_path.is_dir():
            raise ValueError(f"root is not a directory: {root!r}")
        _validate_max_chars(max_chars)
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        self.client = client
        self.root = root_path.resolve()
        self.topic = topic
        self.extensions = _normalize_extensions(
            extensions if extensions is not None else (".md", ".txt"))
        self.max_chars = max_chars
        self.source = source
        self.batch_size = batch_size
        self.kind = kind

    def collect(self) -> list[dict[str, Any]]:
        """Собрать элементы для ``remember_bulk`` без обращения к сети."""
        candidates = _scan_files(self.root, self.extensions, (), None)
        items: list[dict[str, Any]] = []
        for rel, abs_path in candidates:
            text = _read_text_file(abs_path)
            if text is None or not text.strip():
                continue
            for chunk, start_line in _chunk_text_with_lines(text, self.max_chars):
                items.append({
                    "text": chunk,
                    "topic": self.topic,
                    "kind": self.kind,
                    "source": self.source,
                    "source_path": rel[:512],
                    "source_line": int(start_line),
                })
        return items

    def sync(self) -> dict[str, Any]:
        """Собрать чанки и отправить их батчами; вернуть сводку.

        Сводка: ``files`` (сколько файлов дали чанки), ``chunks``,
        ``batches``, ``remembered`` (сумма ``count`` из ответов сервера или
        размер батча, если поля нет), ``topic``, ``source``, ``responses``
        (сырые ответы ``/remember_bulk``). Если подходящих чанков нет,
        запросы не отправляются.
        """
        items = self.collect()
        batches = [items[i:i + self.batch_size]
                   for i in range(0, len(items), self.batch_size)]
        responses: list[Any] = []
        remembered = 0
        for batch in batches:
            response = self.client.remember_bulk(batch)
            responses.append(response)
            count = response.get("count") if isinstance(response, Mapping) else None
            if isinstance(count, int) and not isinstance(count, bool):
                remembered += count
            else:
                remembered += len(batch)
        return {
            "files": len({item["source_path"] for item in items}),
            "chunks": len(items),
            "batches": len(batches),
            "remembered": remembered,
            "topic": self.topic,
            "source": self.source,
            "responses": responses,
        }
