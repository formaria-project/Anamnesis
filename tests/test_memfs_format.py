"""Тесты формата MemFS: пути, Markdown, детерминированные архивы и git-экспорт."""
from __future__ import annotations

import gzip
import hashlib
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import memfs  # noqa: E402
from memfs import (  # noqa: E402
    KINDS,
    MAX_BLOCK_CHARS,
    MAX_BLOCKS,
    MAX_FILE_BYTES,
    MAX_FRONTMATTER_BYTES,
    SCHEMA,
    MemfsFormatError,
    build_git_bare_tar,
    build_snapshot,
    canonicalize,
    content_hash,
    decode_segment,
    encode_segment,
    encode_topic,
    is_readonly_path,
    kind_for_path,
    parse_markdown,
    path_to_topic,
    render_markdown,
    topic_for_doc,
    topic_to_path,
    tree_hash_for,
    validate_editable_path,
    validate_path,
)

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git не найден в PATH")


# ---------------------------------------------------------------------------
# Вспомогательные функции тестов
# ---------------------------------------------------------------------------


def full_frontmatter(**overrides) -> dict:
    """Полный frontmatter со всеми разрешёнными ключами."""
    fm = {
        "schema": SCHEMA,
        "title": "Заголовок",
        "kind": "topic",
        "tags": ["a", "b c"],
        "pinned": False,
        "priority": 0,
        "expires_at": None,
        "review_after": None,
        "valid_from": None,
    }
    fm.update(overrides)
    return fm


def make_block(block_id: str = "b00000001", text: str = "Текст", **overrides) -> dict:
    """Полный блок со всеми ключами."""
    block = {
        "id": block_id,
        "kind": "fact",
        "text": text,
        "tags": [],
        "pinned": False,
        "priority": 0,
        "expires_at": None,
        "review_after": None,
        "valid_from": None,
    }
    block.update(overrides)
    return block


def fm_doc(frontmatter_raw: str, body: str = "") -> str:
    """Склеить документ с указанным сырым JSON frontmatter."""
    return f"---\n{frontmatter_raw}\n---\n{body}"


def marker_doc(meta_raw: str, text: str = "Текст блока") -> str:
    """Документ без frontmatter с одним маркером."""
    return f"<!-- anamnesis:fact {meta_raw} -->\n{text}\n"


def parse_fm(fm: dict, default_kind: str = "topic"):
    """Разобрать документ только с frontmatter (без блоков)."""
    document = fm_doc(json.dumps(fm, ensure_ascii=False), "")
    return parse_markdown(document, default_kind=default_kind)


def git_run(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """Запустить git с UTF-8 выводом и без интерактивных запросов."""
    assert GIT is not None
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        [GIT, *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=check,
    )


def extract_targz(data: bytes, destination: Path) -> None:
    """Распаковать tar.gz в каталог с безопасным фильтром."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        archive.extractall(destination, filter="data")


# ---------------------------------------------------------------------------
# 1. Константы и кодирование сегментов
# ---------------------------------------------------------------------------


def test_constants_and_exception_type():
    assert SCHEMA == "anamnesis.memfs/v1"
    assert MAX_FILE_BYTES == 262144
    assert MAX_BLOCKS == 1000
    assert MAX_BLOCK_CHARS == 8000
    assert MAX_FRONTMATTER_BYTES == 8192
    assert KINDS == ("topic", "profile", "timeline")
    assert issubclass(MemfsFormatError, ValueError)
    with pytest.raises(ValueError):
        raise MemfsFormatError("проверка")
    for name in (
        "SCHEMA", "MAX_FILE_BYTES", "MAX_BLOCKS", "MAX_BLOCK_CHARS",
        "MAX_FRONTMATTER_BYTES", "KINDS", "MemfsFormatError",
    ):
        assert hasattr(memfs, name)


def test_encode_segment_safe_and_percent_encoding():
    for safe in ("a", "abc-123_x", "0", "a" * 80, "a_b-c"):
        assert encode_segment(safe) == safe

    assert encode_segment("hello world") == (
        "%68%65%6C%6C%6F%20%77%6F%72%6C%64"
    )
    assert encode_segment("A") == "%41"
    assert encode_segment("~") == "%7E"
    assert encode_segment("a.b") == "%61%2E%62"
    assert encode_segment("100%") == "%31%30%30%25"
    encoded = encode_segment("Привет")
    assert encoded == "".join(f"%{byte:02X}" for byte in "Привет".encode("utf-8"))
    assert encoded.upper() == encoded
    assert "%D0%9F" in encoded  # заглавная hex-запись
    assert len(encode_segment("😀")) == 12
    # Небезопасный сегмент кодируется ЦЕЛИКОМ, поэтому 26 пробелов дают
    # 78 символов, а 27 — уже 81.
    assert encode_segment(" " * 26) == "%20" * 26
    assert len(encode_segment(" " * 26)) == 78

    for bad in ("", ".", "..", "a/b", "/", "a\\b", "\\", "a\x00b", None, 5, b"abc"):
        with pytest.raises(MemfsFormatError):
            encode_segment(bad)  # type: ignore[arg-type]

    for too_long in ("a" * 81, "a" * 78 + " ", " " * 27, "П" * 14):
        with pytest.raises(MemfsFormatError):
            encode_segment(too_long)

    with pytest.raises(MemfsFormatError):
        encode_segment("\ud800")


def test_decode_segment_roundtrip_and_errors():
    texts = [
        "hello world", "Привет", "A", "~", "100%", ".hidden", "a.b",
        "a b", "😀", "%41", "кофе & чай",
    ]
    for text in texts:
        encoded = encode_segment(text)
        assert decode_segment(encoded) == text
        assert decode_segment(encode_segment(text)) == text

    # Декодер понимает и неканонические (для validate_path) формы.
    assert decode_segment("hello%20world") == "hello world"
    assert decode_segment("a%20b") == "a b"
    assert decode_segment("%d0%9f") == "П"
    assert decode_segment("%2Ehidden") == ".hidden"
    assert decode_segment("a%2Eb") == "a.b"
    assert decode_segment("%25") == "%"

    invalid = [
        "", ".", "..", "%", "%2", "%GG", "%2G", "%FF", "%C0%AF",
        "%2F", "%2f", "%5C", "%00", "%2E", "%2E%2E", "%252F",
        "A", "~", "a b", "п", "a.b", "a/b", "a\\b", "a\x00b",
        "%41" + "a" * 78, "a" * 81, None, 5,
    ]
    for bad in invalid:
        with pytest.raises(MemfsFormatError):
            decode_segment(bad)  # type: ignore[arg-type]

    assert decode_segment("a" * 80) == "a" * 80


def test_topic_encoding_paths_and_limits():
    assert encode_topic("infra/power") == "infra/power"
    assert encode_topic("My Topic") == "%4D%79%20%54%6F%70%69%63"
    assert encode_topic("a.b/c_d") == "%61%2E%62/c_d"
    assert encode_topic("Привет/мир") == (
        encode_segment("Привет") + "/" + encode_segment("мир")
    )
    assert topic_to_path("infra/power") == "topics/infra/power.md"
    assert topic_to_path("My Topic") == (
        "topics/%4D%79%20%54%6F%70%69%63.md"
    )
    assert topic_to_path("a.b") == "topics/%61%2E%62.md"

    topics = [
        "infra", "infra/power", "My Topic", "Кофе & чай/Утро",
        "a.b/c_d", "100%/x~y", ".hidden/два", "😀/emoji",
    ]
    for topic in topics:
        path = topic_to_path(topic)
        assert path.startswith("topics/") and path.endswith(".md")
        assert validate_path(path) == path
        assert validate_editable_path(path) == path
        assert kind_for_path(path) == "topic"
        assert is_readonly_path(path) is False
        assert path_to_topic(path) == topic
        assert topic_for_doc(path) == topic
        assert path_to_topic(topic_to_path(topic)) == topic

    for bad in ("", "/", "a/", "/a", "a//b", "/a/b", ".", "..", "a/../b",
                "a/./b", "a\\b", "a\x00b", None, 5):
        with pytest.raises(MemfsFormatError):
            topic_to_path(bad)  # type: ignore[arg-type]
        with pytest.raises(MemfsFormatError):
            encode_topic(bad)  # type: ignore[arg-type]

    # Финальный сегмент включает .md, поэтому stem ограничен 77 символами.
    assert topic_to_path("a" * 77).endswith("a" * 77 + ".md")
    with pytest.raises(MemfsFormatError):
        topic_to_path("a" * 78)
    with pytest.raises(MemfsFormatError):
        encode_topic("a" * 81)

    # Три сегмента по 60 символов помещаются в 240; четыре — уже нет.
    assert validate_path(topic_to_path("/".join(["a" * 60] * 3)))
    with pytest.raises(MemfsFormatError):
        topic_to_path("/".join(["a" * 60] * 4))

    for non_topic in ("README.md", "profile.md", "profile/x.md", "timeline/x.md",
                      "topics", "topics/a.txt", "topics/../a.md", "../topics/a.md"):
        with pytest.raises(MemfsFormatError):
            path_to_topic(non_topic)


def test_segment_boundaries_and_percent_roundtrip():
    for text in ("%41", "100%25", "%", "%%", "пробел и 100%", "A" * 20):
        assert decode_segment(encode_segment(text)) == text
    # Повторное декодирование не происходит: литерал %41 остаётся текстом.
    encoded = encode_segment("%41")
    assert encoded == "%25%34%31"
    assert decode_segment(encoded) == "%41"
    assert topic_to_path("100%25") == "topics/%31%30%30%25%32%35.md"
    assert path_to_topic(topic_to_path("100%25")) == "100%25"

    assert validate_path("inbox/" + "a" * 80) == "inbox/" + "a" * 80
    with pytest.raises(MemfsFormatError):
        validate_path("inbox/" + "a" * 81)
    assert validate_path("profile/" + "a" * 77 + ".md")
    with pytest.raises(MemfsFormatError):
        validate_path("profile/" + "a" * 78 + ".md")

    with pytest.raises(MemfsFormatError):
        validate_path("topics/" + "a" * 79 + ".md")  # сегмент 82 > 80
    with pytest.raises(MemfsFormatError):
        validate_path("topics/" + "a" * 78 + ".md")
    assert validate_path("topics/" + "a" * 77 + ".md")


# ---------------------------------------------------------------------------
# 2. Зоны путей, kind и topic_for_doc
# ---------------------------------------------------------------------------


def test_validate_path_zones_kinds_and_nesting():
    readonly_paths = [
        "README.md", "index.md", "timeline.md",
        "inbox/msg.md", "inbox/2026/01-02.md", "inbox/.keep",
        "inbox/" + encode_segment("hello world") + ".md",
        "sources/example.com/page.html", "sources/a/b/c.json",
        "sources/" + encode_segment("пример") + ".md",
        "streams/events.jsonl", "streams/.meta",
        ".anamnesis/format.json", ".anamnesis/meta/v1.json",
        ".anamnesis/" + encode_segment("отчёт 1") + ".json",
    ]
    for path in readonly_paths:
        assert validate_path(path) == path
        assert validate_path(path, allow_readonly=True) == path
        assert is_readonly_path(path) is True
        with pytest.raises(MemfsFormatError):
            validate_editable_path(path)
        with pytest.raises(MemfsFormatError):
            validate_path(path, allow_readonly=False)
        with pytest.raises(MemfsFormatError):
            kind_for_path(path)
        with pytest.raises(MemfsFormatError):
            topic_for_doc(path)

    editable = [
        ("profile.md", "profile", "profile"),
        ("profile/prefs.md", "profile", "profile/prefs"),
        ("profile/team/roles.md", "profile", "profile/team/roles"),
        ("profile/" + encode_segment("Мой профиль") + ".md", "profile",
         "profile/Мой профиль"),
        ("topics/infra/power.md", "topic", "infra/power"),
        ("topics/" + encode_segment("a b") + ".md", "topic", "a b"),
        ("topics/" + encode_segment("инфра") + "/" + encode_segment("сеть") + ".md",
         "topic", "инфра/сеть"),
        ("timeline/2026-12-25.md", "timeline", "timeline/2026-12-25"),
        ("timeline/2026/q1/release.md", "timeline", "timeline/2026/q1/release"),
        ("timeline/" + encode_segment("релиз 1") + ".md", "timeline",
         "timeline/релиз 1"),
    ]
    for path, expected_kind, expected_topic in editable:
        assert validate_path(path) == path
        assert validate_editable_path(path) == path
        assert is_readonly_path(path) is False
        assert kind_for_path(path) == expected_kind
        assert topic_for_doc(path) == expected_topic
        assert topic_for_doc(path, {"kind": "profile", "topic": "ignored"}) == expected_topic
        if expected_kind == "topic":
            assert path_to_topic(path) == expected_topic

    invalid_paths = [
        "", "/README.md", "README.md/", "inbox//a.md", "inbox/../x",
        "inbox/./x", "..", ".", "inbox/.", "inbox/..", "inbox/a\\b", "inbox/a\x00b",
        "foo.md", "unknown/x.md", "foo", "profile", "profile/",
        "profile/notes.txt", "profile/.md", "profile//x.md", "profile/./x.md",
        "profile/%70refs.md", "profile/prefs%2Emd.md", "profile/a.md/b.md",
        "topics", "topics/", "topics/foo", "topics/foo.txt",
        "topics/foo%20bar.md", "topics/%66%6F%6F.md",
        "topics/foo.md/bar.md", "topics/foo.MD", "topics/foo/../x.md",
        "topics/foo//x.md", "topics/%2E%2E/x.md", "topics/п.md", "topics/%D0%9F.md ",
        "timeline", "timeline/x.txt", "README.MD",
        ".anamnesis", ".anamnesis/", ".anamnesis//x.json", "inbox", "inbox/",
        "sources/%2Fetc", "sources/%66%6F%6F.md", "streams/a..b", "streams/a.",
        "streams/.", "streams/..", "inbox/a b.md", "inbox/.%2E", "inbox/%2e%2e",
        "inbox/%2E%2E", "README.md/extra", "topics/foo/%2E%2E/x.md",
    ]
    for path in invalid_paths:
        with pytest.raises(MemfsFormatError, match="."):
            validate_path(path)
        with pytest.raises(MemfsFormatError):
            is_readonly_path(path)

    # Канонический unicode-сегмент с hex верхнего регистра допустим.
    assert path_to_topic("topics/%D0%9F.md") == "П"
    with pytest.raises(MemfsFormatError):
        path_to_topic("topics/%d0%9f.md")


def test_path_length_boundaries():
    stem_230 = "a" * 80 + "/" + "b" * 80 + "/" + "c" * 68
    path_240 = "topics/" + stem_230 + ".md"
    assert len(path_240) == 240
    assert validate_path(path_240) == path_240

    path_241 = "topics/" + "a" * 80 + "/" + "b" * 80 + "/" + "c" * 69 + ".md"
    assert len(path_241) == 241
    with pytest.raises(MemfsFormatError):
        validate_path(path_241)
    with pytest.raises(MemfsFormatError):
        validate_path("inbox/" + "x" * 234)


# ---------------------------------------------------------------------------
# 3. Markdown: разбор, рендер, канонизация
# ---------------------------------------------------------------------------


def test_parse_empty_document_defaults():
    fm, blocks = parse_markdown("")
    assert blocks == []
    assert fm == {
        "schema": SCHEMA,
        "title": "",
        "kind": "topic",
        "tags": [],
        "pinned": False,
        "priority": 0,
        "expires_at": None,
        "review_after": None,
        "valid_from": None,
    }
    assert parse_markdown("\n\n   \n\t\n") == (fm, [])
    assert parse_markdown("", default_kind="profile")[0]["kind"] == "profile"
    assert parse_markdown("", default_kind="timeline")[0]["kind"] == "timeline"
    # "fact" — вид блока, не документа; недопустимый default_kind
    # трактуется как незаданный.
    assert parse_markdown("", default_kind="fact")[0]["kind"] == "topic"
    assert parse_markdown("", default_kind="bogus")[0]["kind"] == "topic"
    assert parse_markdown("", default_kind=None)[0]["kind"] == "topic"  # type: ignore[arg-type]

    doc = fm_doc(json.dumps({"kind": "timeline", "title": "Т"}, ensure_ascii=False))
    fm2, blocks2 = parse_markdown(doc, default_kind="profile")
    assert fm2["kind"] == "timeline"
    assert fm2["title"] == "Т"
    assert fm2["tags"] == [] and fm2["pinned"] is False
    assert fm2["priority"] == 0 and fm2["expires_at"] is None
    assert blocks2 == []
    json.dumps(fm2, ensure_ascii=False)


def test_parse_minimal_document_without_frontmatter():
    doc = "\n<!-- anamnesis:fact {} -->\n  Первая строка  \n\nвторая\n\n"
    fm, blocks = parse_markdown(doc, default_kind="profile")
    assert fm["kind"] == "profile"
    assert fm["schema"] == SCHEMA
    assert fm["title"] == "" and fm["tags"] == []
    assert len(blocks) == 1
    assert blocks[0] == {
        "id": None,
        "kind": "fact",
        "text": "  Первая строка  \n\nвторая",
        "tags": [],
        "pinned": False,
        "priority": 0,
        "expires_at": None,
        "review_after": None,
        "valid_from": None,
    }
    # Виды блока и документа независимы.
    doc2 = marker_doc('{"id":"bdeadbeef","kind":"decision"}', "текст")
    fm2, blocks2 = parse_markdown(doc2, default_kind="timeline")
    assert fm2["kind"] == "timeline"
    assert blocks2[0]["kind"] == "decision"
    assert blocks2[0]["id"] == "bdeadbeef"


def test_render_parse_roundtrip_full():
    fm = full_frontmatter(
        title="Заметки о кофе",
        kind="topic",
        tags=["напитки", "b c"],
        pinned=True,
        priority=1.5,
        expires_at="2027-01-01T00:00:00Z",
        review_after=None,
        valid_from="2026-01-01",
    )
    blocks = [
        make_block("b00000001", "Простой текст", tags=["a", "b c"]),
        make_block(
            "b00000002",
            "Первая строка\n\n  вторая строка\n\tтретья",
            kind="decision",
            pinned=True,
            priority=-2.5,
            tags=[],
            expires_at="2027-01-01",
            review_after="2026-06-01",
            valid_from="2026-01-01",
        ),
        make_block(
            "b00000003",
            "Третий блок",
            kind="k" * 32,
            tags=["тег", "😀"],
            priority=7,
        ),
    ]

    document = render_markdown(fm, blocks)
    assert document == render_markdown(dict(fm), [dict(block) for block in blocks])
    assert document.startswith("---\n{")
    assert document.endswith("\n")
    assert "\r" not in document
    assert "\\u0417" not in document  # ensure_ascii=False
    assert "Заметки о кофе" in document
    assert document.count("<!-- anamnesis:fact ") == 3
    # Один \n\n после frontmatter и два разделителя между тремя блоками.
    assert document.count("\n\n<!-- anamnesis:fact ") == 3
    assert document.split("\n")[0] == "---"
    assert document.split("\n")[2] == "---"
    assert document.split("\n")[3] == ""
    # Frontmatter канонический: отсортированные ключи, компактный JSON.
    fm_line = document.split("\n")[1]
    parsed_fm_line = json.loads(fm_line)
    assert list(parsed_fm_line) == sorted(full_frontmatter().keys())
    assert fm_line == json.dumps(
        full_frontmatter(
            title="Заметки о кофе", tags=["напитки", "b c"], pinned=True,
            priority=1.5, expires_at="2027-01-01T00:00:00Z",
            valid_from="2026-01-01",
        ),
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    # В метаданных первого блока нет None-полей, во втором — есть.
    marker_lines = [line for line in document.split("\n")
                    if line.startswith("<!-- anamnesis:fact ")]
    first_meta = json.loads(marker_lines[0][len("<!-- anamnesis:fact "):-len(" -->")])
    second_meta = json.loads(marker_lines[1][len("<!-- anamnesis:fact "):-len(" -->")])
    third_meta = json.loads(marker_lines[2][len("<!-- anamnesis:fact "):-len(" -->")])
    assert list(first_meta) == ["id", "kind", "tags", "pinned", "priority"]
    assert list(second_meta) == [
        "id", "kind", "tags", "pinned", "priority",
        "expires_at", "review_after", "valid_from",
    ]
    assert set(third_meta) == {"id", "kind", "tags", "pinned", "priority"}

    parsed_fm, parsed_blocks = parse_markdown(document, default_kind="profile")
    assert parsed_fm == fm
    assert parsed_blocks == blocks
    assert parse_markdown(render_markdown(parsed_fm, parsed_blocks)) == (fm, blocks)
    assert parsed_blocks[0]["text"] == "Простой текст"
    assert parsed_blocks[1]["text"] == (
        "Первая строка\n\n  вторая строка\n\tтретья"
    )


def test_render_defaults_empty_blocks_and_text_normalization():
    minimal = render_markdown({"kind": "timeline"}, [])
    expected_fm = full_frontmatter(kind="timeline", title="", tags=[], priority=0)
    assert minimal == (
        "---\n"
        + json.dumps(expected_fm, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n---\n"
    )
    assert parse_markdown(minimal) == (expected_fm, [])
    assert parse_markdown(render_markdown(expected_fm, [])) == (expected_fm, [])

    # Теги-кортежи допустимы на входе рендера, на выходе — список.
    block = make_block(tags=("x", "y"), text="\r\n  привет  \r\n\r\n")
    document = render_markdown({"kind": "topic", "tags": ("a", "b")}, [block])
    fm, blocks = parse_markdown(document)
    assert fm["tags"] == ["a", "b"]
    assert blocks[0]["text"] == "  привет  "
    assert blocks[0]["tags"] == ["x", "y"]

    # Блоки с необязательными None-полями не пишут их в JSON.
    doc2 = render_markdown(full_frontmatter(), [make_block("b12345678", "один")])
    line = [ln for ln in doc2.split("\n") if ln.startswith("<!-- anamnesis:fact ")][0]
    meta = json.loads(line[len("<!-- anamnesis:fact "):-len(" -->")])
    assert "expires_at" not in meta and "review_after" not in meta
    assert "valid_from" not in meta

    # Пустой документ без frontmatter не пишется, но парсится.
    fm_empty, blocks_empty = parse_markdown("   \n")
    assert blocks_empty == [] and fm_empty["kind"] == "topic"


def test_parse_handwritten_variants_crlf_and_adjacent_blocks():
    first_meta = (
        '{"id":"bdeadbeef","kind":"decision","tags":["x"],'
        '"pinned":true,"priority":2}'
    )
    raw = (
        "---\r\n"
        "{\r\n"
        '  "kind": "topic",\r\n'
        '  "title": "T",\r\n'
        '  "schema": "anamnesis.memfs/v1"\r\n'
        "}\r\n"
        "---\r\n"
        "\r\n"
        f"<!-- anamnesis:fact {first_meta} -->\r\n"
        "первая строка\r\n"
        "вторая строка\r\n"
        "\r\n"
        "   <!-- anamnesis:fact {} -->   \r\n"
        "\r\n"
        "второй блок\r\n"
        "\r\n"
    )
    fm, blocks = parse_markdown(raw, default_kind="profile")
    assert fm == full_frontmatter(kind="topic", title="T", tags=[], priority=0)
    assert len(blocks) == 2
    assert blocks[0]["id"] == "bdeadbeef"
    assert blocks[0]["kind"] == "decision"
    assert blocks[0]["tags"] == ["x"]
    assert blocks[0]["pinned"] is True
    assert blocks[0]["priority"] == 2
    assert blocks[0]["text"] == "первая строка\nвторая строка"
    assert blocks[1]["id"] is None
    assert blocks[1]["text"] == "второй блок"

    # Соседние блоки без пустой строки; маркер сразу после закрытия frontmatter.
    adjacent = (
        "---\n"
        '{"kind":"topic"}\n'
        "---\n"
        '<!-- anamnesis:fact{"id":"b00000000"} -->\n'
        "один\n"
        "<!-- anamnesis:fact { \"tags\" : [\"a\"] } -->\n"
        "два"
    )
    fm2, blocks2 = parse_markdown(adjacent)
    assert fm2["kind"] == "topic"
    assert [b["text"] for b in blocks2] == ["один", "два"]
    assert blocks2[0]["id"] == "b00000000"
    assert blocks2[1]["tags"] == ["a"]

    # Фигурные скобки и переводы строк внутри JSON-строки маркера.
    tricky = (
        '<!-- anamnesis:fact {"id":"b00000001","tags":["a\\n-->b","{x}"]} -->\n'
        "текст\n"
    )
    _fm3, blocks3 = parse_markdown(tricky)
    assert blocks3[0]["tags"] == ["a\n-->b", "{x}"]

    # Строка, похожая на маркер, но не заканчивающаяся -->, — обычный текст.
    text_like = (
        "<!-- anamnesis:fact {} -->\n"
        "<!-- anamnesis:fact без закрытия\n"
        "и ещё строка\n"
    )
    _fm4, blocks4 = parse_markdown(text_like)
    assert blocks4[0]["text"] == (
        "<!-- anamnesis:fact без закрытия\nи ещё строка"
    )

    with pytest.raises(MemfsFormatError):
        parse_markdown("---\n")
    with pytest.raises(MemfsFormatError):
        parse_markdown("---\n{\"kind\":\"topic\"}\n")


@pytest.mark.parametrize(
    "document",
    [
        "текст до блока\n<!-- anamnesis:fact {} -->\nтело\n",
        "<!-- anamnesis:fact {} -->\nтело\n<!-- anamnesis:fact {} -->\n",
        "<!-- anamnesis:fact {} -->\n<!-- anamnesis:fact {} -->\nтело\n",
        "<!-- anamnesis:fact {} -->\n   \n\n",
        "<!-- anamnesis:fact {} -->\n",
        "---\n{\"kind\":\"topic\"}\n---\nмусор\n<!-- anamnesis:fact {} -->\nтело\n",
        "---\n\n---\n",
        "---\n[]\n---\n",
        "---\n\"строка\"\n---\n",
        "<!-- anamnesis:fact [] -->\nтело\n",
        "<!-- anamnesis:fact null -->\nтело\n",
        "<!-- anamnesis:fact 5 -->\nтело\n",
        "<!-- anamnesis:fact {bad} -->\nтело\n",
        "<!-- anamnesis:fact {\"id\":} -->\nтело\n",
        "<!-- anamnesis:fact -->\nтело\n",
        "<!-- anamnesis:fact {} -->\nтело\n<!-- anamnesis:fact {bad} -->\nещё\n",
        "<!-- обычный комментарий -->\n<!-- anamnesis:fact {} -->\nтело\n",
    ],
)
def test_parse_structure_errors(document):
    with pytest.raises(MemfsFormatError):
        parse_markdown(document)


@pytest.mark.parametrize(
    "fm_json",
    [
        '{"kind":"topic","extra":1}',
        '{"kind":"topic","schema":"anamnesis.memfs/v2"}',
        '{"kind":"topic","schema":null}',
        '{"kind":"fact"}',
        '{"kind":"other"}',
        '{"kind":5}',
        '{"kind":null}',
        '{"title":5}',
        '{"title":"' + "x" * 301 + '"}',
        '{"kind":"topic","tags":"a"}',
        '{"kind":"topic","tags":{"a":1}}',
        '{"kind":"topic","tags":[1]}',
        '{"kind":"topic","tags":[["a"]]}',
        '{"kind":"topic","tags":null}',
        '{"kind":"topic","pinned":1}',
        '{"kind":"topic","pinned":"true"}',
        '{"kind":"topic","pinned":null}',
        '{"kind":"topic","priority":true}',
        '{"kind":"topic","priority":"1"}',
        '{"kind":"topic","priority":null}',
        '{"kind":"topic","priority":NaN}',
        '{"kind":"topic","priority":Infinity}',
        '{"kind":"topic","priority":-Infinity}',
        '{"kind":"topic","expires_at":5}',
        '{"kind":"topic","review_after":[]}',
        '{"kind":"topic","valid_from":{}}',
        '{"kind":"topic","kind":"profile"}',
        '{"kind":"topic"} trailing',
        '{"kind":"topic","priority":1e999}',
        '{"kind":"topic",}',
        '{"kind":"topic","title":"\\ud800"}',
    ],
)
def test_frontmatter_validation_errors(fm_json):
    with pytest.raises(MemfsFormatError):
        parse_markdown(fm_doc(fm_json))


def test_frontmatter_validation_boundaries_and_valid_fields():
    fm = full_frontmatter(
        title="x" * 300,
        tags=["", "тег", "a b"],
        pinned=False,
        priority=2.25,
        expires_at=None,
        review_after="2030-01-01",
        valid_from="",
    )
    parsed, blocks = parse_fm(fm)
    assert parsed == fm and blocks == []
    assert parse_fm(full_frontmatter(priority=5))[0]["priority"] == 5
    assert parse_fm(full_frontmatter(priority=5.0))[0]["priority"] == 5.0

    # Отсутствие schema заполняется SCHEMA; schema=SCHEMA допустим.
    raw = '{"kind":"profile"}'
    parsed2, _ = parse_markdown(fm_doc(raw))
    assert parsed2["schema"] == SCHEMA and parsed2["kind"] == "profile"

    # Пробелы/переводы строк в JSON не запрещены.
    pretty = '{\n  "kind" : "timeline",\n  "priority" : 1.5\n}'
    parsed3, _ = parse_markdown(fm_doc(pretty))
    assert parsed3["kind"] == "timeline" and parsed3["priority"] == 1.5


@pytest.mark.parametrize(
    "meta_json",
    [
        '{"foo":1}',
        '{"text":"лишнее"}',
        '{"id":"b0000000"}',
        '{"id":"b00000001x"}',
        '{"id":"B00000001"}',
        '{"id":"b0000000G"}',
        '{"id":"00000000"}',
        '{"id":5}',
        '{"id":null}',
        '{"id":""}',
        '{"kind":5}',
        '{"kind":""}',
        '{"kind":"   "}',
        '{"kind":"' + "k" * 33 + '"}',
        '{"kind":null}',
        '{"tags":"x"}',
        '{"tags":[1]}',
        '{"tags":{"a":1}}',
        '{"tags":null}',
        '{"pinned":1}',
        '{"pinned":"false"}',
        '{"pinned":null}',
        '{"priority":true}',
        '{"priority":false}',
        '{"priority":"1"}',
        '{"priority":[]}',
        '{"priority":null}',
        '{"priority":NaN}',
        '{"priority":Infinity}',
        '{"priority":-Infinity}',
        '{"expires_at":5}',
        '{"review_after":[]}',
        '{"valid_from":{}}',
        '{"kind":"a","kind":"b"}',
        '{"id":"b00000000","id":"b00000001"}',
        '{"kind":"a"} x',
        '{"kind":"a",}',
    ],
)
def test_block_metadata_validation_errors(meta_json):
    with pytest.raises(MemfsFormatError):
        parse_markdown(marker_doc(meta_json), default_kind="topic")


def test_block_metadata_valid_boundaries():
    meta = (
        '{"id":"b00000000","kind":"' + "k" * 32 + '","tags":["a",""],'
        '"pinned":true,"priority":-0.5,"expires_at":"x","review_after":null,'
        '"valid_from":"y"}'
    )
    fm, blocks = parse_markdown(marker_doc(meta), default_kind="profile")
    assert fm["kind"] == "profile"
    block = blocks[0]
    assert block["id"] == "b00000000"
    assert block["kind"] == "k" * 32
    assert block["tags"] == ["a", ""]
    assert block["pinned"] is True
    assert block["priority"] == -0.5
    assert block["expires_at"] == "x" and block["review_after"] is None
    assert block["valid_from"] == "y"


def test_parse_frontmatter_and_block_size_limits():
    # Frontmatter: ровно 8192 байта JSON допустимы, 8193 — уже нет.
    base = '{"kind":"topic","tags":[""]}'
    need = MAX_FRONTMATTER_BYTES - len(base.encode("utf-8"))
    exact = '{"kind":"topic","tags":["' + "x" * need + '"]}'
    assert len(exact.encode("utf-8")) == MAX_FRONTMATTER_BYTES
    fm, blocks = parse_markdown(fm_doc(exact))
    assert blocks == [] and fm["tags"] == ["x" * need]
    too_big = '{"kind":"topic","tags":["' + "x" * (need + 1) + '"]}'
    with pytest.raises(MemfsFormatError):
        parse_markdown(fm_doc(too_big))

    # Лимит считается по сырым байтам JSON, включая пробельные символы.
    sparse = '{"kind":"topic"}'
    sparse += " " * (MAX_FRONTMATTER_BYTES - len(sparse) + 1)
    with pytest.raises(MemfsFormatError):
        parse_markdown(fm_doc(sparse))

    # NUL в любом месте документа.
    with pytest.raises(MemfsFormatError):
        parse_markdown("текст\x00")
    with pytest.raises(MemfsFormatError):
        parse_markdown("<!-- anamnesis:fact {} -->\nтело\x00\n")
    with pytest.raises(MemfsFormatError):
        parse_markdown("---\n{\"kind\":\"topic\"}\x00\n---\n")

    # Суррогаты в Python-строке — не UTF-8.
    with pytest.raises(MemfsFormatError):
        parse_markdown("\ud800")
    with pytest.raises(MemfsFormatError):
        parse_markdown(fm_doc('{"kind":"topic","title":"x\ud800"}'))

    # Лимит байт файла: ровно 262144 пробельных байт — пустой документ,
    # на байт больше — ошибка.
    assert parse_markdown(" " * MAX_FILE_BYTES)[1] == []
    with pytest.raises(MemfsFormatError):
        parse_markdown(" " * (MAX_FILE_BYTES + 1))


def test_block_text_and_blocks_count_limits():
    exact = "x" * MAX_BLOCK_CHARS
    fm, blocks = parse_markdown(marker_doc("{}", exact))
    assert blocks[0]["text"] == exact

    padded = " \t\n\n" + exact + "\n \t\n"
    _fm, blocks = parse_markdown(marker_doc("{}", padded))
    assert blocks[0]["text"] == exact

    with pytest.raises(MemfsFormatError):
        parse_markdown(marker_doc("{}", "x" * (MAX_BLOCK_CHARS + 1)))

    # N блоков допустимо, N+1 — ошибка; текст каждого блока непуст.
    def make_many(count: int) -> str:
        return "".join(
            f"<!-- anamnesis:fact {{}} -->\nблок {i}\n" for i in range(count)
        )

    _fm, blocks = parse_markdown(make_many(MAX_BLOCKS), default_kind="topic")
    assert len(blocks) == MAX_BLOCKS
    with pytest.raises(MemfsFormatError):
        parse_markdown(make_many(MAX_BLOCKS + 1), default_kind="topic")


def test_render_size_limits():
    fm = full_frontmatter()
    # 8000 символов текста допустимы; 8001 — ошибка.
    big = make_block("b00000001", "x" * MAX_BLOCK_CHARS)
    document = render_markdown(fm, [big])
    assert parse_markdown(document)[1][0]["text"] == "x" * MAX_BLOCK_CHARS
    with pytest.raises(MemfsFormatError):
        render_markdown(fm, [make_block("b00000001", "x" * (MAX_BLOCK_CHARS + 1))])
    # Пустые края нормализуются и не считаются текстом.
    normalized = render_markdown(
        fm, [make_block("b00000001", "\n\n" + "x" * MAX_BLOCK_CHARS + "\n\n")]
    )
    assert parse_markdown(normalized)[1][0]["text"] == "x" * MAX_BLOCK_CHARS

    # Frontmatter > 8192 байт.
    with pytest.raises(MemfsFormatError):
        render_markdown(full_frontmatter(tags=["x" * 9000]), [])

    # 1000 блоков допустимы, 1001 — ошибка.
    def blocks(count: int) -> list[dict]:
        return [
            make_block(f"b{i:08x}", f"т{i}", kind="fact")
            for i in range(count)
        ]

    rendered = render_markdown(fm, blocks(MAX_BLOCKS))
    assert len(parse_markdown(rendered)[1]) == MAX_BLOCKS
    with pytest.raises(MemfsFormatError):
        render_markdown(fm, blocks(MAX_BLOCKS + 1))

    # Суммарный размер документа > 262144 байт при валидных по отдельности блоках.
    many_big = [
        make_block(f"b{i:08x}", "я" * MAX_BLOCK_CHARS) for i in range(20)
    ]
    with pytest.raises(MemfsFormatError):
        render_markdown(fm, many_big)


@pytest.mark.parametrize(
    "frontmatter",
    [
        {},
        {"kind": "fact"},
        {"kind": "bogus"},
        {"kind": 5},
        {"schema": "other", "kind": "topic"},
        {"kind": "topic", "extra": 1},
        {"kind": "topic", "title": 5},
        {"kind": "topic", "title": "x" * 301},
        {"kind": "topic", "title": "a\x00b"},
        {"kind": "topic", "tags": "x"},
        {"kind": "topic", "tags": [1]},
        {"kind": "topic", "tags": [["a"]]},
        {"kind": "topic", "pinned": 1},
        {"kind": "topic", "pinned": "true"},
        {"kind": "topic", "priority": True},
        {"kind": "topic", "priority": float("nan")},
        {"kind": "topic", "priority": float("inf")},
        {"kind": "topic", "priority": "1"},
        {"kind": "topic", "expires_at": 5},
        {"kind": "topic", "review_after": []},
        {"kind": "topic", "valid_from": {}},
        {"kind": "topic", "title": "\ud800"},
    ],
)
def test_render_frontmatter_errors(frontmatter):
    with pytest.raises(MemfsFormatError):
        render_markdown(frontmatter, [])


def test_render_frontmatter_not_dict_and_blocks_type_errors():
    with pytest.raises(MemfsFormatError):
        render_markdown([], [])
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, "not-a-list")
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [make_block(), "not-a-block"])
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [{"id": "b00000001"}])
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [{"text": "без id"}])
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [make_block(id=None)])  # type: ignore[arg-type]
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [make_block(text=5)])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_block",
    [
        {"id": "b00000001", "text": "x", "extra": 1},
        {"id": "b00000001", "text": ""},
        {"id": "b00000001", "text": " \n\t\n"},
        {"id": "b00000001", "text": "x\x00y"},
        {"id": "b00000001", "text": "a\n<!-- anamnesis:fact {} -->\nb"},
        {"id": "b00000001", "text": "a\n  <!-- anamnesis:fact {bad} -->  \nb"},
        {"id": "b00000001", "text": "a\n<!-- anamnesis:fact-->\nb"},
        {"id": "b00000001", "text": "x", "kind": 5},
        {"id": "b00000001", "text": "x", "kind": ""},
        {"id": "b00000001", "text": "x", "kind": "   "},
        {"id": "b00000001", "text": "x", "kind": "k" * 33},
        {"id": "b00000001", "text": "x", "tags": "x"},
        {"id": "b00000001", "text": "x", "tags": [1]},
        {"id": "b00000001", "text": "x", "pinned": 1},
        {"id": "b00000001", "text": "x", "priority": True},
        {"id": "b00000001", "text": "x", "priority": float("nan")},
        {"id": "b00000001", "text": "x", "priority": float("inf")},
        {"id": "b00000001", "text": "x", "priority": "1"},
        {"id": "b00000001", "text": "x", "expires_at": 5},
        {"id": "b00000001", "text": "x", "review_after": []},
        {"id": "b00000001", "text": "x", "valid_from": {}},
        {"id": "b00000001", "text": "\ud800"},
    ],
)
def test_render_block_errors(bad_block):
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [bad_block])


@pytest.mark.parametrize(
    "bad_id",
    ["b0000000", "b00000001x", "B00000001", "b0000000G", "b00000000 ", "b0000000\n",
     "", "00000000", None, 5],
)
def test_render_block_id_errors(bad_id):
    with pytest.raises(MemfsFormatError):
        render_markdown({"kind": "topic"}, [make_block(id=bad_id)])


def test_render_allows_non_marker_comment_lines_in_text():
    text = (
        "<!-- anamnesis:fact без закрытия\n"
        "вставка <!-- anamnesis:fact {} --> в строку\n"
        "<!-- обычный комментарий -->"
    )
    document = render_markdown({"kind": "topic"}, [make_block(text=text)])
    assert parse_markdown(document)[1][0]["text"] == text


def test_content_hash_exact_bytes():
    assert content_hash("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert content_hash("") == hashlib.sha256(b"").hexdigest()
    assert content_hash("Привет") == hashlib.sha256("Привет".encode("utf-8")).hexdigest()
    assert content_hash("a\r\nb") != content_hash("a\nb")
    for bad in (None, 5, b"abc", "\ud800"):
        with pytest.raises(MemfsFormatError):
            content_hash(bad)  # type: ignore[arg-type]


def test_canonicalize_assigns_ids_and_is_stable():
    fm = full_frontmatter(kind="profile", title="Профиль")
    # render не пропускает None-id, поэтому исходник с блоками без id
    # пишем вручную.
    source = (
        fm_doc(json.dumps(fm, ensure_ascii=False), "")
        + "\n"
        + '<!-- anamnesis:fact {"id":"b0000000a"} -->\nУже есть id\n\n'
        + '<!-- anamnesis:fact {"kind":"fact"} -->\nНужно назначить 1\n\n'
        + '<!-- anamnesis:fact {"id":"b0000000b"} -->\nВторой существующий\n\n'
        + '<!-- anamnesis:fact {} -->\nНужно назначить 2\n'
    )

    with pytest.raises(MemfsFormatError):
        canonicalize(source)

    calls: list[int] = []
    counter = itertools.count(1)

    def factory() -> str:
        n = next(counter)
        calls.append(n)
        return f"b{n:08x}"

    first = canonicalize(source, id_factory=factory)
    fm_out, blocks_out = parse_markdown(first)
    assert fm_out == fm
    assert [b["text"] for b in blocks_out] == [
        "Уже есть id", "Нужно назначить 1", "Второй существующий", "Нужно назначить 2",
    ]
    assert [b["id"] for b in blocks_out] == [
        "b0000000a", "b00000001", "b0000000b", "b00000002",
    ]
    assert calls == [1, 2]
    assert first == render_markdown(fm, blocks_out)
    # Свежая фабрика с тем же детерминированным счётчиком даёт тот же документ.
    counter2 = itertools.count(1)
    third = canonicalize(source, id_factory=lambda: f"b{next(counter2):08x}")
    assert third == first

    # Если все id уже есть, фабрика не вызывается.
    already = render_markdown(fm, [make_block("b0000000c", "один")])
    assert canonicalize(already, id_factory=lambda: pytest.fail("фабрика не должна вызываться")) == already

    # Без frontmatter и с дефолтным default_kind документ канонизируется как topic.
    bare = canonicalize(
        "<!-- anamnesis:fact {} -->\nтекст\n",
        id_factory=lambda: "b0000000d",
    )
    assert parse_markdown(bare)[0]["kind"] == "topic"
    assert parse_markdown(bare)[1][0]["id"] == "b0000000d"

    with pytest.raises(MemfsFormatError):
        canonicalize(source, id_factory=lambda: "плохой-id")
    with pytest.raises(MemfsFormatError):
        canonicalize(already, id_factory="not-callable")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 4. Хеш дерева и снимки tar/zip
# ---------------------------------------------------------------------------


def snapshot_files() -> dict[str, str]:
    """Набор валидных файлов разных зон для тестов экспорта."""
    return {
        "README.md": "# Память\n\nОписание.\n",
        "index.md": "# Index\n\n- topics/infra/power.md\n",
        "timeline.md": "# Timeline\n\n- 2026-12-25 — событие\n",
        ".anamnesis/format.json": '{"schema":"anamnesis.memfs/v1"}\n',
        ".anamnesis/manifest.json": '{"schema":"anamnesis.memfs/v1"}\n',
        "profile.md": "# Профиль\n\nЛюбит кофе.\n",
        "profile/prefs.md": "Предпочтения\n",
        "profile/team/roles.md": "Роли команды\n",
        "topics/infra/power.md": "Питание серверов\n",
        "topics/" + encode_topic("кофе/утро") + ".md": "Утренний кофе\n",
        "timeline/2026-12-25.md": "Событие дня\n",
        "inbox/2026-12-25.md": "Входящее сообщение\n",
        "sources/example.com/page.html": "<html>пример</html>\n",
        "streams/events.jsonl": '{"event":1}\n',
        "profile/empty.md": "",
    }


def test_tree_hash_for_formula_and_order():
    files = snapshot_files()
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.encode("utf-8")):
        digest.update(path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(hashlib.sha256(files[path].encode("utf-8")).hexdigest().encode("ascii"))
        digest.update(b"\n")

    assert tree_hash_for(files) == digest.hexdigest()
    assert tree_hash_for(dict(reversed(list(files.items())))) == digest.hexdigest()
    assert tree_hash_for({}) == hashlib.sha256(b"").hexdigest()

    changed = dict(files)
    changed["profile.md"] += "!"
    assert tree_hash_for(changed) != digest.hexdigest()
    renamed = dict(files)
    renamed["profile/renamed.md"] = renamed.pop("profile/prefs.md")
    assert tree_hash_for(renamed) != digest.hexdigest()

    # Порядок частей формулы: path\0 hexsha \n.
    one = {"profile.md": "Привет"}
    one_expected = hashlib.sha256(
        b"profile.md\x00"
        + hashlib.sha256("Привет".encode("utf-8")).hexdigest().encode("ascii")
        + b"\n"
    ).hexdigest()
    assert tree_hash_for(one) == one_expected

    with pytest.raises(MemfsFormatError):
        tree_hash_for({"../evil": "x"})
    with pytest.raises(MemfsFormatError):
        tree_hash_for({"unknown.txt": "x"})
    with pytest.raises(MemfsFormatError):
        tree_hash_for({"profile.md": b"bytes"})  # type: ignore[dict-item]
    with pytest.raises(MemfsFormatError):
        tree_hash_for({"profile.md": "\ud800"})
    with pytest.raises(MemfsFormatError):
        tree_hash_for([])  # type: ignore[arg-type]


def test_build_snapshot_tar_metadata_order_and_long_paths():
    files = snapshot_files()
    data = build_snapshot(files, "tar")
    assert data == build_snapshot(dict(reversed(list(files.items()))), "tar")
    assert data == build_snapshot(files, "TAR")

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        members = archive.getmembers()
        assert [m.name for m in members] == sorted(files)
        assert all(m.isfile() for m in members)
        for member in members:
            assert member.uid == 0 and member.gid == 0
            assert member.uname == "" and member.gname == ""
            assert member.mode == 0o644
            assert member.mtime == 0
            assert member.size == len(files[member.name].encode("utf-8"))
            payload = archive.extractfile(member).read()  # type: ignore[union-attr]
            assert payload == files[member.name].encode("utf-8")

    # Длинный путь >100 байт должен корректно упаковываться через PAX.
    long_path = "topics/" + "a" * 80 + "/" + "b" * 80 + "/" + "c" * 68 + ".md"
    assert len(long_path) == 240
    long_files = {"profile.md": "короткий", long_path: "длинный путь"}
    long_tar = build_snapshot(long_files, "tar")
    assert long_tar == build_snapshot(long_files, "tar")
    with tarfile.open(fileobj=io.BytesIO(long_tar), mode="r:") as archive:
        names = archive.getnames()
        assert names == sorted(long_files)
        for name in names:
            member = archive.getmember(name)
            assert member.mtime == 0 and member.uid == 0 and member.gid == 0
            assert archive.extractfile(member).read() == long_files[name].encode("utf-8")


def test_build_snapshot_gzip_formats_and_determinism():
    files = snapshot_files()
    tgz = build_snapshot(files, "tar.gz")
    assert tgz == build_snapshot(files, "tgz")
    assert tgz == build_snapshot(files, "tar.gz")
    assert tgz[:2] == b"\x1f\x8b"
    assert tgz[3] & 0x08 == 0  # FNAME не установлен
    assert tgz[4:8] == b"\x00\x00\x00\x00"  # gzip MTIME = 0

    tar_payload = gzip.decompress(tgz)
    with tarfile.open(fileobj=io.BytesIO(tar_payload), mode="r:") as archive:
        members = archive.getmembers()
        assert [m.name for m in members] == sorted(files)
        for member in members:
            assert member.mtime == 0 and member.uid == 0 and member.gid == 0
            assert member.mode == 0o644
            assert archive.extractfile(member).read() == files[member.name].encode("utf-8")

    with pytest.raises(MemfsFormatError):
        build_snapshot(files, "rar")
    with pytest.raises(MemfsFormatError):
        build_snapshot(files, 1)  # type: ignore[arg-type]


def test_build_snapshot_zip_metadata_order_and_determinism():
    files = snapshot_files()
    data = build_snapshot(files, "zip")
    assert data == build_snapshot(dict(reversed(list(files.items()))), "zip")
    assert data == build_snapshot(files, "zip")

    with zipfile.ZipFile(io.BytesIO(data), mode="r") as archive:
        assert archive.namelist() == sorted(files)
        assert archive.testzip() is None
        for info in archive.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert info.create_system == 3
            assert (info.external_attr >> 16) == 0o100644
            assert info.extra == b"" and info.comment == b""
            assert info.is_dir() is False
            assert archive.read(info) == files[info.filename].encode("utf-8")

    empty_zip = build_snapshot({}, "zip")
    assert empty_zip == build_snapshot({}, "zip")
    with zipfile.ZipFile(io.BytesIO(empty_zip)) as archive:
        assert archive.namelist() == []
    with tarfile.open(fileobj=io.BytesIO(build_snapshot({}, "tar")), mode="r:") as archive:
        assert archive.getmembers() == []
    with tarfile.open(
        fileobj=io.BytesIO(gzip.decompress(build_snapshot({}, "tgz"))), mode="r:"
    ) as archive:
        assert archive.getmembers() == []


def test_build_snapshot_rejects_invalid_inputs():
    for bad_files in (
        {"../evil.md": "x"},
        {"profile.md/../../evil": "x"},
        {"unknown.txt": "x"},
        {"profile.md": 5},
        {"profile.md": "\ud800"},
        [],
    ):
        with pytest.raises(MemfsFormatError):
            build_snapshot(bad_files, "tar")  # type: ignore[arg-type]
        with pytest.raises(MemfsFormatError):
            build_snapshot(bad_files, "zip")  # type: ignore[arg-type]


def test_archives_deterministic_across_processes():
    files = {
        "README.md": "readme\n",
        "profile.md": "profile\n",
        "topics/a/b.md": "topic\n",
        "profile/prefs.md": "prefs\n",
    }
    local_tar = build_snapshot(files, "tar")
    local_tgz = build_snapshot(files, "tgz")
    local_zip = build_snapshot(files, "zip")

    script = (
        "import sys; sys.path.insert(0, 'server'); import memfs\n"
        "files = {'README.md': 'readme\\n', 'profile.md': 'profile\\n', "
        "'topics/a/b.md': 'topic\\n', 'profile/prefs.md': 'prefs\\n'}\n"
        "print(memfs.build_snapshot(files, 'tar').hex())\n"
        "print(memfs.build_snapshot(files, 'tgz').hex())\n"
        "print(memfs.build_snapshot(files, 'zip').hex())\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    remote_tar, remote_tgz, remote_zip = [
        bytes.fromhex(line) for line in proc.stdout.strip().splitlines()
    ]
    assert remote_tar == local_tar
    assert remote_tgz == local_tgz
    assert remote_zip == local_zip


# ---------------------------------------------------------------------------
# 5. Git bare tar: чистая проверка объектов и интеграция с git
# ---------------------------------------------------------------------------


def git_snapshots() -> list[dict]:
    """Три хронологических снимка с полным набором документов на каждый."""
    base_docs = {
        "README.md": "# Acme memory\n",
        "profile.md": "Профиль v1\n",
        "profile/prefs.md": "Предпочтения v1\n",
        "topics/foo/x.md": "x v1\n",
        "topics/foo-bar.md": "foo-bar v1\n",
        "topics/foo0.md": "foo0 v1\n",
        "topics/" + encode_topic("кофе/утро") + ".md": "кофе v1\n",
        "timeline/2026-01-01.md": "событие v1\n",
    }
    second_docs = {
        "README.md": "# Acme memory v2\n",
        "profile.md": "Профиль v2\n",
        "topics/foo/x.md": "x v2\n",
        "topics/foo-bar.md": "foo-bar v2\n",
        "topics/foo0.md": "foo0 v2\n",
    }
    third_docs = {
        "profile.md": "Профиль v3\n",
        "topics/foo/x.md": "x v3\n",
        "profile/new.md": "новый файл\n",
    }
    return [
        {
            "message": "Первый коммит",
            "created_at": "2026-01-01T10:00:00+03:00",
            "source": "manual",
            "docs": base_docs,
        },
        {
            "message": "Второй коммит\n\nс телом сообщения",
            "created_at": "2026-01-02T12:00:00Z",
            "source": "sync",
            "docs": second_docs,
        },
        {
            "message": "Третий коммит",
            "created_at": "2026-01-03T12:00:00.750000",  # naive = UTC, дробная часть отбрасывается
            "source": "sync",
            "docs": third_docs,
        },
    ]


EXPECTED_TIMESTAMPS = [1767250800, 1767355200, 1767441600]


def _read_git_object(repo: Path, sha: str) -> tuple[bytes, bytes]:
    """Прочитать loose-объект и проверить его sha/header/size без git."""
    obj_path = repo / "objects" / sha[:2] / sha[2:]
    assert obj_path.is_file(), f"нет объекта {sha}"
    raw = zlib.decompress(obj_path.read_bytes())
    assert hashlib.sha1(raw).hexdigest() == sha
    header, payload = raw.split(b"\x00", 1)
    kind, size = header.split(b" ", 1)
    assert kind in (b"blob", b"tree", b"commit")
    assert int(size) == len(payload)
    return kind, payload


def _parse_tree_entries(payload: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """Разобрать payload tree на (mode, name, raw_sha)."""
    entries: list[tuple[bytes, bytes, bytes]] = []
    index = 0
    while index < len(payload):
        space = payload.index(b" ", index)
        mode = payload[index:space]
        nul = payload.index(b"\x00", space)
        name = payload[space + 1:nul]
        raw_sha = payload[nul + 1:nul + 21]
        assert len(raw_sha) == 20
        entries.append((mode, name, raw_sha))
        index = nul + 21
    return entries


def _tree_docs(repo: Path, tree_sha: str, prefix: str = "") -> dict[str, bytes]:
    """Рекурсивно восстановить docs из tree-объекта (независимо от git CLI)."""
    kind, payload = _read_git_object(repo, tree_sha)
    assert kind == b"tree"
    result: dict[str, bytes] = {}
    for mode, name, raw_sha in _parse_tree_entries(payload):
        sha = raw_sha.hex()
        path = prefix + name.decode("utf-8")
        if mode == b"40000":
            result.update(_tree_docs(repo, sha, path + "/"))
        else:
            assert mode == b"100644"
            blob_kind, blob = _read_git_object(repo, sha)
            assert blob_kind == b"blob"
            result[path] = blob
    return result


def _parse_commit(payload: bytes) -> dict:
    """Разобрать commit-объект, созданный build_git_bare_tar."""
    header_raw, message = payload.split(b"\n\n", 1)
    headers = header_raw.decode("ascii").split("\n")
    parsed: dict = {"parents": [], "message": message.decode("utf-8")}
    for line in headers:
        if line.startswith("tree "):
            parsed["tree"] = line[5:]
        elif line.startswith("parent "):
            parsed["parents"].append(line[7:])
        elif line.startswith("author "):
            parsed["author"] = line[7:]
        elif line.startswith("committer "):
            parsed["committer"] = line[10:]
    return parsed


def _commit_history(repo: Path) -> list[tuple[str, dict]]:
    """Вернуть коммиты от HEAD по цепочке parent (старые→новые)."""
    ref = (repo / "refs" / "heads" / "main").read_text(encoding="ascii").strip()
    chain: list[tuple[str, dict]] = []
    sha: str | None = ref
    while sha is not None:
        kind, payload = _read_git_object(repo, sha)
        assert kind == b"commit"
        commit = _parse_commit(payload)
        chain.append((sha, commit))
        assert len(commit["parents"]) <= 1
        sha = commit["parents"][0] if commit["parents"] else None
    chain.reverse()
    return chain


def test_git_tar_pure_python_structure_and_determinism(tmp_path):
    snapshots = git_snapshots()
    data = build_git_bare_tar("acme", snapshots)
    assert data == build_git_bare_tar("acme", snapshots)
    assert data[:2] == b"\x1f\x8b"
    assert data[3] & 0x08 == 0
    assert data[4:8] == b"\x00\x00\x00\x00"

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        infos = archive.getmembers()
        names = [info.name for info in infos]
        assert names == sorted(names)
        root = "anamnesis-acme.git"
        assert all(name.startswith(root + "/") for name in names)
        assert f"{root}/HEAD" in names
        assert f"{root}/config" in names
        assert f"{root}/refs/heads/main" in names
        assert any(n.startswith(f"{root}/objects/") for n in names)
        for info in infos:
            assert info.isfile()
            assert info.mtime == 0 and info.uid == 0 and info.gid == 0
            assert info.uname == "" and info.gname == ""
            assert info.mode == 0o644
        # Никаких лишних файлов вне сервисных и objects/.
        for name in names:
            rel = name[len(root) + 1:]
            assert (
                rel in ("HEAD", "config", "refs/heads/main")
                or (rel.startswith("objects/") and len(rel) == len("objects/aa/") + 38)
            ), rel
        archive.extractall(tmp_path, filter="data")

    repo = tmp_path / root
    assert (repo / "HEAD").read_bytes() == b"ref: refs/heads/main\n"
    assert (repo / "config").read_bytes() == (
        b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n"
    )
    # Проверяем, что каждый loose-объект корректен и достижим из ref.
    object_files = [p for p in (repo / "objects").glob("*/*") if p.is_file()]
    for path in object_files:
        sha = path.parent.name + path.name
        _read_git_object(repo, sha)

    history = _commit_history(repo)
    assert len(history) == 3
    assert (repo / "refs/heads/main").read_text(encoding="ascii") == history[-1][0] + "\n"
    assert [commit["message"] for _sha, commit in history] == [
        "Первый коммит\n", "Второй коммит\n\nс телом сообщения\n", "Третий коммит\n",
    ]
    for (sha, commit), snapshot, expected_ts in zip(history, snapshots, EXPECTED_TIMESTAMPS):
        assert commit["tree"] in [p.parent.name + p.name for p in object_files]
        identity = f"Anamnesis <anamnesis@localhost> {expected_ts} +0000"
        assert commit["author"] == identity
        assert commit["committer"] == identity
        docs = _tree_docs(repo, commit["tree"])
        expected_docs = {p: c.encode("utf-8") for p, c in snapshot["docs"].items()}
        assert docs == expected_docs
        assert "source" not in commit

    # Родительская цепочка: первый без parent, далее — предыдущий.
    assert history[0][1]["parents"] == []
    assert history[1][1]["parents"] == [history[0][0]]
    assert history[2][1]["parents"] == [history[1][0]]

    # Проверим сортировку записей tree для каталога topics первого коммита:
    # file "foo-bar.md" идёт раньше каталога "foo", а каталог "foo" — раньше "foo0.md".
    first_tree = history[0][1]["tree"]
    topics_sha = None
    for mode, name, raw_sha in _parse_tree_entries(_read_git_object(repo, first_tree)[1]):
        if mode == b"40000" and name == b"topics":
            topics_sha = raw_sha.hex()
    assert topics_sha is not None
    _kind, topics_payload = _read_git_object(repo, topics_sha)
    topic_names = [name for _mode, name, _sha in _parse_tree_entries(topics_payload)]
    assert topic_names.index(b"foo-bar.md") < topic_names.index(b"foo")
    assert topic_names.index(b"foo") < topic_names.index(b"foo0.md")


@needs_git
def test_git_tar_fsck_log_show_and_clone(tmp_path):
    snapshots = git_snapshots()
    data = build_git_bare_tar("acme", snapshots)
    extract_targz(data, tmp_path)
    repo = tmp_path / "anamnesis-acme.git"
    pure_history = _commit_history(repo)
    hashes = [sha for sha, _commit in pure_history]

    fsck = git_run("--git-dir", str(repo), "fsck", "--full", "--strict")
    assert fsck.returncode == 0
    assert fsck.stderr.strip() == ""

    log = git_run(
        "--git-dir", str(repo), "log", "--reverse", "--topo-order",
        "--format=%H%x09%at%x09%an%x09%ae%x09%cn%x09%ce%x09%B%x1e",
    )
    assert log.returncode == 0
    records = [record for record in log.stdout.split("\x1e") if record.strip()]
    assert len(records) == 3
    for record, sha, expected_ts in zip(records, hashes, EXPECTED_TIMESTAMPS):
        fields = record.strip("\n").split("\t")
        assert fields[:6] == [
            sha, str(expected_ts), "Anamnesis", "anamnesis@localhost",
            "Anamnesis", "anamnesis@localhost",
        ]
    assert records[0].strip("\n").split("\t")[6].strip() == "Первый коммит"
    assert "с телом сообщения" in records[1]
    assert records[2].strip("\n").split("\t")[6].strip() == "Третий коммит"

    # git log по умолчанию тоже видит линейную историю из трёх коммитов.
    count = git_run("--git-dir", str(repo), "rev-list", "--count", "HEAD")
    assert count.stdout.strip() == "3"
    assert git_run("--git-dir", str(repo), "rev-parse", "refs/heads/main").stdout.strip() == hashes[-1]

    # show для HEAD и для первого коммита (удалённый позднее файл).
    assert git_run("--git-dir", str(repo), "show", "HEAD:profile.md").stdout == "Профиль v3\n"
    assert git_run("--git-dir", str(repo), "show", "HEAD:profile/new.md").stdout == "новый файл\n"
    assert git_run("--git-dir", str(repo), "show", f"{hashes[0]}:topics/foo/x.md").stdout == "x v1\n"
    assert git_run("--git-dir", str(repo), "show", f"{hashes[0]}:profile/prefs.md").stdout == "Предпочтения v1\n"
    names = git_run("--git-dir", str(repo), "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
    assert set(names) == {
        "profile.md", "topics/foo/x.md", "profile/new.md",
    }
    # Удалённый во втором снимке файл отсутствует в его tree.
    missing = git_run(
        "--git-dir", str(repo), "cat-file", "-e", f"{hashes[1]}:profile/prefs.md",
        check=False,
    )
    assert missing.returncode != 0

    # git clone --bare переносит всю историю и ссылку main.
    clone_path = tmp_path / "clone.git"
    clone = git_run("clone", "--bare", str(repo), str(clone_path))
    assert clone.returncode == 0
    assert git_run("--git-dir", str(clone_path), "fsck", "--full", "--strict").returncode == 0
    assert git_run("--git-dir", str(clone_path), "rev-parse", "refs/heads/main").stdout.strip() == hashes[-1]
    assert git_run("--git-dir", str(clone_path), "rev-list", "--count", "HEAD").stdout.strip() == "3"
    assert git_run("--git-dir", str(clone_path), "show", "HEAD:profile.md").stdout == "Профиль v3\n"


@needs_git
def test_git_tar_empty_snapshots_synthetic_commit(tmp_path):
    data = build_git_bare_tar("tenant-x", [])
    assert data == build_git_bare_tar("tenant-x", [])
    extract_targz(data, tmp_path)
    repo = tmp_path / "anamnesis-tenant-x.git"

    history = _commit_history(repo)
    assert len(history) == 1
    sha, commit = history[0]
    assert commit["parents"] == []
    assert commit["author"] == "Anamnesis <anamnesis@localhost> 0 +0000"
    assert commit["committer"] == "Anamnesis <anamnesis@localhost> 0 +0000"
    assert commit["message"] == "Initial commit\n"
    docs = _tree_docs(repo, commit["tree"])
    assert set(docs) == {"README.md", ".anamnesis/format.json"}
    format_info = json.loads(docs[".anamnesis/format.json"].decode("utf-8"))
    assert format_info["schema"] == SCHEMA
    assert format_info["limits"] == {
        "max_file_bytes": MAX_FILE_BYTES,
        "max_blocks": MAX_BLOCKS,
        "max_block_chars": MAX_BLOCK_CHARS,
        "max_frontmatter_bytes": MAX_FRONTMATTER_BYTES,
    }
    assert b"Anamnesis" in docs["README.md"]

    assert git_run("--git-dir", str(repo), "fsck", "--full", "--strict").returncode == 0
    assert git_run("--git-dir", str(repo), "rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert git_run("--git-dir", str(repo), "show", "-s", "--format=%at", "HEAD").stdout.strip() == "0"
    assert git_run("--git-dir", str(repo), "show", "-s", "--format=%P", "HEAD").stdout.strip() == ""
    assert git_run("--git-dir", str(repo), "rev-parse", "refs/heads/main").stdout.strip() == sha
    names = set(
        git_run("--git-dir", str(repo), "show", "--format=", "--name-only", "HEAD").stdout.splitlines()
    )
    assert names == {"README.md", ".anamnesis/format.json"}
    clone_path = tmp_path / "empty-clone.git"
    git_run("clone", "--bare", str(repo), str(clone_path))
    assert git_run("--git-dir", str(clone_path), "rev-list", "--count", "HEAD").stdout.strip() == "1"


@needs_git
def test_git_tar_single_empty_docs_commit(tmp_path):
    # Пустой docs в непустом снимке — валидное пустое дерево git.
    snapshot = {
        "message": "пустой снимок",
        "created_at": "2026-05-05T05:05:05Z",
        "source": "test",
        "docs": {},
    }
    data = build_git_bare_tar("empty-docs", [snapshot])
    assert data == build_git_bare_tar("empty-docs", [snapshot])
    extract_targz(data, tmp_path)
    repo = tmp_path / "anamnesis-empty-docs.git"
    history = _commit_history(repo)
    assert len(history) == 1
    assert history[0][1]["tree"] == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    assert _tree_docs(repo, history[0][1]["tree"]) == {}
    assert git_run("--git-dir", str(repo), "fsck", "--full", "--strict").returncode == 0
    assert git_run("--git-dir", str(repo), "ls-tree", "-r", "HEAD").stdout == ""


def test_git_tar_validation_errors_and_safe_tenants(tmp_path):
    snapshot = {
        "message": "ok",
        "created_at": "2026-01-01T00:00:00Z",
        "source": "test",
        "docs": {"profile.md": "x"},
    }
    for bad_tenant in ("", "   ", None, 5, ["acme"]):
        with pytest.raises(MemfsFormatError):
            build_git_bare_tar(bad_tenant, [snapshot])  # type: ignore[arg-type]

    for bad_snapshots in (None, "not-a-list", {"message": "x"}, 5):
        with pytest.raises(MemfsFormatError):
            build_git_bare_tar("acme", bad_snapshots)  # type: ignore[arg-type]

    for bad_snapshot in (
        "not-a-dict",
        {"created_at": "2026-01-01T00:00:00Z", "docs": {}},
        {"message": "x", "docs": {}},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z"},
        {"message": 5, "created_at": "2026-01-01T00:00:00Z", "docs": {}},
        {"message": "", "created_at": "2026-01-01T00:00:00Z", "docs": {}},
        {"message": " \n\t", "created_at": "2026-01-01T00:00:00Z", "docs": {}},
        {"message": "x\x00y", "created_at": "2026-01-01T00:00:00Z", "docs": {}},
        {"message": "\ud800", "created_at": "2026-01-01T00:00:00Z", "docs": {}},
        {"message": "x", "created_at": "not-a-date", "docs": {}},
        {"message": "x", "created_at": 5, "docs": {}},
        {"message": "x", "created_at": "2026-13-40T99:00:00Z", "docs": {}},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": [], "source": "s"},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": {}, "source": 5},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": {"../evil": "x"}},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": {"unknown.txt": "x"}},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": {"profile.md": 5}},
        {"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": {"profile.md": "\ud800"}},
    ):
        with pytest.raises(MemfsFormatError):
            build_git_bare_tar("acme", [bad_snapshot])  # type: ignore[list-item]

    # Конфликт файла и каталога в валидных по отдельности read-only путях.
    for docs in (
        {"sources/a.md": "файл", "sources/a.md/b.md": "внутри"},
        {"sources/a.md/b.md": "внутри", "sources/a.md": "файл"},
    ):
        with pytest.raises(MemfsFormatError):
            build_git_bare_tar(
                "acme",
                [{"message": "x", "created_at": "2026-01-01T00:00:00Z", "docs": docs}],
            )

    # Безопасный корень: слаг очищается от всего, кроме [A-Za-z0-9_-].
    weird = build_git_bare_tar("Acme Corp/evil", [snapshot])
    with tarfile.open(fileobj=io.BytesIO(weird), mode="r:gz") as archive:
        names = archive.getnames()
    assert names
    assert all(name.startswith("anamnesis-Acme-Corp-evil.git/") for name in names)
    assert all(".." not in name.split("/") for name in names)
    with tarfile.open(fileobj=io.BytesIO(weird), mode="r:gz") as archive:
        archive.extractall(tmp_path, filter="data")
    assert not (tmp_path / "anamnesis-Acme-Corp-evil.git" / "README.md").exists()

    only_unsafe = build_git_bare_tar("!!!", [snapshot])
    with tarfile.open(fileobj=io.BytesIO(only_unsafe), mode="r:gz") as archive:
        assert all(n.startswith("anamnesis-tenant.git/") for n in archive.getnames())

    long_tenant = build_git_bare_tar("t" * 100, [snapshot])
    with tarfile.open(fileobj=io.BytesIO(long_tenant), mode="r:gz") as archive:
        names = archive.getnames()
    root_name = names[0].split("/")[0]
    assert root_name == "anamnesis-" + "t" * 64 + ".git"
    assert all(name.startswith(root_name + "/") for name in names)


def test_git_tar_message_and_timestamp_normalization():
    def commit_payload(message: str, created_at: str) -> bytes:
        snapshot = {
            "message": message,
            "created_at": created_at,
            "docs": {"profile.md": "x"},
        }
        data = build_git_bare_tar("t", [snapshot])
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = {m.name: archive.extractfile(m).read() for m in archive.getmembers()}
        root = "anamnesis-t.git"
        ref = members[f"{root}/refs/heads/main"].decode("ascii").strip()
        raw = zlib.decompress(members[f"{root}/objects/{ref[:2]}/{ref[2:]}"])
        return raw.split(b"\x00", 1)[1]

    payload = commit_payload("сообщение\r\n\r\n", "2026-01-01T03:00:00+03:00")
    assert payload.endswith(b"\n\n" + "сообщение\n".encode("utf-8"))
    assert b" 1767225600 +0000\n" in payload
    assert b" 1767225600 -0000" not in payload

    payload2 = commit_payload("  пробелы вокруг  ", "1970-01-01T00:00:00Z")
    assert payload2.endswith("  пробелы вокруг  \n".encode("utf-8"))
    assert b" 0 +0000\n" in payload2

    # Отрицательное время (до epoch): floor, а не усечение к нулю.
    payload3 = commit_payload("до эпохи", "1969-12-31T23:59:59.900000Z")
    assert b" -1 +0000\n" in payload3


def test_git_tar_deterministic_across_processes():
    local = build_git_bare_tar(
        "acme",
        [{
            "message": "hello",
            "created_at": "2026-01-01T00:00:00Z",
            "source": "test",
            "docs": {"profile.md": "profile\n", "topics/a/b.md": "topic\n"},
        }],
    )
    script = (
        "import sys; sys.path.insert(0, 'server'); import memfs\n"
        "data = memfs.build_git_bare_tar('acme', [{'message': 'hello', "
        "'created_at': '2026-01-01T00:00:00Z', 'source': 'test', "
        "'docs': {'profile.md': 'profile\\n', 'topics/a/b.md': 'topic\\n'}}])\n"
        "print(data.hex())\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert bytes.fromhex(proc.stdout.strip()) == local
