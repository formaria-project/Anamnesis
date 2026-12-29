"""Тесты коннекторов Python SDK Anamnesis: только временные каталоги, без сети."""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from anamnesis_connectors import (  # noqa: E402
    DEFAULT_EXTENSIONS,
    IGNORED_DIRS,
    CodeRepoConnector,
    MemoryDirectoryConnector,
    chunk_text,
    is_secret_path,
)


def write_tree(root: pathlib.Path, files: dict[str, object]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            with path.open("w", encoding="utf-8", newline="") as handle:
                handle.write(content)


class FakeCodeClient:
    def __init__(self):
        self.calls = []

    def code_index(self, repo, files, prune=False, force=False):
        self.calls.append({
            "repo": repo,
            "files": [dict(item) for item in files],
            "prune": prune,
            "force": force,
        })
        return {"ok": True, "repo": repo, "indexed": len(files), "unchanged": 0,
                "removed": 0, "symbols": 0, "edges": 0, "skipped": 0, "errors": []}


class FakeMemoryClient:
    def __init__(self):
        self.batches = []
        self._next_id = 1

    def remember_bulk(self, items):
        batch = [dict(item) for item in items]
        self.batches.append(batch)
        results = []
        for _ in batch:
            results.append({"id": self._next_id, "action": "inserted"})
            self._next_id += 1
        return {"ok": True, "count": len(batch), "items": results}


# --- CodeRepoConnector: сбор файлов ----------------------------------------


def test_default_extensions_match_parser_contract():
    expected = {
        "py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "go", "rs", "java",
        "c", "h", "cc", "cpp", "cxx", "hpp", "hh", "cs", "kt", "kts", "rb",
        "php", "swift", "sql", "sh", "bash", "zsh", "json", "yml", "yaml", "md",
    }
    assert set(DEFAULT_EXTENSIONS) == expected
    assert len(DEFAULT_EXTENSIONS) == 31
    assert {".git", "node_modules", "vendor", ".venv", "venv", "dist",
            "build", "__pycache__", "target"} == set(IGNORED_DIRS)


def test_collect_returns_sorted_posix_files_with_utf8_text(tmp_path):
    files = {
        "src/b.py": "# привет\nprint('ёж')\n",
        "src/a.ts": "export const x = 1;\n",
        "README.md": "# Документация\n",
        "deploy/config.yml": "service: anamnesis\n",
        "data.json": '{"ok": true}\n',
        "app.jsx": "export default function App() { return null; }\n",
        "deep/nested/main.go": "package main\n",
        "src/UP.PY": "# верхний регистр расширения\n",
        "notes.txt": "not code\n",
        "image.png": b"\x89PNG\r\n\x1a\n\x00\x00",
        "Makefile": "all:\n\techo hi\n",
    }
    root = tmp_path / "myrepo"
    root.mkdir()
    write_tree(root, files)

    connector = CodeRepoConnector(root)
    assert connector.repo == "myrepo"
    assert connector.root == root.resolve()
    collected = connector.collect()
    paths = [item["path"] for item in collected]
    assert paths == sorted([
        "src/b.py", "src/a.ts", "README.md", "deploy/config.yml", "data.json",
        "app.jsx", "deep/nested/main.go", "src/UP.PY",
    ])
    assert paths == sorted(paths)
    assert all("\\" not in path for path in paths)
    assert all(set(item) == {"path", "text"} for item in collected)
    by_path = {item["path"]: item["text"] for item in collected}
    assert by_path["src/b.py"] == files["src/b.py"]
    assert "привет" in by_path["src/b.py"] and "ёж" in by_path["src/b.py"]
    assert by_path["README.md"] == "# Документация\n"
    assert "notes.txt" not in by_path
    assert "image.png" not in by_path
    assert "Makefile" not in by_path

    explicit = CodeRepoConnector(root, repo="custom-name")
    assert explicit.repo == "custom-name"
    assert explicit.collect() == collected


def test_custom_extensions_replace_defaults_and_are_case_insensitive(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {
        "a.FOO": "upper foo\n", "b.foo": "lower foo\n", "c.py": "py\n",
        "d.bar": "bar\n", "README": "no extension\n", "e.md": "md\n",
    })
    connector = CodeRepoConnector(root, extensions=[".FOO", "bar"])
    assert [item["path"] for item in connector.collect()] == ["a.FOO", "b.foo", "d.bar"]

    only_extless = CodeRepoConnector(root, extensions=[""])
    assert [item["path"] for item in only_extless.collect()] == ["README"]

    nothing = CodeRepoConnector(root, extensions=[])
    assert nothing.collect() == []


def test_ignored_directories_are_pruned_at_any_depth(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    files = {"keep.py": "keep\n", "src/ok.py": "ok\n", "build_tools/ok.py": "ok\n"}
    for ignored in sorted(IGNORED_DIRS):
        files[f"{ignored}/file.py"] = "ignored\n"
        files[f"sub/{ignored}/nested.py"] = "ignored\n"
    write_tree(root, files)
    paths = [item["path"] for item in CodeRepoConnector(root).collect()]
    assert paths == ["build_tools/ok.py", "keep.py", "src/ok.py"]


def test_binary_large_and_invalid_utf8_files(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {
        "small.py": "x = 1\n",
        "nul.py": b"x = 1\x00\n",
        "big.py": "y" * 101,
        "exact.py": "z" * 100,
        "invalid_utf8.py": b"x = '\xff'\n",
    })
    connector = CodeRepoConnector(root, max_file_bytes=100)
    files = {item["path"]: item["text"] for item in connector.collect()}
    assert set(files) == {"small.py", "exact.py", "invalid_utf8.py"}
    assert files["exact.py"] == "z" * 100
    assert "\ufffd" in files["invalid_utf8.py"]

    # без лимита big.py и nul.py всё ещё отсеиваются по размеру/NUL
    no_size_limit = {item["path"] for item in
                     CodeRepoConnector(root, max_file_bytes=10**6).collect()}
    assert "big.py" in no_size_limit
    assert "nul.py" not in no_size_limit


def test_symlinks_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    write_tree(outside, {"secret.py": "OUTSIDE_SECRET = 1\n"})
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    write_tree(outside_dir, {"linked.py": "FROM_LINKED_DIR = 1\n"})
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {"real.py": "REAL = 1\n"})
    try:
        (root / "link.py").symlink_to(outside / "secret.py")
        (root / "linked_dir").symlink_to(outside_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available in this environment")

    collected = CodeRepoConnector(root).collect()
    assert [item["path"] for item in collected] == ["real.py"]
    assert "OUTSIDE_SECRET" not in collected[0]["text"]


def test_excludes_by_directory_name_glob_and_relative_path(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {
        "src/app.py": "app\n",
        "generated/x.py": "generated\n",
        "lib/generated/y.py": "nested generated\n",
        "generated_code/ok.py": "ok\n",
        "web/app.min.js": "min\n",
        "web/app.js": "js\n",
        "docs/private/secret.py": "private\n",
        "docs/public/ok.py": "public\n",
        "other/app.min.js": "min\n",
    })
    connector = CodeRepoConnector(
        root, excludes=["generated", "*.min.js", "docs/private"])
    paths = [item["path"] for item in connector.collect()]
    assert paths == [
        "docs/public/ok.py", "generated_code/ok.py", "src/app.py", "web/app.js",
    ]

    # excludes одной строкой тоже допустим
    only_generated = CodeRepoConnector(root, excludes="generated")
    assert "generated/x.py" not in [
        item["path"] for item in only_generated.collect()]
    assert "generated_code/ok.py" in [
        item["path"] for item in only_generated.collect()]


# --- CodeRepoConnector: секретные файлы ------------------------------------


@pytest.mark.parametrize("path", [
    ".env", ".env.local", ".env.production", ".env.example.local",
    ".env.example.py",
    ".env.secret", "sub/.env", "sub/.env.staging",
    "server.pem", "certs/server.PEM", "tls.key", "private/id_rsa",
    "keys/id_rsa.pub", "id_ed25519", "id_ed25519_sk", "id_ecdsa", "id_dsa",
    "credentials.json", "sub/secrets.json", "config/credentials.json",
    ".npmrc", ".pypirc", ".netrc", ".git-credentials", "home/.npmrc",
    "home/.ssh/config", "home/.ssh/known_hosts", "home/.ssh/id_custom",
    "home/.aws/credentials", "sub/.aws/credentials", ".aws/credentials",
])
def test_is_secret_path_detects_secrets(path):
    assert is_secret_path(path) is True


@pytest.mark.parametrize("path", [
    ".env.example", ".env.sample", ".env.template", "sub/.env.example",
    ".env.local.example", "README.md", "src/app.py",
    "environment.py", "credentials.py", "secrets.md", "home/.aws/config",
    "keys/public.json", "docs/environment.md", "secrets/readme.md",
])
def test_is_secret_path_allows_safe_examples_and_regular_files(path):
    assert is_secret_path(path) is False


def test_secret_paths_are_skipped_before_extension_allowlist(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {
        "keep.py": "KEEP = 1\n",
        "keep.md": "# keep\n",
        # секреты, у которых расширение совпало бы с allowlist
        ".env": "TOKEN=secret\n",
        ".env.local": "TOKEN=secret\n",
        ".env.production": "TOKEN=secret\n",
        ".env.example.local": "TOKEN=secret\n",
        "sub/.env": "TOKEN=secret\n",
        "id_rsa": "PRIVATE KEY\n",
        "id_rsa.pub": "ssh-rsa AAAA\n",
        "keys/id_rsa.md": "PRIVATE KEY\n",
        "keys/id_ed25519.py": "PRIVATE KEY\n",
        "credentials.json": '{"password": "secret"}\n',
        "sub/secrets.json": '{"password": "secret"}\n',
        ".npmrc": "//registry/:_authToken=secret\n",
        ".pypirc": "[pypi]\npassword=secret\n",
        ".netrc": "machine example login me password secret\n",
        ".git-credentials": "https://user:secret@example\n",
        "keys/server.pem": "-----BEGIN PRIVATE KEY-----\n",
        "keys/tls.key": "PRIVATE KEY\n",
        "home/.ssh/config": "Host *\n  IdentityFile ~/.ssh/id_rsa\n",
        "home/.ssh/notes.md": "ssh notes with secret\n",
        "home/.aws/credentials": "[default]\naws_secret_access_key=secret\n",
        "sub/.aws/credentials.json": '{"aws_secret_access_key": "secret"}\n',
        # безопасные шаблоны и обычные файлы
        ".env.example": "TOKEN=\n",
        ".env.sample": "TOKEN=\n",
        ".env.template": "TOKEN=\n",
        ".env.local.example": "TOKEN=\n",
    })
    connector = CodeRepoConnector(root, extensions=[
        "", "py", "md", "json", "example", "sample", "template", "local",
        "production", "pem", "key", "pub", "ssh", "aws", "npmrc",
    ])
    paths = [item["path"] for item in connector.collect()]
    assert paths == [
        ".env.example", ".env.local.example", ".env.sample", ".env.template",
        "keep.md", "keep.py",
    ]
    for item in connector.collect():
        assert "secret" not in item["text"].lower()


# --- CodeRepoConnector: payload/sync/лимиты --------------------------------


def test_payload_and_sync_send_one_request(tmp_path):
    root = tmp_path / "svc"
    root.mkdir()
    write_tree(root, {"b.py": "B = 2\n", "a.py": "A = 1\n", "c.py": "C = 3\n"})
    connector = CodeRepoConnector(root, repo="service-a")
    payload = connector.payload()
    assert set(payload) == {"repo", "files", "prune"}
    assert payload["repo"] == "service-a"
    assert payload["prune"] is True
    assert [item["path"] for item in payload["files"]] == ["a.py", "b.py", "c.py"]
    assert connector.payload(prune=False)["prune"] is False

    client = FakeCodeClient()
    result = connector.sync(client, prune=True)
    assert result["ok"] is True and result["indexed"] == 3
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["repo"] == "service-a"
    assert call["files"] == payload["files"]
    assert call["prune"] is True
    assert call["force"] is False

    connector.sync(client, prune=False)
    assert len(client.calls) == 2
    assert client.calls[1]["prune"] is False

    # repo по умолчанию — имя каталога
    default_client = FakeCodeClient()
    CodeRepoConnector(root).sync(default_client)
    assert default_client.calls[0]["repo"] == "svc"


def test_max_files_raises_before_any_network_call(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {"a.py": "a\n", "b.py": "b\n", "c.py": "c\n"})
    connector = CodeRepoConnector(root, max_files=2)
    with pytest.raises(ValueError) as info:
        connector.collect()
    message = str(info.value)
    assert "too many files" in message
    assert "max_files=2" in message

    with pytest.raises(ValueError):
        connector.payload()
    client = FakeCodeClient()
    with pytest.raises(ValueError):
        connector.sync(client)
    with pytest.raises(ValueError):
        connector.sync_batched(client, prune=False)
    assert client.calls == []

    # ровно max_files — можно
    ok = CodeRepoConnector(root, max_files=3)
    assert [item["path"] for item in ok.collect()] == ["a.py", "b.py", "c.py"]


def test_max_files_counts_only_indexable_files(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {"a.py": "a\n", "b.py": "b\n", "nul.py": b"x\x00"})
    connector = CodeRepoConnector(root, max_files=2)
    paths = [item["path"] for item in connector.collect()]
    assert paths == ["a.py", "b.py"]


def test_sync_batched_sends_batches_and_refuses_unsafe_prune(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    write_tree(root, {f"f{i}.py": f"x = {i}\n" for i in range(5)})
    client = FakeCodeClient()
    connector = CodeRepoConnector(root, batch_files=2)
    results = connector.sync_batched(client, prune=False)
    assert len(results) == 3
    assert len(client.calls) == 3
    assert [len(call["files"]) for call in client.calls] == [2, 2, 1]
    assert [item["path"] for call in client.calls for item in call["files"]] == [
        "f0.py", "f1.py", "f2.py", "f3.py", "f4.py",
    ]
    assert all(call["prune"] is False for call in client.calls)

    client2 = FakeCodeClient()
    with pytest.raises(ValueError) as info:
        connector.sync_batched(client2, prune=True)
    assert "prune=True" in str(info.value)
    assert client2.calls == []

    # один батч с prune=True безопасен
    single = CodeRepoConnector(root, batch_files=5)
    client3 = FakeCodeClient()
    assert len(single.sync_batched(client3, prune=True)) == 1
    assert client3.calls[0]["prune"] is True
    assert len(client3.calls[0]["files"]) == 5

    # пустой репозиторий: prune=False — ни одного запроса, prune=True — очистка индекса
    empty = tmp_path / "empty"
    empty.mkdir()
    empty_connector = CodeRepoConnector(empty)
    client4 = FakeCodeClient()
    assert empty_connector.sync_batched(client4, prune=False) == []
    assert client4.calls == []
    client5 = FakeCodeClient()
    assert len(empty_connector.sync_batched(client5, prune=True)) == 1
    assert client5.calls[0]["files"] == [] and client5.calls[0]["prune"] is True


def test_constructor_validation_and_empty_repo(tmp_path):
    with pytest.raises(ValueError):
        CodeRepoConnector(tmp_path / "missing")
    file_path = tmp_path / "file.py"
    file_path.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        CodeRepoConnector(file_path)
    with pytest.raises(ValueError):
        CodeRepoConnector(tmp_path, max_files=0)
    with pytest.raises(ValueError):
        CodeRepoConnector(tmp_path, batch_files=0)
    with pytest.raises(ValueError):
        CodeRepoConnector(tmp_path, max_file_bytes=-1)

    empty = tmp_path / "empty"
    empty.mkdir()
    connector = CodeRepoConnector(empty)
    assert connector.collect() == []
    assert connector.payload() == {"repo": "empty", "files": [], "prune": True}
    client = FakeCodeClient()
    result = connector.sync(client)
    assert result["indexed"] == 0
    assert len(client.calls) == 1 and client.calls[0]["files"] == []


# --- chunk_text ------------------------------------------------------------


def test_chunk_text_empty_and_short_text():
    assert chunk_text("", 10) == []
    assert chunk_text("   \n\n\t\n", 10) == []
    assert chunk_text("короткий текст", 100) == ["короткий текст"]
    assert chunk_text("  leading and trailing  \n", 100) == ["  leading and trailing"]


def test_chunk_text_packs_paragraphs_and_respects_limit():
    text = "\n\n".join(["A" * 10, "B" * 10, "C" * 10])
    chunks = chunk_text(text, 25)
    assert chunks == ["A" * 10 + "\n\n" + "B" * 10, "C" * 10]
    assert all(len(chunk) <= 25 for chunk in chunks)

    # ровно в лимит — один чанк
    exact = "A" * 10 + "\n\n" + "B" * 13  # 10 + 2 + 13 = 25
    assert chunk_text(exact, 25) == [exact]


def test_chunk_text_splits_long_paragraph_by_lines_and_long_lines_hard():
    text = "first line\nsecond line\n\n" + "X" * 70 + "\nshort"
    chunks = chunk_text(text, 30)
    assert all(0 < len(chunk) <= 30 for chunk in chunks)
    # первый абзац целиком, длинная строка порезана на 30+30+10, затем short
    assert chunks[0] == "first line\nsecond line"
    assert chunks[1] == "X" * 30
    assert chunks[2] == "X" * 30
    assert chunks[3] == "X" * 10 + "\nshort"

    hard = chunk_text("abcdefghij", 4)
    assert hard == ["abcd", "efgh", "ij"]


def test_chunk_text_normalizes_newlines_and_preserves_content():
    original = "Первый абзац.\r\n\r\nВторой абзац.\r\nТретья строка.\r\n\r\n" + "ё" * 50
    chunks = chunk_text(original, 20)
    assert all(0 < len(chunk) <= 20 for chunk in chunks)
    assert all("\r" not in chunk for chunk in chunks)
    assert chunks[0] == "Первый абзац."
    joined = "\n".join(chunks)
    for word in ("Первый абзац.", "Второй абзац.", "Третья строка."):
        assert word in joined
    assert joined.count("ё") == 50

    # один и тот же текст с \r\n и \n даёт одинаковые чанки
    assert chunk_text("a\r\nb\r\n\r\nc", 3) == chunk_text("a\nb\n\nc", 3)


def test_chunk_text_unicode_and_argument_validation():
    text = "😀" * 5 + " " + "Привет"
    chunks = chunk_text(text, 7)
    assert all(len(chunk) <= 7 for chunk in chunks)
    assert "".join(chunks).replace("\n", "") == text  # кириллица и эмодзи целы
    assert chunk_text("abcdef", 1) == list("abcdef")

    for bad in (0, -1, True, 1.5, "10", None):
        with pytest.raises(ValueError):
            chunk_text("text", bad)
    with pytest.raises(TypeError):
        chunk_text(b"bytes", 10)


# --- MemoryDirectoryConnector ----------------------------------------------


def test_memory_directory_connector_collects_chunks_skips_secrets_and_batches(tmp_path):
    root = tmp_path / "docs-root"
    root.mkdir()
    write_tree(root, {
        "docs/a.md": "A" * 25 + "\n\n" + "B" * 25 + "\n\n" + "C" * 25 + "\n",
        "docs/c.MD": "upper extension\n",
        "docs/nested/.hidden.md": "hidden note\n",
        "docs/sub/b.txt": "line1\nline2\n\n" + "Ж" * 80 + "\n",
        # всё ниже должно быть пропущено
        "docs/skip.py": "print('not a doc')\n",
        "docs/empty.md": "",
        "docs/blank.md": "\n\n   \n\t\n",
        "docs/bin.md": b"binary\x00payload\n",
        "docs/id_rsa.md": "TOP SECRET KEY\n",
        "docs/.env.md": "TOP SECRET ENV\n",
        ".git/hooks.md": "hidden git\n",
        "node_modules/pkg/README.md": "hidden node module\n",
        "vendor/lib/readme.md": "hidden vendor\n",
        "build/out.md": "hidden build\n",
        "docs/.env.example": "not markdown\n",
    })

    client = FakeMemoryClient()
    connector = MemoryDirectoryConnector(
        client, root, topic="docs", extensions=(".md", ".txt"),
        max_chars=60, source="connector-files", batch_size=2)
    items = connector.collect()
    assert client.batches == []  # collect() не ходит в сеть
    assert [item["source_path"] for item in items] == (
        ["docs/a.md"] * 2 + ["docs/c.MD"] + ["docs/nested/.hidden.md"] +
        ["docs/sub/b.txt"] * 3
    )
    assert [item["source_line"] for item in items] == [1, 5, 1, 1, 1, 4, 4]
    assert [item["text"] for item in items] == [
        "A" * 25 + "\n\n" + "B" * 25,
        "C" * 25,
        "upper extension",
        "hidden note",
        "line1\nline2",
        "Ж" * 60,
        "Ж" * 20,
    ]
    for item in items:
        assert 0 < len(item["text"]) <= 60
        assert item["topic"] == "docs"
        assert item["source"] == "connector-files"
        assert item["kind"] == "document"
        assert "\\" not in item["source_path"]
        assert isinstance(item["source_line"], int) and item["source_line"] >= 1
    visible = "\n".join(item["text"] for item in items)
    for forbidden in ("TOP SECRET", "hidden git", "hidden node module",
                      "hidden vendor", "hidden build", "not a doc"):
        assert forbidden not in visible
    assert not any(item["source_path"].endswith("id_rsa.md")
                   or "/.env." in item["source_path"] for item in items)

    summary = connector.sync()
    assert summary["files"] == 4
    assert summary["chunks"] == 7
    assert summary["batches"] == 4
    assert summary["remembered"] == 7
    assert summary["topic"] == "docs"
    assert summary["source"] == "connector-files"
    assert len(summary["responses"]) == 4
    assert [len(batch) for batch in client.batches] == [2, 2, 2, 1]
    assert [item for batch in client.batches for item in batch] == items
    response_items = [entry for resp in summary["responses"] for entry in resp["items"]]
    assert [entry["id"] for entry in response_items] == list(range(1, 8))


def test_memory_connector_custom_options_kind_and_batch_size(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    write_tree(root, {
        "one.md": "Первый документ.\n\n" + "a" * 30 + "\n",
        "two.md": "Второй документ.\n",
        "three.txt": "Текстовый файл.\n",
        "four.rst": "Не поддерживается по умолчанию.\n",
    })
    client = FakeMemoryClient()
    # позиционный порядок: client, root, topic, extensions, max_chars, source
    connector = MemoryDirectoryConnector(
        client, root, "my/topic", (".md",), 20, "my-source",
        batch_size=1, kind="note")
    assert connector.collect() == [
        {"text": "Первый документ.", "topic": "my/topic", "kind": "note",
         "source": "my-source", "source_path": "one.md", "source_line": 1},
        {"text": "a" * 20, "topic": "my/topic", "kind": "note",
         "source": "my-source", "source_path": "one.md", "source_line": 3},
        {"text": "a" * 10, "topic": "my/topic", "kind": "note",
         "source": "my-source", "source_path": "one.md", "source_line": 3},
        {"text": "Второй документ.", "topic": "my/topic", "kind": "note",
         "source": "my-source", "source_path": "two.md", "source_line": 1},
    ]
    summary = connector.sync()
    assert summary["files"] == 2
    assert summary["chunks"] == 4
    assert summary["batches"] == 4
    assert summary["remembered"] == 4
    assert [len(batch) for batch in client.batches] == [1, 1, 1, 1]
    assert all(len(batch[0]["text"]) <= 20 for batch in client.batches)


def test_memory_connector_unicode_newlines_and_invalid_bytes(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    write_tree(root, {
        "unicode.md": "Привет, мир!\r\n\r\n" + "😀" * 10 + "\r\n\r\nхвост",
        "bad.md": b"ok \xff bad\n",
    })
    client = FakeMemoryClient()
    connector = MemoryDirectoryConnector(
        client, root, topic="uni", extensions=(".md",), max_chars=25)
    items = [item for item in connector.collect() if item["source_path"] == "unicode.md"]
    assert [item["text"] for item in items] == [
        "Привет, мир!\n\n" + "😀" * 10,
        "хвост",
    ]
    assert [item["source_line"] for item in items] == [1, 5]
    assert all("\r" not in item["text"] for item in items)
    assert "\ufffd" not in "".join(item["text"] for item in items)

    bad_items = connector.collect()
    bad = [item for item in bad_items if item["source_path"] == "bad.md"]
    assert len(bad) == 1
    assert "\ufffd" in bad[0]["text"]
    assert bad[0]["text"].startswith("ok ")


def test_memory_connector_empty_directory_no_requests_and_validation(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    client = FakeMemoryClient()
    connector = MemoryDirectoryConnector(client, root)
    assert connector.collect() == []
    summary = connector.sync()
    assert summary == {
        "files": 0, "chunks": 0, "batches": 0, "remembered": 0,
        "topic": "docs", "source": "connector-files", "responses": [],
    }
    assert client.batches == []

    with pytest.raises(ValueError):
        MemoryDirectoryConnector(client, tmp_path / "missing")
    file_path = tmp_path / "file.md"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        MemoryDirectoryConnector(client, file_path)
    with pytest.raises(ValueError):
        MemoryDirectoryConnector(client, root, max_chars=0)
    with pytest.raises(ValueError):
        MemoryDirectoryConnector(client, root, max_chars=True)
    with pytest.raises(ValueError):
        MemoryDirectoryConnector(client, root, batch_size=0)


def test_memory_connector_default_extensions_and_source_path_truncation(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    write_tree(root, {
        "readme.md": "# Readme\n",
        "guide.txt": "Guide\n",
        "script.py": "print('no')\n",
        "data.json": '{"no": true}\n',
    })
    client = FakeMemoryClient()
    connector = MemoryDirectoryConnector(client, root)
    paths = [item["source_path"] for item in connector.collect()]
    assert paths == ["guide.txt", "readme.md"]

    # Очень длинный относительный путь не должен превышать лимит поля API (512).
    deep = tmp_path / "deep"
    segment = "d" * 60
    rel = "/".join([segment] * 10) + "/note.md"
    deep_file = deep / rel
    deep_file.parent.mkdir(parents=True)
    deep_file.write_text("deep note\n", encoding="utf-8")
    deep_item = MemoryDirectoryConnector(client, deep).collect()[0]
    assert len(deep_item["source_path"]) == 512
    assert deep_item["text"] == "deep note"
