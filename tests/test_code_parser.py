"""Unit-тесты лёгкого парсера кода (server/code_understanding.py).

Без сети и без БД: проверяем токенизацию, извлечение символов/рёбер,
секреты/игнорируемые каталоги, языко-зависимые расширения и контракт parse_file.
"""
import hashlib
import inspect

import code_understanding as cu


def _sym(result, key):
    for symbol in result["symbols"]:
        if symbol["local_key"] == key:
            return symbol
    raise AssertionError(f"нет символа {key!r} в {[s['local_key'] for s in result['symbols']]}")


def _names(result):
    return {s["local_key"] for s in result["symbols"]}


def _edges(result, kind=None):
    return [e for e in result["edges"] if kind is None or e["kind"] == kind]


def _has_edge(result, kind, src, dst):
    return any(
        e["kind"] == kind and e["src_key"] == src and e["dst_name"] == dst
        for e in result["edges"]
    )


def _assert_contract(result, path):
    assert set(result) == {
        "path", "language", "content_hash", "size_bytes", "line_count",
        "symbols", "edges", "parse_error",
    }
    assert result["path"] == path
    assert isinstance(result["parse_error"], str)
    keys = [s["local_key"] for s in result["symbols"]]
    assert len(keys) == len(set(keys))
    for s in result["symbols"]:
        assert s["parent_key"] in ("", *keys)
        assert s["parent_key"] != s["local_key"]
        assert s["start_line"] <= s["end_line"] >= 1
        assert len(s["signature"]) <= 300
        assert len(s["docstring"]) <= 800
        toks = s["tokens"].split()
        assert len(toks) <= 200
        assert all(t == t.lower() for t in toks)
        assert set(cu.identifier_tokens(s["name"])).issubset(set(toks))
    for e in result["edges"]:
        assert set(e) == {"src_key", "kind", "dst_name", "line", "confidence"}
        assert e["src_key"] in ("", *keys)
        assert e["dst_name"] and isinstance(e["dst_name"], str)
        assert 0.0 <= e["confidence"] <= 1.0
        assert e["line"] >= 1


PY_SOURCE = '''"""Module doc."""
import os
from .pkg import helper as h
import requests as rq

MAX_RETRIES = 3

class Base:
    pass

class Client(Base):
    """HTTP client."""
    default_timeout = 10
    def __init__(self, base_url):
        self.base_url = base_url
    async def fetch(self, path):
        data = await self._send(path)
        return helper(data)
    def _send(self, path):
        return requests.get(path)
    class Inner:
        def run(self):
            return greet()

def top_level(x):
    return x
'''


def test_identifier_camel_snake_digits():
    assert cu.split_identifier("XMLHttpRequest") == ["xml", "http", "request"]
    assert cu.split_identifier("getHTTPResponse") == ["get", "http", "response"]
    assert cu.split_identifier("parse_v1_file") == ["parse", "v1", "file"]
    assert cu.split_identifier("PSU-450") == ["psu", "450"]
    assert cu.split_identifier("snake_case") == ["snake", "case"]
    assert cu.split_identifier("") == []


def test_identifier_cyrillic_and_uniqueness():
    assert cu.split_identifier("ПолучитьЗапрос") == ["получить", "запрос"]
    assert cu.split_identifier("разбор_файла") == ["разбор", "файла"]
    assert cu.identifier_tokens("user user_id UserID") == ["user", "id"]
    assert cu.identifier_tokens("HTTP http http") == ["http"]
    assert cu.identifier_tokens("") == []
    assert cu.identifier_tokens("XMLHttpRequest getHTTPResponse") == [
        "xml", "http", "request", "get", "response",
    ]


def test_python_symbols_docs_inheritance_imports_calls():
    r = cu.parse_file("client.py", PY_SOURCE)
    assert r["language"] == "python" and r["parse_error"] == ""
    _assert_contract(r, "client.py")
    assert _sym(r, "Client")["kind"] == "class"
    assert _sym(r, "Client")["docstring"] == "HTTP client."
    assert _sym(r, "Client")["signature"] == "class Client(Base)"
    assert (_sym(r, "Client")["start_line"], _sym(r, "Client")["end_line"]) == (11, 23)
    assert _sym(r, "Client.default_timeout")["kind"] == "field"
    assert _sym(r, "Client.default_timeout")["parent_key"] == "Client"
    assert _sym(r, "Client.__init__")["is_exported"] is False
    assert _sym(r, "Client._send")["is_exported"] is False
    fetch = _sym(r, "Client.fetch")
    assert fetch["kind"] == "method" and fetch["is_exported"] is True
    assert fetch["signature"].startswith("async def fetch")
    assert _sym(r, "Client.Inner.run")["parent_key"] == "Client.Inner"
    assert _sym(r, "MAX_RETRIES")["kind"] == "const"
    assert any(e["kind"] == "imports" and e["dst_name"] == ".pkg.helper" for e in r["edges"])
    assert _has_edge(r, "imports", "", "requests")
    assert _has_edge(r, "inherits", "Client", "Base")
    assert _has_edge(r, "calls", "Client.fetch", "self._send")
    assert _has_edge(r, "calls", "Client.fetch", "helper")
    assert _has_edge(r, "calls", "Client._send", "requests.get")
    assert _has_edge(r, "calls", "Client.Inner.run", "greet")


def test_python_syntax_error_does_not_raise_and_keeps_fallback():
    src = "def broken(:\n    pass\n\n\ndef ok():\n    return 1\n"
    r = cu.parse_file("broken.py", src)
    assert r["parse_error"] and "SyntaxError" in r["parse_error"]
    assert {"broken", "ok"}.issubset(_names(r))
    assert _sym(r, "broken")["kind"] == "function"
    _assert_contract(r, "broken.py")


def test_empty_and_non_code_inputs():
    for path, text, lang in [
        ("empty.py", "", "python"),
        ("notes.md", "# Hello\n\nТолько текст.\n", "markdown"),
        ("data.json", '{"a": [1, 2]}\n', "json"),
        ("conf.yaml", "key: value\n", "yaml"),
        ("plain.unknown", "anything", "text"),
    ]:
        r = cu.parse_file(path, text)
        assert r["language"] == lang
        assert r["parse_error"] == ""
        assert r["symbols"] == [] and r["edges"] == []
        _assert_contract(r, path)
    assert cu.parse_file("empty.py", "")["line_count"] == 1


def test_hash_size_linecount_and_contract_keys():
    text = "a = 1\nb = 2\n"
    r = cu.parse_file("tiny.py", text)
    assert r["content_hash"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert r["size_bytes"] == len(text.encode("utf-8"))
    assert r["line_count"] == 3
    _assert_contract(r, "tiny.py")
    assert isinstance(cu.parse_file("tiny.py", text.encode("utf-8"))["content_hash"], str)


def test_too_large_file_reports_error_without_symbols():
    r = cu.parse_file("big.py", "x" * (cu.MAX_FILE_BYTES + 1))
    assert r["parse_error"] == "too_large"
    assert r["symbols"] == [] and r["edges"] == []
    assert r["size_bytes"] == cu.MAX_FILE_BYTES + 1
    assert len(r["content_hash"]) == 64


def test_garbage_inputs_do_not_raise_for_supported_extensions():
    text = "this is not code {{{ class def fn } => ;;; ???\n"
    for ext in (".py", ".js", ".ts", ".go", ".rs", ".java", ".cs", ".c", ".cpp"):
        r = cu.parse_file("garbage" + ext, text)
        assert r["language"] in {
            "python", "javascript", "typescript", "go", "rust", "java",
            "csharp", "c", "cpp",
        }
        assert isinstance(r["parse_error"], str)
        _assert_contract(r, "garbage" + ext)


def test_js_module_symbols_docs_calls_and_requires():
    src = '''import { readFile as rf } from "node:fs";
import path from "node:path";
const fs = require("node:fs");

const helper = (x) => x * 2;

/** User service. */
export class UserService extends BaseService {
  constructor(db) {
    super();
    this.db = db;
  }
  async find(id) {
    const raw = await this.db.get(id);
    return helper(raw);
  }
  static create(db) {
    return new UserService(db);
  }
}

function main() {
  const svc = new UserService(null);
  return svc.find(1);
}
'''
    r = cu.parse_file("service.js", src)
    assert r["language"] == "javascript" and r["parse_error"] == ""
    _assert_contract(r, "service.js")
    cls = _sym(r, "UserService")
    assert cls["kind"] == "class" and cls["is_exported"] is True
    assert cls["docstring"] == "User service."
    assert cls["signature"].startswith("export class UserService extends BaseService")
    assert (_sym(r, "UserService.constructor")["kind"]) == "method"
    assert _sym(r, "UserService.find")["signature"].startswith("async find(")
    assert _sym(r, "UserService.create")["is_exported"] is True
    helper = _sym(r, "helper")
    assert helper["kind"] == "function" and helper["is_exported"] is False
    assert _sym(r, "main")["is_exported"] is False
    imports = _edges(r, "imports")
    assert any(e["dst_name"] == "node:fs" and e["confidence"] == 1.0 for e in imports)
    assert any(e["dst_name"] == "node:path" for e in imports)
    assert any(e["dst_name"] == "node:fs" and e["confidence"] == 0.95 for e in imports)
    assert _has_edge(r, "inherits", "UserService", "BaseService")
    assert _has_edge(r, "calls", "UserService.find", "this.db.get")
    assert _has_edge(r, "calls", "UserService.find", "helper")
    assert _has_edge(r, "calls", "main", "svc.find")


def test_ts_interface_type_enum_and_implements():
    src = '''export interface Repo {
  find(id: string): Promise<User>;
}

export type Handler = (req: Request) => Response;

export enum Role { Admin, User }

export class Service implements Repo {
  async find(id: string): Promise<User> {
    return load(id);
  }
}
'''
    r = cu.parse_file("service.ts", src)
    assert r["language"] == "typescript" and r["parse_error"] == ""
    _assert_contract(r, "service.ts")
    assert _sym(r, "Repo")["kind"] == "interface"
    assert _sym(r, "Handler")["kind"] == "type"
    assert _sym(r, "Role")["kind"] == "enum"
    assert _sym(r, "Service")["kind"] == "class"
    assert _sym(r, "Service.find")["kind"] == "method"
    assert _has_edge(r, "implements", "Service", "Repo")
    assert _has_edge(r, "calls", "Service.find", "load")


def test_go_symbols_import_groups_methods_and_calls():
    src = '''package main

import (
    "fmt"
    m "example.com/pkg/mod"
)

// Server handles requests.
type Server struct {
    Name string
}

type Reader interface {
    Read(p []byte) (n int, err error)
}

type Alias = string

// NewServer creates a server.
func NewServer(name string) *Server {
    return &Server{Name: name}
}

func (s *Server) Handle(req string) error {
    fmt.Println(req)
    return helper(req)
}

func helper(x string) error {
    return nil
}
'''
    r = cu.parse_file("server.go", src)
    assert r["language"] == "go" and r["parse_error"] == ""
    _assert_contract(r, "server.go")
    assert _sym(r, "Server")["kind"] == "struct"
    assert _sym(r, "Server")["docstring"] == "Server handles requests."
    assert _sym(r, "Server")["is_exported"] is True
    assert _sym(r, "Reader")["kind"] == "interface"
    assert _sym(r, "Reader.Read")["kind"] == "method"
    assert _sym(r, "Reader.Read")["parent_key"] == "Reader"
    assert _sym(r, "Alias")["kind"] == "type"
    assert _sym(r, "Server.Handle")["kind"] == "method"
    assert _sym(r, "Server.Handle")["parent_key"] == "Server"
    assert _sym(r, "Server.Handle")["signature"].startswith("func (s *Server) Handle")
    assert _sym(r, "helper")["kind"] == "function"
    assert _sym(r, "helper")["is_exported"] is False
    import_names = {e["dst_name"] for e in _edges(r, "imports")}
    assert {"fmt", "example.com/pkg/mod"}.issubset(import_names)
    assert _has_edge(r, "calls", "Server.Handle", "fmt.Println")
    assert _has_edge(r, "calls", "Server.Handle", "helper")


def test_rust_trait_impl_use_and_calls():
    src = '''use std::collections::HashMap;
use crate::models::{User, Role as UserRole};

const MAX_ITEMS: usize = 10;

/// A notifier trait.
pub trait Notifier {
    fn notify(&self, msg: &str);
}

/// Sends email.
pub struct EmailNotifier {
    smtp_host: String,
}

impl Notifier for EmailNotifier {
    fn notify(&self, msg: &str) {
        send_email(self.smtp_host.as_str(), msg);
    }
}

impl EmailNotifier {
    pub fn new(host: String) -> Self {
        Self { smtp_host: host }
    }
}

pub enum Status { Ok, Fail }

pub fn run(n: usize) -> usize {
    let x = helper(n);
    x + MAX_ITEMS
}

fn helper(n: usize) -> usize { n + 1 }
'''
    r = cu.parse_file("lib.rs", src)
    assert r["language"] == "rust" and r["parse_error"] == ""
    _assert_contract(r, "lib.rs")
    assert _sym(r, "Notifier")["kind"] == "trait"
    assert _sym(r, "Notifier")["docstring"] == "A notifier trait."
    assert _sym(r, "Notifier.notify")["kind"] == "method"
    assert _sym(r, "EmailNotifier")["kind"] == "struct"
    assert _sym(r, "EmailNotifier")["docstring"] == "Sends email."
    assert _sym(r, "EmailNotifier.notify")["parent_key"] == "EmailNotifier"
    assert _sym(r, "EmailNotifier.new")["is_exported"] is True
    assert _sym(r, "Status")["kind"] == "enum"
    assert _sym(r, "run")["kind"] == "function" and _sym(r, "run")["is_exported"] is True
    assert _sym(r, "helper")["is_exported"] is False
    assert _sym(r, "MAX_ITEMS")["kind"] == "const"
    imports = {e["dst_name"] for e in _edges(r, "imports")}
    assert "std::collections::HashMap" in imports
    assert "crate::models::User" in imports
    assert "crate::models::Role" in imports
    assert _has_edge(r, "implements", "EmailNotifier", "Notifier")
    assert _has_edge(r, "calls", "EmailNotifier.notify", "send_email")
    assert _has_edge(r, "calls", "run", "helper")


def test_java_symbols_imports_inheritance_and_methods():
    src = '''package com.example.app;
import java.util.List;
import static java.lang.Math.max;

/** User service. */
public class UserService extends BaseService implements Runnable {
    private final Repo repo = new Repo();
    public UserService(Repo repo) { this.repo = repo; }
    @Override
    public void run() { repo.loadAll(); }
    public User find(String id) { return repo.find(id); }
    private static class Nested { void go() {} }
}
'''
    r = cu.parse_file("UserService.java", src)
    assert r["language"] == "java" and r["parse_error"] == ""
    _assert_contract(r, "UserService.java")
    cls = _sym(r, "UserService")
    assert cls["kind"] == "class" and cls["docstring"] == "User service."
    assert cls["is_exported"] is True
    assert _sym(r, "UserService.find")["kind"] == "method"
    assert _sym(r, "UserService.run")["is_exported"] is True
    assert _sym(r, "UserService.Nested")["kind"] == "class"
    assert _sym(r, "UserService.Nested")["is_exported"] is False
    imports = {e["dst_name"] for e in _edges(r, "imports")}
    assert {"java.util.List", "java.lang.Math.max"}.issubset(imports)
    assert _has_edge(r, "inherits", "UserService", "BaseService")
    assert _has_edge(r, "implements", "UserService", "Runnable")
    assert _has_edge(r, "calls", "UserService.run", "repo.loadAll")
    assert _has_edge(r, "calls", "UserService.find", "repo.find")


def test_csharp_symbols_using_and_inheritance():
    src = '''using System;
using System.Collections.Generic;

namespace Demo {
    /// <summary>Order service.</summary>
    public class OrderService : BaseService, IDisposable {
        private readonly Repo _repo = new Repo();
        public OrderService(Repo repo) { _repo = repo; }
        public async Task<int> Save(Order order) { return await _repo.Save(order); }
        public void Dispose() { }
    }
}
'''
    r = cu.parse_file("OrderService.cs", src)
    assert r["language"] == "csharp" and r["parse_error"] == ""
    _assert_contract(r, "OrderService.cs")
    cls = _sym(r, "OrderService")
    assert cls["kind"] == "class" and cls["is_exported"] is True
    assert "Order service." in cls["docstring"]
    assert _sym(r, "OrderService.Save")["kind"] == "method"
    assert _sym(r, "OrderService.Dispose")["is_exported"] is True
    imports = {e["dst_name"] for e in _edges(r, "imports")}
    assert {"System", "System.Collections.Generic"}.issubset(imports)
    assert _has_edge(r, "inherits", "OrderService", "BaseService")
    assert _has_edge(r, "implements", "OrderService", "IDisposable")
    assert _has_edge(r, "calls", "OrderService.Save", "_repo.Save")


def test_c_and_cpp_symbols_and_calls():
    c_src = '''#include <stdio.h>
#include "util.h"
#define MAX(a, b) ((a) > (b) ? (a) : (b))

typedef struct Point {
    int x;
    int y;
} Point;

enum Color { RED, GREEN };

static int helper(int x) {
    return x * 2;
}

int add(int a, int b) {
    printf("%d\\n", a);
    return helper(a) + b;
}
'''
    r = cu.parse_file("a.c", c_src)
    assert r["language"] == "c" and r["parse_error"] == ""
    _assert_contract(r, "a.c")
    assert _sym(r, "Point")["kind"] == "struct"
    assert _sym(r, "Color")["kind"] == "enum"
    assert _sym(r, "helper")["kind"] == "function"
    assert _sym(r, "helper")["is_exported"] is False
    assert _sym(r, "add")["kind"] == "function"
    assert _sym(r, "add")["is_exported"] is True
    imports = {e["dst_name"] for e in _edges(r, "imports")}
    assert {"stdio.h", "util.h"}.issubset(imports)
    assert _has_edge(r, "calls", "add", "printf")
    assert _has_edge(r, "calls", "add", "helper")

    cpp_src = '''#include <string>

namespace demo {
// Greeter class.
class Greeter : public Base {
public:
    Greeter(std::string name);
    void greet(const std::string& who) {
        std::cout << name << who << std::endl;
    }
    int count() const { return count_; }
private:
    int count_ = 0;
    std::string name;
};
}
'''
    r = cu.parse_file("greeter.cpp", cpp_src)
    assert r["language"] == "cpp" and r["parse_error"] == ""
    _assert_contract(r, "greeter.cpp")
    cls = _sym(r, "Greeter")
    assert cls["kind"] == "class" and cls["docstring"] == "Greeter class."
    assert _sym(r, "Greeter.Greeter")["kind"] == "method"
    assert _sym(r, "Greeter.greet")["is_exported"] is True
    assert _sym(r, "Greeter.count")["is_exported"] is True
    assert _has_edge(r, "inherits", "Greeter", "Base")
    assert "string" in {e["dst_name"] for e in _edges(r, "imports")}


def test_secret_paths_and_non_secret_exceptions():
    secret = [
        ".env", "config/.env.local", ".env.production", "home/.ssh/config",
        ".ssh/id_rsa", ".ssh/id_ed25519", "deploy/id_rsa", "deploy/id_ed25519.pub",
        ".git/config", ".aws/credentials", "credentials.json", "secrets.json",
        "certs/server.pem", "app/tls.key", "cert.p12", "cert.pfx", "app.keystore",
        ".git-credentials", ".netrc", ".npmrc", ".pypirc",
    ]
    for path in secret:
        assert cu.is_secret_path(path), path
        assert cu.is_secret_path(path.replace("/", "\\")), path
    for path in [
        ".env.example", ".env.sample", ".env.template", ".gitignore",
        ".aws/config", "src/main.py", "README.md", "docs/env.md",
    ]:
        assert not cu.is_secret_path(path), path


def test_ignored_dirs():
    for name in cu.IGNORED_DIRS:
        assert cu.is_ignored_dir(name), name
        assert cu.is_ignored_dir("src/" + name + "/file.py"), name
    assert cu.is_ignored_dir("node_modules") is True
    assert cu.is_ignored_dir("src/node_modules/pkg") is True
    assert cu.is_ignored_dir("src/main.py") is False
    assert cu.is_ignored_dir("") is False
    assert {".git", "node_modules", "__pycache__", ".venv", "dist", "build"}.issubset(
        set(cu.IGNORED_DIRS)
    )


def test_detect_language_case_extensions_and_aliases():
    pairs = {
        "a.py": "python", "A.PY": "python", "a.pyi": "python",
        "a.js": "javascript", "a.jsx": "javascript", "a.mjs": "javascript",
        "a.ts": "typescript", "a.tsx": "typescript",
        "a.go": "go", "a.rs": "rust", "a.java": "java",
        "a.c": "c", "a.h": "c", "a.cpp": "cpp", "a.hpp": "cpp",
        "a.cs": "csharp", "a.kt": "kotlin", "a.rb": "ruby",
        "a.php": "php", "a.swift": "swift", "a.sql": "sql",
        "a.sh": "shell", "a.bash": "shell",
        "a.json": "json", "a.yml": "yaml", "a.md": "markdown",
        "a.unknown": "text", "README": "text",
    }
    for path, language in pairs.items():
        assert cu.detect_language(path) == language, path
    assert cu.detect_language("Dockerfile") == "text"
    assert cu.detect_language("Makefile") == "text"
    for path, alias, expected in [
        ("x.go", "golang", "go"),
        ("x.cpp", "c++", "cpp"),
        ("x.cs", "c#", "csharp"),
        ("x.sh", "bash", "shell"),
    ]:
        assert cu.parse_file(path, "", alias)["language"] == expected
    for ext in (".py", ".js", ".ts", ".go", ".rs", ".java", ".cs", ".c", ".cpp"):
        assert ext in cu.CODE_EXTENSIONS


def test_token_and_signature_limits_on_larger_inputs():
    long_doc = "Документация " * 200
    src = f'''class Big:
    """{long_doc}"""
    def method_{"very_long_name_" * 10}(self, arg):
        """{long_doc}"""
        return helper(arg)

def helper(x):
    return x
'''
    r = cu.parse_file("big.py", src)
    _assert_contract(r, "big.py")
    for s in r["symbols"]:
        assert len(s["signature"]) <= 300
        assert len(s["docstring"]) <= 800
        assert len(s["tokens"].split()) <= 200
    assert _sym(r, "Big")["docstring"].startswith("Документация")


def test_minimal_ruby_php_swift_kotlin_sql_shell_scanners():
    sources = {
        "app.rb": '''require "json"
class User < Base
  def greet
    puts @name
  end
end
''',
        "index.php": '''<?php
use App\\Models\\User;
class Service extends Base {
    public function run() { return helper(); }
}
function helper() { return 1; }
''',
        "App.swift": '''import Foundation
class Greeter: Base {
    func greet() { print("hi") }
}
struct Point { var x: Int }
protocol Repo { func find() }
func helper() -> Int { return 1 }
''',
        "App.kt": '''import kotlin.text.Regex
class Service(val repo: Repo) {
    fun find(id: String): User { return repo.find(id) }
}
fun helper(x: Int) = x + 1
''',
        "schema.sql": '''-- Users table.
CREATE TABLE IF NOT EXISTS public.users (id INTEGER PRIMARY KEY);
CREATE OR REPLACE FUNCTION get_user(uid int) RETURNS int AS $$ SELECT uid $$ LANGUAGE sql;
CREATE VIEW active_users AS SELECT * FROM users;
''',
        "deploy.sh": '''#!/bin/bash
# Deploy helper.
helper() {
  echo hi
}
function build {
  echo build
}
source ./env.sh
''',
    }
    expected = {
        "app.rb": {"User", "User.greet"},
        "index.php": {"Service", "Service.run", "helper"},
        "App.swift": {"Greeter", "Greeter.greet", "Point", "Repo", "helper"},
        "App.kt": {"Service", "Service.find", "helper"},
        "schema.sql": {"users", "get_user", "active_users"},
        "deploy.sh": {"helper", "build"},
    }
    for path, src in sources.items():
        r = cu.parse_file(path, src)
        assert r["parse_error"] == "", path
        _assert_contract(r, path)
        assert expected[path].issubset(_names(r)), (path, _names(r))
    assert _sym(cu.parse_file("schema.sql", sources["schema.sql"]), "users")["kind"] == "class"
    assert _has_edge(cu.parse_file("app.rb", sources["app.rb"]), "inherits", "User", "Base")
    assert _sym(cu.parse_file("deploy.sh", sources["deploy.sh"]), "helper")["docstring"] == "Deploy helper."


def test_module_has_no_database_import_and_parse_file_is_self_contained():
    source = inspect.getsource(cu)
    assert "import anamnesis" not in source
    assert "sqlite3" not in source
    assert callable(cu.parse_file)
    signature = inspect.signature(cu.parse_file)
    assert list(signature.parameters) == ["path", "text", "language"]
    assert signature.parameters["language"].default is None
