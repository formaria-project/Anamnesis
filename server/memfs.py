#!/usr/bin/env python3
"""Формат MemFS и детерминированный экспорт памяти Anamnesis.

Модуль не зависит от остального ``server`` и использует только стандартную
библиотеку Python 3.12+.  Он описывает три вещи:

* канонические относительные POSIX-пути MemFS (кодирование сегментов,
  editable/read-only зоны и topic-пути);
* Markdown-документ с JSON-frontmatter и блоками-фактами
  ``<!-- anamnesis:fact {...} -->``;
* детерминированные архивы (tar, tar.gz, zip) и экспорт истории в bare
  git-репозиторий, упакованный в tar.gz.

Формат Markdown
---------------
Документ имеет вид::

    ---
    {"kind":"topic","schema":"anamnesis.memfs/v1","title":"..."}
    ---

    <!-- anamnesis:fact {"id":"b0123abcd","kind":"fact","tags":[]} -->
    Текст первого блока.

    <!-- anamnesis:fact {"id":"b89abcdef","kind":"decision","tags":["x"]} -->
    Текст второго блока.

Frontmatter необязателен; если он есть, то это первая строка ``---``,
одна строка компактного JSON-объекта и закрывающая строка ``---``.  После
неё допускается пустая строка.  ``parse_markdown`` принимает и красиво
отформатированный JSON, а ``render_markdown`` всегда пишет канонический
вариант: ключи frontmatter отсортированы, JSON компактный, переводы строк
только LF, между блоками ровно одна пустая строка.  В конце непустого
документа стоит один LF; документ без блоков заканчивается сразу после
закрывающей строки ``---\\n``.

Блок начинается строкой, которая после ``strip()`` начинается с
``<!-- anamnesis:fact`` и заканчивается ``-->``.  JSON между этими частями
должен быть объектом.  Текст блока — все строки до следующего маркера;
пустые (whitespace-only) строки с начала и конца обрезаются.  Текст не может
быть пустым и содержать строку-маркер.  Соседние блоки без пустой строки
между ними допустимы.  Текст до первого маркера может состоять только из
пробельных строк.

Во frontmatter разрешены только поля ``schema``, ``title``, ``kind``,
``tags``, ``pinned``, ``priority``, ``expires_at``, ``review_after``,
``valid_from``.  ``kind`` документа — один из :data:`KINDS`; ``kind`` блока
— независимое короткое имя вида факта (по умолчанию ``"fact"``).  Если
``kind`` документа не задан, используется ``default_kind``, а недопустимое
значение ``default_kind`` (включая историческое значение по умолчанию
``"fact"``) трактуется как незаданное и заменяется на ``"topic"``: так
пустой документ всегда получает корректный frontmatter.  Вызывающий код
обычно передаёт сюда ``kind_for_path(path)``.

Пути
----
Сегмент — это либо безопасная строка ``[a-z0-9_-]+`` целиком, либо строка,
в которой каждый байт UTF-8 записан как ``%XX`` (шестнадцатеричные цифры
верхнего регистра) целиком.  Смешивать эти формы в одном сегменте нельзя:
проверка каноничности делает ``decode_segment`` → ``encode_segment`` и
сравнивает результат с исходным сегментом.  Точка в именах файлов
``*.md`` и в служебных путях read-only зон — литеральный разделитель
расширения/имени, а не часть кодируемого сегмента.

Editable-зоны: ``profile.md``, ``profile/**/*.md``, ``topics/**/*.md``,
``timeline/**/*.md``.  Вложенность в трёх каталогах допускается; все
промежуточные каталоги и stem файла обязаны быть каноническими
сегментами.  Read-only-зоны: ``README.md``, ``index.md``, ``timeline.md``,
``inbox/*``, ``sources/*``, ``streams/*``, ``.anamnesis/*``.

Экспорт
-------
``build_snapshot`` и ``build_git_bare_tar`` детерминированы: одинаковый вход
даёт побайтно одинаковый архив.  В tar/zip/tar.gz-снимках mtime=0, uid/gid=0,
имена владельцев пусты, режим 0644; gzip не хранит имя файла.  В
git-архиве время коммита хранится только внутри git-объектов, а mtime
tar-членов равен нулю.  ``build_git_bare_tar`` не запускает git и не
использует shell: объекты собираются на чистом Python (SHA-1, zlib).
Поле ``source`` снимка принимается для совместимости, но в commit-объект не
попадает: автор и коммиттер фиксированы как
``Anamnesis <anamnesis@localhost>``.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import re
import tarfile
import zipfile
import zlib
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping

__all__ = [
    "SCHEMA",
    "MAX_FILE_BYTES",
    "MAX_BLOCKS",
    "MAX_BLOCK_CHARS",
    "MAX_FRONTMATTER_BYTES",
    "MAX_PATH_CHARS",
    "MAX_SEGMENT_CHARS",
    "KINDS",
    "MemfsFormatError",
    "encode_segment",
    "decode_segment",
    "encode_topic",
    "topic_to_path",
    "path_to_topic",
    "validate_path",
    "validate_editable_path",
    "is_readonly_path",
    "kind_for_path",
    "topic_for_doc",
    "parse_markdown",
    "render_markdown",
    "canonicalize",
    "content_hash",
    "tree_hash_for",
    "build_snapshot",
    "build_git_bare_tar",
]

SCHEMA = "anamnesis.memfs/v1"
MAX_FILE_BYTES = 262144
MAX_BLOCKS = 1000
MAX_BLOCK_CHARS = 8000
MAX_FRONTMATTER_BYTES = 8192
KINDS = ("topic", "profile", "timeline")

MAX_PATH_CHARS = 240
MAX_SEGMENT_CHARS = 80

_SAFE_SEGMENT_RE = re.compile(r"^[a-z0-9_-]+$")
_SAFE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
_HEX2_RE = re.compile(r"^[0-9A-Fa-f]{2}$")
_BLOCK_ID_RE = re.compile(r"^b[0-9a-f]{8}$")

_MARKER_PREFIX = "<!-- anamnesis:fact"
_MARKER_SUFFIX = "-->"

_FRONTMATTER_KEYS = frozenset({
    "schema",
    "title",
    "kind",
    "tags",
    "pinned",
    "priority",
    "expires_at",
    "review_after",
    "valid_from",
})
_BLOCK_JSON_KEYS = frozenset({
    "id",
    "kind",
    "tags",
    "pinned",
    "priority",
    "expires_at",
    "review_after",
    "valid_from",
})
_BLOCK_INPUT_KEYS = _BLOCK_JSON_KEYS | {"text"}

_READONLY_ROOT_FILES = frozenset({"README.md", "index.md", "timeline.md"})
_READONLY_PREFIXES = ("inbox/", "sources/", "streams/", ".anamnesis/")
_EDITABLE_TREES = {"profile": "profile", "topics": "topic", "timeline": "timeline"}

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_GIT_CONFIG = (
    b"[core]\n"
    b"\trepositoryformatversion = 0\n"
    b"\tfilemode = true\n"
    b"\tbare = true\n"
)


class MemfsFormatError(ValueError):
    """Ошибка формата MemFS: путь, frontmatter, блок, размер или архив."""


# ---------------------------------------------------------------------------
# Кодирование и проверка путей
# ---------------------------------------------------------------------------


def _encode_utf8(value: str, where: str) -> bytes:
    """Строгий UTF-8; не-строки и одиночные суррогаты — MemfsFormatError."""
    if not isinstance(value, str):
        raise MemfsFormatError(f"{where}: ожидается строка")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise MemfsFormatError(f"{where}: строка не является корректным UTF-8") from exc


def encode_segment(text: str) -> str:
    """Закодировать один сегмент пути MemFS.

    Безопасный сегмент ``[a-z0-9_-]+`` возвращается без изменений.  Иначе
    кодируется каждый байт UTF-8 в виде ``%XX`` (верхний регистр); это
    относится и к пробелу (``%20``), и к заглавным буквам.  Пустой сегмент,
    ``.``, ``..``, NUL, ``/`` и ``\\`` запрещены.  Результат длиннее 80
    символов запрещён.
    """
    if not isinstance(text, str):
        raise MemfsFormatError("сегмент пути: ожидается строка")
    if text == "":
        raise MemfsFormatError("сегмент пути не может быть пустым")
    if "/" in text or "\\" in text or "\x00" in text:
        raise MemfsFormatError(
            "сегмент пути не может содержать '/', '\\\\' или NUL")
    if text in (".", ".."):
        raise MemfsFormatError("сегмент '.' или '..' запрещён")
    if _SAFE_SEGMENT_RE.fullmatch(text):
        encoded = text
    else:
        data = _encode_utf8(text, "сегмент пути")
        encoded = "".join(f"%{byte:02X}" for byte in data)
    if len(encoded) > MAX_SEGMENT_CHARS:
        raise MemfsFormatError(
            f"сегмент пути длиннее {MAX_SEGMENT_CHARS} символов после кодирования")
    return encoded


def decode_segment(seg: str) -> str:
    """Декодировать сегмент пути MemFS.

    Принимает безопасные литералы ``[a-z0-9_-]`` и percent-последовательности
    ``%HH`` (hex в любом регистре).  Байты после percent-декодирования
    обязаны быть строгим UTF-8; результат не должен быть пустым, ``.``,
    ``..`` и не может содержать ``/``, ``\\`` или NUL.  Каноничность
    (в частности, верхний регистр hex и отсутствие over-encoding) проверяет
    ``validate_path``; сам ``decode_segment`` — обычный строгий декодер.
    """
    if not isinstance(seg, str) or seg == "":
        raise MemfsFormatError("сегмент пути: ожидается непустая строка")
    if len(seg) > MAX_SEGMENT_CHARS:
        raise MemfsFormatError(
            f"сегмент пути длиннее {MAX_SEGMENT_CHARS} символов")
    raw = bytearray()
    index = 0
    while index < len(seg):
        char = seg[index]
        if char == "%":
            if index + 2 >= len(seg) or not _HEX2_RE.fullmatch(seg[index + 1:index + 3]):
                raise MemfsFormatError("некорректная percent-последовательность")
            raw.append(int(seg[index + 1:index + 3], 16))
            index += 3
        elif char in _SAFE_CHARS:
            raw.append(ord(char))
            index += 1
        else:
            raise MemfsFormatError(
                f"недопустимый символ {char!r} в закодированном сегменте")
    try:
        decoded = bytes(raw).decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise MemfsFormatError("сегмент не является корректным UTF-8") from exc
    if decoded == "" or decoded in (".", ".."):
        raise MemfsFormatError("декодированный сегмент пуст или является '.'/'..'")
    if "/" in decoded or "\\" in decoded or "\x00" in decoded:
        raise MemfsFormatError(
            "декодированный сегмент содержит '/', '\\\\' или NUL")
    return decoded


def _canonical_segment_decoded(seg: str) -> str:
    """Проверить канонический сегмент (без литеральных точек) и вернуть текст."""
    if not isinstance(seg, str) or seg == "":
        raise MemfsFormatError("сегмент пути не может быть пустым")
    if len(seg) > MAX_SEGMENT_CHARS:
        raise MemfsFormatError(
            f"сегмент пути длиннее {MAX_SEGMENT_CHARS} символов")
    if "/" in seg or "\\" in seg or "\x00" in seg:
        raise MemfsFormatError("сегмент пути содержит запрещённый символ")
    decoded = decode_segment(seg)
    if encode_segment(decoded) != seg:
        raise MemfsFormatError(f"неканонический сегмент пути: {seg!r}")
    return decoded


def _decode_md_filename(seg: str) -> str:
    """Проверить финальный сегмент ``<канонический stem>.md`` и вернуть stem."""
    if not isinstance(seg, str) or not seg.endswith(".md") or len(seg) <= 3:
        raise MemfsFormatError("имя markdown-документа должно иметь непустой stem и суффикс .md")
    return _canonical_segment_decoded(seg[:-3])


def _is_canonical_plain_chunk(part: str) -> bool:
    """Канонический неделимый кусок имени без литеральных точек."""
    if part == "":
        return False
    if _SAFE_SEGMENT_RE.fullmatch(part):
        return True
    try:
        decoded = decode_segment(part)
        return encode_segment(decoded) == part
    except MemfsFormatError:
        return False


def _validate_readonly_segment(seg: str) -> None:
    """Проверить сегмент read-only файла (допускаются литеральные точки).

    Сегмент разбивается по точкам; каждый непустой кусок обязан быть
    каноническим (литерал ``[a-z0-9_-]+`` либо полностью percent-кодированный
    канонический сегмент).  Допускается одна ведущая точка (``.keep``), но не
    ``.``/``..``, не пустые куски и не точка в конце.
    """
    if not isinstance(seg, str) or seg == "":
        raise MemfsFormatError("сегмент пути не может быть пустым")
    if len(seg) > MAX_SEGMENT_CHARS:
        raise MemfsFormatError(
            f"сегмент пути длиннее {MAX_SEGMENT_CHARS} символов")
    if "/" in seg or "\\" in seg or "\x00" in seg or seg in (".", ".."):
        raise MemfsFormatError("недопустимый сегмент пути")
    parts = seg.split(".")
    if parts[0] == "":
        chunks = parts[1:]
        if not chunks:
            raise MemfsFormatError("недопустимый сегмент пути")
    else:
        chunks = parts
    if any(chunk == "" for chunk in chunks):
        raise MemfsFormatError("пустой кусок имени файла запрещён")
    for chunk in chunks:
        if not _is_canonical_plain_chunk(chunk):
            raise MemfsFormatError(f"неканонический сегмент пути: {seg!r}")


def encode_topic(topic: str) -> str:
    """Закодировать topic (сегменты через ``/``), сохранив разделители."""
    if not isinstance(topic, str) or topic == "":
        raise MemfsFormatError("topic: ожидается непустая строка")
    parts = topic.split("/")
    if any(part == "" for part in parts):
        raise MemfsFormatError("topic не может содержать пустые сегменты")
    return "/".join(encode_segment(part) for part in parts)


def topic_to_path(topic: str) -> str:
    """Получить канонический путь ``topics/<encoded topic>.md``."""
    encoded = encode_topic(topic)
    path = f"topics/{encoded}.md"
    return validate_path(path)


def _decode_editable_relative(segs: list[str]) -> str:
    """Декодировать сегменты editable-дерева (без корневого имени)."""
    if len(segs) < 2:
        raise MemfsFormatError("неполный путь документа")
    decoded = [_canonical_segment_decoded(seg) for seg in segs[1:-1]]
    decoded.append(_decode_md_filename(segs[-1]))
    return "/".join(decoded)


def _classify_path(path: str) -> tuple[bool, str | None]:
    """Проверить путь и вернуть ``(read_only, kind_документа)``.

    Для read-only путей kind равен ``None``.  Для некорректного или
    неизвестного пути выбрасывается :class:`MemfsFormatError`.
    """
    if not isinstance(path, str) or path == "":
        raise MemfsFormatError("путь: ожидается непустая строка")
    if len(path) > MAX_PATH_CHARS:
        raise MemfsFormatError(
            f"путь длиннее {MAX_PATH_CHARS} символов")
    if "\\" in path or "\x00" in path:
        raise MemfsFormatError("путь не может содержать '\\\\' или NUL")
    if path.startswith("/") or path.endswith("/") or "//" in path:
        raise MemfsFormatError("путь должен быть относительным и без пустых сегментов")
    segs = path.split("/")
    if any(seg in ("", ".", "..") for seg in segs):
        raise MemfsFormatError("путь содержит пустой сегмент, '.' или '..'")
    if any(len(seg) > MAX_SEGMENT_CHARS for seg in segs):
        raise MemfsFormatError(
            f"сегмент пути длиннее {MAX_SEGMENT_CHARS} символов")

    if path in _READONLY_ROOT_FILES:
        return True, None
    for prefix in _READONLY_PREFIXES:
        if path.startswith(prefix):
            rest = path[len(prefix):]
            for seg in rest.split("/"):
                _validate_readonly_segment(seg)
            return True, None

    if path == "profile.md":
        return False, "profile"
    root = segs[0]
    if root in _EDITABLE_TREES and len(segs) >= 2:
        _decode_editable_relative(segs)
        return False, _EDITABLE_TREES[root]

    raise MemfsFormatError(f"путь вне разрешённых зон MemFS: {path!r}")


def validate_path(path: str, allow_readonly: bool = True) -> str:
    """Проверить путь MemFS и вернуть его без изменений.

    Допустимы только известные read-only и editable зоны.  При
    ``allow_readonly=False`` read-only пути отвергаются.
    """
    readonly, _kind = _classify_path(path)
    if readonly and not allow_readonly:
        raise MemfsFormatError(f"read-only путь запрещён для записи: {path!r}")
    return path


def validate_editable_path(path: str) -> str:
    """Проверить, что путь относится к editable-зоне, и вернуть его."""
    return validate_path(path, allow_readonly=False)


def is_readonly_path(path: str) -> bool:
    """Вернуть ``True`` для read-only пути и ``False`` для editable.

    Путь предварительно валидируется, поэтому для некорректного/неизвестного
    пути выбрасывается :class:`MemfsFormatError`.
    """
    readonly, _kind = _classify_path(path)
    return readonly


def kind_for_path(path: str) -> str:
    """Вид editable-документа из :data:`KINDS` по его пути."""
    readonly, kind = _classify_path(path)
    if readonly or kind is None:
        raise MemfsFormatError(
            f"read-only путь не является документом вида из KINDS: {path!r}")
    return kind


def path_to_topic(path: str) -> str:
    """Обратное к :func:`topic_to_path`: декодировать topic из пути."""
    readonly, kind = _classify_path(path)
    if readonly or kind != "topic":
        raise MemfsFormatError(f"путь не является topic-документом: {path!r}")
    return _decode_editable_relative(path.split("/"))


def topic_for_doc(path: str, frontmatter: dict | None = None) -> str:
    """Вернуть стабильный topic/ключ документа по его пути.

    ``topics/...`` → topic (как в :func:`path_to_topic`); ``profile.md`` →
    ``profile``; ``profile/...`` → ``profile/<decoded>``; ``timeline/...`` →
    ``timeline/<decoded>``.  ``frontmatter`` не обязателен и не влияет на
    результат: topic выводится из пути (в frontmatter поля topic нет).
    """
    del frontmatter  # параметр оставлен для совместимости сигнатуры
    readonly, kind = _classify_path(path)
    if readonly or kind is None:
        raise MemfsFormatError(f"read-only путь не имеет topic документа: {path!r}")
    if path == "profile.md":
        return "profile"
    relative = _decode_editable_relative(path.split("/"))
    if kind == "profile":
        return f"profile/{relative}"
    if kind == "timeline":
        return f"timeline/{relative}"
    return relative


# ---------------------------------------------------------------------------
# Markdown: разбор, рендер и канонизация
# ---------------------------------------------------------------------------


def _normalize_markdown_bytes(content: str) -> str:
    """Проверить UTF-8/NUL/размер входа и нормализовать переводы строк в LF."""
    data = _encode_utf8(content, "Markdown-документ")
    if b"\x00" in data:
        raise MemfsFormatError("Markdown-документ содержит NUL")
    if len(data) > MAX_FILE_BYTES:
        raise MemfsFormatError(
            f"Markdown-документ больше {MAX_FILE_BYTES} байт UTF-8")
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _ensure_field_str(
    value: object,
    where: str,
    *,
    max_len: int | None = None,
    nonblank: bool = False,
) -> str:
    """Проверить строковое поле метаданных (UTF-8, без NUL, при необходимости длина)."""
    if not isinstance(value, str):
        raise MemfsFormatError(f"{where}: ожидается строка")
    _encode_utf8(value, where)
    if "\x00" in value:
        raise MemfsFormatError(f"{where}: NUL запрещён")
    if max_len is not None and len(value) > max_len:
        raise MemfsFormatError(f"{where}: длина больше {max_len} символов")
    if nonblank and value.strip() == "":
        raise MemfsFormatError(f"{where}: пустое значение запрещено")
    return value


def _optional_field_str(value: object, where: str) -> str | None:
    """Строка или ``None`` для необязательного временного поля."""
    if value is None:
        return None
    return _ensure_field_str(value, where)


def _validate_tags(
    value: object,
    where: str,
    *,
    allow_tuple: bool,
) -> list[str]:
    """Проверить ``tags`` (JSON-список строк; при рендере можно tuple)."""
    allowed = (list, tuple) if allow_tuple else (list,)
    if not isinstance(value, allowed):
        raise MemfsFormatError(f"{where}.tags: ожидается список строк")
    result: list[str] = []
    for index, item in enumerate(value):
        result.append(_ensure_field_str(item, f"{where}.tags[{index}]"))
    return result


def _validate_bool(value: object, where: str) -> bool:
    """Строгое булево значение (int 0/1 не подходит)."""
    if not isinstance(value, bool):
        raise MemfsFormatError(f"{where}: ожидается bool")
    return value


def _validate_priority(value: object, where: str) -> int | float:
    """Конечное число (int/float, не bool) для priority."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemfsFormatError(f"{where}: ожидается int или float")
    if isinstance(value, float) and not math.isfinite(value):
        raise MemfsFormatError(f"{where}: число должно быть конечным")
    return value


def _validate_block_id(value: object, where: str = "id блока") -> str:
    """Проверить идентификатор блока ``b`` + 8 hex-цифр нижнего регистра."""
    if not isinstance(value, str) or not _BLOCK_ID_RE.fullmatch(value):
        raise MemfsFormatError(
            f"{where}: ожидается идентификатор вида b[0-9a-f]{{8}}")
    return value


def _unknown_keys(raw: Mapping, allowed: frozenset[str], where: str) -> None:
    """Отвергнуть неизвестные ключи метаданных."""
    unknown = set(raw) - allowed
    if unknown:
        names = ", ".join(sorted(str(key) for key in unknown)[:10])
        raise MemfsFormatError(f"{where}: неизвестные ключи: {names}")


def _normalize_frontmatter(
    raw: object,
    *,
    default_kind: str | None,
    require_kind: bool,
    allow_tuple_tags: bool,
    where: str = "frontmatter",
) -> dict:
    """Проверить frontmatter и вернуть полный словарь со значениями по умолчанию."""
    if not isinstance(raw, dict):
        raise MemfsFormatError(f"{where}: ожидается JSON-объект")
    _unknown_keys(raw, _FRONTMATTER_KEYS, where)

    schema = raw.get("schema", SCHEMA)
    if schema != SCHEMA or not isinstance(schema, str):
        raise MemfsFormatError(f"{where}.schema: ожидается {SCHEMA!r}")

    title = _ensure_field_str(raw.get("title", ""), f"{where}.title", max_len=300)

    if "kind" in raw:
        kind = raw["kind"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise MemfsFormatError(
                f"{where}.kind: ожидается одно из {', '.join(KINDS)}")
    else:
        if require_kind:
            raise MemfsFormatError(f"{where}.kind: обязательное поле")
        # "fact" — вид блока, а не документа.  Недопустимый default_kind
        # трактуем как незаданный, чтобы пустой документ оставался валидным.
        if isinstance(default_kind, str) and default_kind in KINDS:
            kind = default_kind
        else:
            kind = "topic"

    tags = _validate_tags(
        raw.get("tags", []), where, allow_tuple=allow_tuple_tags)
    pinned = _validate_bool(raw.get("pinned", False), f"{where}.pinned")
    priority = _validate_priority(raw.get("priority", 0), f"{where}.priority")
    expires_at = _optional_field_str(raw.get("expires_at"), f"{where}.expires_at")
    review_after = _optional_field_str(
        raw.get("review_after"), f"{where}.review_after")
    valid_from = _optional_field_str(raw.get("valid_from"), f"{where}.valid_from")

    return {
        "schema": SCHEMA,
        "title": title,
        "kind": kind,
        "tags": tags,
        "pinned": pinned,
        "priority": priority,
        "expires_at": expires_at,
        "review_after": review_after,
        "valid_from": valid_from,
    }


def _normalize_block_meta(
    raw: object,
    *,
    require_id: bool,
    allow_tuple_tags: bool,
    where: str,
) -> dict:
    """Проверить метаданные блока (без текста) и вернуть поля со значениями по умолчанию."""
    if not isinstance(raw, dict):
        raise MemfsFormatError(f"{where}: ожидается JSON-объект")
    _unknown_keys(raw, _BLOCK_JSON_KEYS, where)

    if "id" in raw:
        block_id: str | None = _validate_block_id(raw["id"], f"{where}.id")
    else:
        if require_id:
            raise MemfsFormatError(f"{where}.id: обязательное поле")
        block_id = None

    block_kind = _ensure_field_str(
        raw.get("kind", "fact"), f"{where}.kind", max_len=32, nonblank=True)
    tags = _validate_tags(
        raw.get("tags", []), where, allow_tuple=allow_tuple_tags)
    pinned = _validate_bool(raw.get("pinned", False), f"{where}.pinned")
    priority = _validate_priority(raw.get("priority", 0), f"{where}.priority")
    expires_at = _optional_field_str(raw.get("expires_at"), f"{where}.expires_at")
    review_after = _optional_field_str(
        raw.get("review_after"), f"{where}.review_after")
    valid_from = _optional_field_str(raw.get("valid_from"), f"{where}.valid_from")

    return {
        "id": block_id,
        "kind": block_kind,
        "tags": tags,
        "pinned": pinned,
        "priority": priority,
        "expires_at": expires_at,
        "review_after": review_after,
        "valid_from": valid_from,
    }


def _ordered_block(meta: Mapping, text: str) -> dict:
    """Собрать блок в каноническом порядке ключей."""
    return {
        "id": meta["id"],
        "kind": meta["kind"],
        "text": text,
        "tags": meta["tags"],
        "pinned": meta["pinned"],
        "priority": meta["priority"],
        "expires_at": meta["expires_at"],
        "review_after": meta["review_after"],
        "valid_from": meta["valid_from"],
    }


class _DuplicateJSONKey(ValueError):
    """Внутренняя ошибка: в JSON-объекте повторяется ключ."""


def _loads_json_object(raw: str, where: str) -> dict:
    """Строго разобрать JSON-объект (без дублей ключей и NaN/Infinity)."""
    def _pairs_hook(pairs: list[tuple[str, object]]) -> dict:
        obj: dict = {}
        for key, value in pairs:
            if key in obj:
                raise _DuplicateJSONKey(key)
            obj[key] = value
        return obj

    def _bad_constant(value: str) -> None:
        raise ValueError(f"недопустимая JSON-константа {value}")

    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_pairs_hook,
            parse_constant=_bad_constant,
        )
    except MemfsFormatError:
        raise
    except (ValueError, TypeError, RecursionError) as exc:
        raise MemfsFormatError(f"{where}: некорректный JSON ({exc})") from exc
    if not isinstance(parsed, dict):
        raise MemfsFormatError(f"{where}: ожидается JSON-объект")
    return parsed


def _marker_inner(line: str) -> str | None:
    """Вернуть JSON-часть строки-маркера либо ``None``, если это не маркер."""
    stripped = line.strip()
    if not (stripped.startswith(_MARKER_PREFIX) and stripped.endswith(_MARKER_SUFFIX)):
        return None
    inner = stripped[len(_MARKER_PREFIX):-len(_MARKER_SUFFIX)].strip()
    return inner


def _trim_blank_lines(lines: Iterable[str]) -> str:
    """Обрезать пустые (whitespace-only) строки в начале и конце, склеив через LF."""
    values = list(lines)
    start = 0
    end = len(values)
    while start < end and values[start].strip() == "":
        start += 1
    while end > start and values[end - 1].strip() == "":
        end -= 1
    return "\n".join(values[start:end])


def _parse_blocks(body_lines: list[str]) -> list[dict]:
    """Разобрать тело документа (строки после frontmatter) в список блоков."""
    markers: list[tuple[int, str]] = []
    for index, line in enumerate(body_lines):
        inner = _marker_inner(line)
        if inner is not None:
            markers.append((index, inner))

    if not markers:
        if any(line.strip() != "" for line in body_lines):
            raise MemfsFormatError("текст до первого блока-маркера запрещён")
        return []

    if len(markers) > MAX_BLOCKS:
        raise MemfsFormatError(f"в документе больше {MAX_BLOCKS} блоков")

    first_index = markers[0][0]
    if any(line.strip() != "" for line in body_lines[:first_index]):
        raise MemfsFormatError("текст до первого блока-маркера запрещён")

    blocks: list[dict] = []
    for position, (marker_index, inner) in enumerate(markers):
        where = f"блок {position + 1}"
        meta_raw = _loads_json_object(inner, f"{where}: метаданные")
        meta = _normalize_block_meta(
            meta_raw,
            require_id=False,
            allow_tuple_tags=False,
            where=where,
        )
        next_index = (
            markers[position + 1][0]
            if position + 1 < len(markers)
            else len(body_lines)
        )
        text = _trim_blank_lines(body_lines[marker_index + 1:next_index])
        if text == "":
            raise MemfsFormatError(f"{where}: пустой текст блока")
        if len(text) > MAX_BLOCK_CHARS:
            raise MemfsFormatError(
                f"{where}: текст длиннее {MAX_BLOCK_CHARS} символов")
        blocks.append(_ordered_block(meta, text))
    return blocks


def parse_markdown(
    content: str,
    default_kind: str = "fact",
) -> tuple[dict, list[dict]]:
    """Разобрать Markdown-документ MemFS.

    Возвращает ``(frontmatter, blocks)``.  Frontmatter всегда содержит все
    разрешённые ключи со значениями по умолчанию; блоки — в порядке текста,
    с ключами ``id, kind, text, tags, pinned, priority, expires_at,
    review_after, valid_from``.  Отсутствующий ``id`` блока — ``None``.
    ``default_kind`` используется, если в frontmatter нет ``kind`` (см.
    docstring модуля о значении по умолчанию ``"fact"``).

    NUL, не-UTF-8 суррогаты, превышение лимитов, неизвестные ключи, дубли
    JSON-ключей, NaN/Infinity, текст до первого маркера и пустые блоки
    приводят к :class:`MemfsFormatError`.
    """
    normalized = _normalize_markdown_bytes(content)
    lines = normalized.split("\n")
    frontmatter_raw: str | None = None
    if lines and lines[0] == "---":
        closing = None
        for index in range(1, len(lines)):
            if lines[index] == "---":
                closing = index
                break
        if closing is None:
            raise MemfsFormatError("frontmatter не закрыт строкой '---'")
        frontmatter_raw = "\n".join(lines[1:closing])
        body_lines = lines[closing + 1:]
    else:
        body_lines = lines

    if frontmatter_raw is not None:
        fm_bytes = _encode_utf8(frontmatter_raw, "frontmatter")
        if len(fm_bytes) > MAX_FRONTMATTER_BYTES:
            raise MemfsFormatError(
                f"frontmatter больше {MAX_FRONTMATTER_BYTES} байт UTF-8")
        fm_json = _loads_json_object(frontmatter_raw, "frontmatter")
        frontmatter = _normalize_frontmatter(
            fm_json,
            default_kind=default_kind,
            require_kind=False,
            allow_tuple_tags=False,
        )
    else:
        frontmatter = _normalize_frontmatter(
            {},
            default_kind=default_kind,
            require_kind=False,
            allow_tuple_tags=False,
        )

    blocks = _parse_blocks(body_lines)
    return frontmatter, blocks


def _normalize_block_text(value: object, where: str) -> str:
    """Канонизировать текст блока: LF, обрезка пустых краёв, проверка лимитов/маркеров."""
    if not isinstance(value, str):
        raise MemfsFormatError(f"{where}.text: ожидается строка")
    data = _encode_utf8(value, f"{where}.text")
    if b"\x00" in data:
        raise MemfsFormatError(f"{where}.text: NUL запрещён")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    text = _trim_blank_lines(normalized.split("\n"))
    if text == "":
        raise MemfsFormatError(f"{where}.text: пустой текст блока")
    if len(text) > MAX_BLOCK_CHARS:
        raise MemfsFormatError(
            f"{where}.text: текст длиннее {MAX_BLOCK_CHARS} символов")
    if any(_marker_inner(line) is not None for line in text.split("\n")):
        raise MemfsFormatError(
            f"{where}.text: текст не может содержать строку-маркер блока")
    return text


def _dumps_canonical(
    value: object,
    *,
    sort_keys: bool,
    where: str,
) -> tuple[str, bytes]:
    """Канонический JSON (UTF-8 без ASCII-escape, компактный) и его байты."""
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=sort_keys,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise MemfsFormatError(f"{where}: не удалось сериализовать JSON ({exc})") from exc
    return text, _encode_utf8(text, where)


def _block_meta_json(meta: Mapping) -> str:
    """Канонический JSON метаданных блока; None-поля не включаются."""
    payload: dict = {
        "id": meta["id"],
        "kind": meta["kind"],
        "tags": meta["tags"],
        "pinned": meta["pinned"],
        "priority": meta["priority"],
    }
    for key in ("expires_at", "review_after", "valid_from"):
        value = meta[key]
        if value is not None:
            payload[key] = value
    text, _data = _dumps_canonical(payload, sort_keys=False, where="метаданные блока")
    return text


def render_markdown(frontmatter: dict, blocks: list[dict]) -> str:
    """Канонически сериализовать frontmatter и блоки в Markdown MemFS.

    Frontmatter обязан содержать допустимый ``kind``; отсутствующие
    необязательные поля (включая ``schema``) дополняются значениями по
    умолчанию.  У каждого блока обязателен ``id`` вида ``b[0-9a-f]{8}`` и
    непустой текст.  Текст блока нормализуется (CR/CRLF → LF, обрезка пустых
    строк по краям).  Результат удовлетворяет
    ``parse_markdown(render_markdown(fm, blocks)) == (полный fm, канонические
    blocks)``.  Нарушение лимитов или типов — :class:`MemfsFormatError`.
    """
    fm = _normalize_frontmatter(
        frontmatter,
        default_kind=None,
        require_kind=True,
        allow_tuple_tags=True,
    )
    if not isinstance(blocks, (list, tuple)):
        raise MemfsFormatError("blocks: ожидается список блоков")
    if len(blocks) > MAX_BLOCKS:
        raise MemfsFormatError(f"в документе больше {MAX_BLOCKS} блоков")

    fm_json, fm_bytes = _dumps_canonical(fm, sort_keys=True, where="frontmatter")
    if len(fm_bytes) > MAX_FRONTMATTER_BYTES:
        raise MemfsFormatError(
            f"frontmatter больше {MAX_FRONTMATTER_BYTES} байт UTF-8")

    rendered: list[str] = []
    for position, raw_block in enumerate(blocks):
        where = f"блок {position + 1}"
        if not isinstance(raw_block, dict):
            raise MemfsFormatError(f"{where}: ожидается словарь")
        _unknown_keys(raw_block, _BLOCK_INPUT_KEYS, where)
        if "id" not in raw_block or raw_block["id"] is None:
            raise MemfsFormatError(f"{where}.id: обязательное поле")
        if "text" not in raw_block:
            raise MemfsFormatError(f"{where}.text: обязательное поле")
        meta_raw = {key: value for key, value in raw_block.items() if key != "text"}
        meta = _normalize_block_meta(
            meta_raw,
            require_id=True,
            allow_tuple_tags=True,
            where=where,
        )
        text = _normalize_block_text(raw_block["text"], where)
        rendered.append(f"<!-- anamnesis:fact {_block_meta_json(meta)} -->\n{text}")

    if rendered:
        document = (
            f"---\n{fm_json}\n---\n\n"
            + "\n\n".join(rendered)
            + "\n"
        )
    else:
        document = f"---\n{fm_json}\n---\n"

    if len(_encode_utf8(document, "Markdown-документ")) > MAX_FILE_BYTES:
        raise MemfsFormatError(
            f"Markdown-документ больше {MAX_FILE_BYTES} байт UTF-8")
    return document


def canonicalize(
    content: str,
    default_kind: str = "fact",
    id_factory: Callable[[], str] | None = None,
) -> str:
    """Привести документ к каноническому виду.

    Разбирает ``content``, назначает отсутствующим ``id`` значения из
    ``id_factory`` (по одному вызову на блок в порядке текста) и рендерит
    результат.  Если у блока нет ``id``, а фабрика не задана, выбрасывается
    :class:`MemfsFormatError`; существующие ``id`` сохраняются.  Детерминизм
    зависит от детерминированности фабрики.
    """
    if id_factory is not None and not callable(id_factory):
        raise MemfsFormatError("id_factory: ожидается callable или None")
    frontmatter, blocks = parse_markdown(content, default_kind=default_kind)
    resolved: list[dict] = []
    for block in blocks:
        if block["id"] is None:
            if id_factory is None:
                raise MemfsFormatError(
                    "у блока нет id, а id_factory не задана")
            patched = dict(block)
            patched["id"] = id_factory()
            resolved.append(patched)
        else:
            resolved.append(block)
    return render_markdown(frontmatter, resolved)


def content_hash(text: str) -> str:
    """SHA-256 (hex) точных байтов UTF-8 строки, без нормализации переводов строк."""
    return hashlib.sha256(_encode_utf8(text, "текст для content_hash")).hexdigest()


# ---------------------------------------------------------------------------
# Детерминированные архивы
# ---------------------------------------------------------------------------


def _validated_files(files: Mapping[str, str]) -> list[tuple[str, bytes]]:
    """Проверить словарь файлов, вернуть отсортированные ``(path, utf8_bytes)``."""
    if not isinstance(files, dict):
        raise MemfsFormatError("files: ожидается словарь path -> content")
    items: list[tuple[str, bytes]] = []
    for path, content in files.items():
        validate_path(path)
        if not isinstance(content, str):
            raise MemfsFormatError(f"содержимое {path!r}: ожидается строка")
        items.append((path, _encode_utf8(content, f"содержимое {path!r}")))
    items.sort(key=lambda item: item[0].encode("utf-8"))
    return items


def _tar_bytes(members: list[tuple[str, bytes]]) -> bytes:
    """Собрать детерминированный tar (PAX): только файлы, mtime=0, 0644, uid/gid=0."""
    buffer = io.BytesIO()
    ordered = sorted(members, key=lambda item: item[0].encode("utf-8"))
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, data in ordered:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.type = tarfile.REGTYPE
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.pax_headers = {}
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _targz_bytes(members: list[tuple[str, bytes]]) -> bytes:
    """Собрать tar и сжать gzip с mtime=0 и пустым именем файла."""
    tar_data = _tar_bytes(members)
    buffer = io.BytesIO()
    with gzip.GzipFile(
        filename="",
        mode="wb",
        fileobj=buffer,
        mtime=0,
        compresslevel=9,
    ) as gz:
        gz.write(tar_data)
    return buffer.getvalue()


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    """Собрать детерминированный zip: date_time 1980-01-01, deflate level 9, mode 0644."""
    buffer = io.BytesIO()
    ordered = sorted(members, key=lambda item: item[0].encode("utf-8"))
    with zipfile.ZipFile(
        buffer,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for name, data in ordered:
            info = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix: external_attr трактуется как st_mode
            info.create_version = 20
            info.extract_version = 20
            info.external_attr = 0o100644 << 16
            info.internal_attr = 0
            info.extra = b""
            info.comment = b""
            archive.writestr(
                info,
                data,
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )
    return buffer.getvalue()


def tree_hash_for(files: dict[str, str]) -> str:
    """Хеш дерева файлов по формуле ``sha256(path\\0sha256(content)\\n)``.

    Файлы сортируются по байтам UTF-8 пути.  Для каждого файла в общий
    SHA-256 добавляются: путь в UTF-8, NUL, hex SHA-256 содержимого в UTF-8
    (нижний регистр) и LF.  Пути валидируются как пути MemFS; содержимое
    должно быть строкой UTF-8.  Ограничение размера файла здесь не
    проверяется — это делает Markdown-парсер/рендер.
    """
    digest = hashlib.sha256()
    for path, data in _validated_files(files):
        digest.update(path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(hashlib.sha256(data).hexdigest().encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def build_snapshot(files: dict[str, str], fmt: str) -> bytes:
    """Собрать детерминированный снимок файлов в ``tar``/``tar.gz``/``tgz``/``zip``.

    В архив попадают ровно переданные файлы (без синтеза дополнительных),
    отсортированные по пути.  Пути валидируются как пути MemFS
    (read-only и editable).  Для tar/tar.gz: uid=gid=0, uname=gname="",
    mode=0644, mtime=0; gzip не хранит имя и mtime.  Для zip: фиксированная
    date_time=(1980,1,1,0,0,0), ZIP_DEFLATED (level 9), режим 0644,
    create_system=3.  Одинаковый вход даёт побайтно одинаковый результат.
    """
    if not isinstance(fmt, str):
        raise MemfsFormatError("fmt: ожидается 'tar', 'tar.gz', 'tgz' или 'zip'")
    fmt = fmt.lower()
    if fmt not in ("tar", "tar.gz", "tgz", "zip"):
        raise MemfsFormatError(f"неизвестный формат архива: {fmt!r}")
    members = _validated_files(files)
    if fmt == "tar":
        return _tar_bytes(members)
    if fmt in ("tar.gz", "tgz"):
        return _targz_bytes(members)
    return _zip_bytes(members)


# ---------------------------------------------------------------------------
# Bare git-репозиторий в tar.gz на чистом Python
# ---------------------------------------------------------------------------


def _validated_git_docs(docs: object, where: str) -> list[tuple[str, bytes]]:
    """Проверить docs снимка для git-экспорта (пути MemFS, содержимое UTF-8)."""
    if not isinstance(docs, dict):
        raise MemfsFormatError(f"{where}.docs: ожидается словарь path -> content")
    items: list[tuple[str, bytes]] = []
    for path, content in docs.items():
        validate_path(path)
        if not isinstance(content, str):
            raise MemfsFormatError(f"{where}.docs[{path!r}]: ожидается строка")
        items.append((path, _encode_utf8(content, f"{where}.docs[{path!r}]")))
    items.sort(key=lambda item: item[0].encode("utf-8"))
    return items


def _docs_tree(items: list[tuple[str, bytes]]) -> dict:
    """Построить вложенное дерево каталогов из полных путей; конфликты запрещены."""
    root: dict = {}
    for path, data in items:
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            existing = node.get(part)
            if existing is None:
                child: dict = {}
                node[part] = child
                node = child
            elif isinstance(existing, dict):
                node = existing
            else:
                raise MemfsFormatError(
                    f"конфликт файла и каталога в пути {path!r}")
        leaf = parts[-1]
        if leaf in node:
            raise MemfsFormatError(f"конфликт файла и каталога в пути {path!r}")
        node[leaf] = data
    return root


def _git_raw_object(kind: bytes, data: bytes) -> bytes:
    """Сырой git-объект: ``<type> <size>\\0<data>``."""
    return kind + b" " + str(len(data)).encode("ascii") + b"\x00" + data


def _git_store(raw: bytes, objects: dict[str, bytes]) -> str:
    """Положить сырой объект в словарь ``sha -> zlib(level 9)`` и вернуть sha."""
    sha = hashlib.sha1(raw).hexdigest()
    if sha not in objects:
        objects[sha] = zlib.compress(raw, 9)
    return sha


def _git_tree_object(node: dict, objects: dict[str, bytes]) -> str:
    """Рекурсивно собрать git tree-объекты (сортировка git base_name_compare)."""
    def sort_key(name: str) -> bytes:
        suffix = b"/" if isinstance(node[name], dict) else b""
        return name.encode("utf-8") + suffix

    entries: list[bytes] = []
    for name in sorted(node, key=sort_key):
        value = node[name]
        name_bytes = name.encode("utf-8")
        if isinstance(value, dict):
            sha = _git_tree_object(value, objects)
            mode = b"40000"
        else:
            raw_blob = _git_raw_object(b"blob", value)
            sha = _git_store(raw_blob, objects)
            mode = b"100644"
        entries.append(
            mode + b" " + name_bytes + b"\x00" + bytes.fromhex(sha)
        )
    raw_tree = _git_raw_object(b"tree", b"".join(entries))
    return _git_store(raw_tree, objects)


def _git_timestamp(value: object, where: str) -> int:
    """Unix-время (целые секунды UTC) из ISO-строки; naive-время считается UTC."""
    if not isinstance(value, str) or value.strip() == "":
        raise MemfsFormatError(f"{where}.created_at: ожидается ISO-строка")
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            utc = parsed.replace(tzinfo=timezone.utc)
        else:
            utc = parsed.astimezone(timezone.utc)
        delta = utc - _EPOCH
    except (ValueError, TypeError, OverflowError) as exc:
        raise MemfsFormatError(
            f"{where}.created_at: некорректное ISO-время {value!r}") from exc
    # Отбрасываем микросекунды вниз (floor), а не к нулю.
    return delta.days * 86400 + delta.seconds


def _git_message_bytes(value: object, where: str) -> bytes:
    """Подготовить сообщение коммита: LF-normalize, одна завершающая LF, непустое."""
    if not isinstance(value, str):
        raise MemfsFormatError(f"{where}.message: ожидается строка")
    data = _encode_utf8(value, f"{where}.message")
    if b"\x00" in data:
        raise MemfsFormatError(f"{where}.message: NUL запрещён")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if normalized.strip() == "":
        raise MemfsFormatError(f"{where}.message: сообщение коммита не может быть пустым")
    return _encode_utf8(normalized, f"{where}.message")


def _safe_tenant_slug(tenant: str) -> str:
    """Безопасный ASCII-слаг тенанта для имени корневого каталога архива."""
    if not isinstance(tenant, str):
        raise MemfsFormatError("tenant: ожидается строка")
    raw = tenant.strip()
    if raw == "":
        raise MemfsFormatError("tenant не может быть пустым")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")
    if slug == "":
        slug = "tenant"
    slug = slug[:64].strip("-") or "tenant"
    return slug


def _synthetic_docs() -> dict[str, str]:
    """Документы единственного корневого коммита для пустой истории."""
    readme = (
        "# Anamnesis MemFS\n\n"
        "Markdown-репозиторий памяти Anamnesis.\n"
        f"Формат: `{SCHEMA}`.\n"
    )
    fmt_info = {
        "schema": SCHEMA,
        "limits": {
            "max_file_bytes": MAX_FILE_BYTES,
            "max_blocks": MAX_BLOCKS,
            "max_block_chars": MAX_BLOCK_CHARS,
            "max_frontmatter_bytes": MAX_FRONTMATTER_BYTES,
        },
    }
    format_json = json.dumps(
        fmt_info, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
    ) + "\n"
    return {"README.md": readme, ".anamnesis/format.json": format_json}


def build_git_bare_tar(tenant: str, snapshots: list[dict]) -> bytes:
    """Собрать историю снимков в bare git-репозиторий внутри tar.gz.

    ``snapshots`` идут от старых к новым; каждый снимок — словарь с
    ``message``, ``created_at`` (ISO; naive = UTC), ``source`` (необязательный
    для чтения, в commit не попадает) и ``docs`` (полный словарь
    ``path -> content`` на этот коммит).  Первый коммит без parent,
    последующие ссылаются на предыдущий; ``refs/heads/main`` указывает на
    последний.  Автор и коммиттер — ``Anamnesis <anamnesis@localhost>``,
    время коммита — целые секунды UTC из ``created_at``.

    Корень архива — ``anamnesis-<safe tenant>.git/``.  В нём лежат ``HEAD``,
    ``config``, ``refs/heads/main`` и loose-объекты ``objects/xx/yyyy...``
    (blob, рекурсивные tree, commit; zlib level 9, SHA-1).  mtime всех
    tar-членов равен 0, gzip mtime=0 и имя файла пустое.  git не
    запускается: архив полностью строится стандартной библиотекой.

    Если ``snapshots`` пуст, создаётся один корневой коммит с timestamp 0,
    сообщением ``Initial commit`` и документами ``README.md`` и
    ``.anamnesis/format.json``.  Для непустой истории функция кладёт ровно
    ``docs`` соответствующего снимка, ничего не добавляя и не удаляя.
    """
    root = f"anamnesis-{_safe_tenant_slug(tenant)}.git"
    if not isinstance(snapshots, (list, tuple)):
        raise MemfsFormatError("snapshots: ожидается список снимков")
    snap_items = list(snapshots)
    if not snap_items:
        snap_items = [{
            "message": "Initial commit",
            "created_at": "1970-01-01T00:00:00Z",
            "source": "system",
            "docs": _synthetic_docs(),
        }]

    objects: dict[str, bytes] = {}
    parent: str | None = None
    last_commit: str | None = None
    for position, snapshot in enumerate(snap_items):
        where = f"снимок {position + 1}"
        if not isinstance(snapshot, dict):
            raise MemfsFormatError(f"{where}: ожидается словарь")
        for required in ("message", "created_at", "docs"):
            if required not in snapshot:
                raise MemfsFormatError(f"{where}: отсутствует поле {required!r}")
        if "source" in snapshot:
            _ensure_field_str(snapshot["source"], f"{where}.source")
        timestamp = _git_timestamp(snapshot["created_at"], where)
        message_bytes = _git_message_bytes(snapshot["message"], where)
        docs_items = _validated_git_docs(snapshot["docs"], where)
        tree_node = _docs_tree(docs_items)
        tree_sha = _git_tree_object(tree_node, objects)

        header = f"tree {tree_sha}\n"
        if parent is not None:
            header += f"parent {parent}\n"
        identity = (
            f"Anamnesis <anamnesis@localhost> {timestamp} +0000\n"
        )
        header += f"author {identity}committer {identity}"
        raw_commit = _git_raw_object(
            b"commit",
            header.encode("ascii") + b"\n" + message_bytes + b"\n",
        )
        commit_sha = _git_store(raw_commit, objects)
        parent = commit_sha
        last_commit = commit_sha

    assert last_commit is not None
    members: list[tuple[str, bytes]] = [
        (f"{root}/HEAD", b"ref: refs/heads/main\n"),
        (f"{root}/config", _GIT_CONFIG),
        (f"{root}/refs/heads/main", (last_commit + "\n").encode("ascii")),
    ]
    for sha, compressed in objects.items():
        members.append((f"{root}/objects/{sha[:2]}/{sha[2:]}", compressed))
    return _targz_bytes(members)
