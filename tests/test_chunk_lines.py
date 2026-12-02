"""Номера строк из индексаторов: чанк знает, откуда он вырезан.

Строка нужна не для красоты: из выдачи по ней открывается место в файле.
Поэтому проверяем не «поле есть», а «поле указывает на ту строку, с которой
начинается чанк», в том числе когда блоки склеены и когда блок разрезан.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "ingest"))
import skills_index as si  # noqa: E402


def _text(lines: int) -> str:
    """Текст, где каждая строка уникальна — иначе не проверить попадание."""
    out = []
    for n in range(1, lines + 1):
        if n % 12 == 0:
            out.append("")  # граница блоков
        else:
            out.append(f"строка {n:03d}: " + "слово " * (n % 5))
    return "\n".join(out)


def test_chunk_line_points_at_chunk_start():
    text = _text(240)
    raw = text.split("\n")
    chunks = si.chunk_text(text)
    assert len(chunks) > 3, "текст должен разрезаться на несколько чанков"
    for chunk, line in chunks:
        first = chunk.split("\n")[0].strip()
        assert first, "чанк не должен начинаться с пустой строки"
        # первая строка чанка обязана стоять в исходнике именно на строке line
        assert raw[line - 1].strip() == first, (line, first)


def test_chunk_lines_are_monotonic():
    chunks = si.chunk_text(_text(300))
    lines = [ln for _, ln in chunks]
    assert lines == sorted(lines)
    assert all(1 <= ln for ln in lines)


def test_long_block_split_keeps_lines():
    """Один огромный блок без пустых строк режется, но строки не съезжают."""
    text = "\n".join(f"строка {n:03d}: " + "x" * 60 for n in range(1, 201))
    raw = text.split("\n")
    chunks = si.chunk_text(text)
    assert len(chunks) > 1
    for chunk, line in chunks:
        first = chunk.split("\n")[0].strip()
        assert raw[line - 1].strip() == first, (line, first)


def test_every_chunk_refers_to_itsown_line():
    """Склеенные блоки указывают на первый из склеенных, а не на последний."""
    chunks = si.chunk_text(_text(240))
    for chunk, line in chunks:
        assert "строка" in chunk
        n = int(chunk.split("строка ")[1][:3])
        assert n == line or n > line  # первая строка блока не раньше начала чанка


def test_make_chunks_adds_head_and_keeps_line(tmp_path):
    path = tmp_path / "SKILL.md"
    path.write_text(_text(120), encoding="utf-8")
    got = si.make_chunks(str(path), "demo-skill", "SKILL.md")
    assert got
    for text, line in got:
        assert text.startswith("[demo-skill]\n")
        assert line >= 1
    # без заголовка строка указывала бы на начало файла всегда
    assert len({ln for _, ln in got}) > 1


def test_ingest_carries_provenance(client):
    """/ingest → очередь → воркер → /recall: путь и эпизод доходят до выдачи."""
    import time

    r = client.post("/ingest", json={"items": [{
        "text": "чанк из индексатора: провенанс обязан доехать до выдачи",
        "topic": "skill/demo", "kind": "skill", "source": "skills-index",
        "source_path": "C:/skills/demo/SKILL.md", "source_line": 7,
        "episode_id": "skill:demo",
    }]})
    assert r.status_code == 200, r.text
    item = None
    for _ in range(60):
        got = client.get("/recall", params={"q": "провенанс доехать до выдачи",
                                            "limit": 5, "budget": 800})
        assert got.status_code == 200, got.text
        for cand in got.json().get("items") or []:
            # не «первый в выдаче» (там может быть что угодно из соседних
            # тестов), а именно наша запись — иначе тест ловит чужие данные
            if "индексатора" in cand.get("text", ""):
                item = cand
                break
        if item is not None:
            break
        time.sleep(0.1)
    assert item is not None, "запись из очереди не дошла до выдачи"
    assert item["source_path"] == "C:/skills/demo/SKILL.md"
    assert item["source_line"] == 7
    assert item["episode_id"] == "skill:demo"
