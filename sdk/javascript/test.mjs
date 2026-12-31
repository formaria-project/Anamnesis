/**
 * Тесты JavaScript SDK Anamnesis без сети: node sdk/javascript/test.mjs
 *
 * HTTP подменяется mock fetch; коннекторы работают только с временными
 * каталогами в os.tmpdir(). Требуется Node 18+ (используется node:assert,
 * ESM, AbortController, URLSearchParams).
 */

import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, symlink, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { inspect } from "node:util";

import { AnamnesisClient, AnamnesisError } from "./anamnesis.mjs";
import {
  CodeRepoConnector,
  DEFAULT_EXTENSIONS,
  IGNORED_DIRS,
  MemoryDirectoryConnector,
  chunkText,
  isSecretPath,
} from "./connectors.mjs";

const BASE = "http://127.0.0.1:8090";
const TOKEN = "test-secret-token-0123456789";

const tests = [];
function test(name, fn) {
  tests.push({ name, fn });
}

// --- вспомогательное для mock fetch ---------------------------------------

function ok(json, status = 200) {
  return { status, json };
}

function rawResponse(status, raw, statusText = "") {
  return { status, raw, statusText };
}

function makeFetch(...responses) {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const call = {
      url: String(url),
      method: init.method,
      headers: { ...(init.headers || {}) },
      body: init.body === undefined ? undefined : JSON.parse(init.body),
      rawBody: init.body,
      signal: init.signal,
    };
    calls.push(call);
    if (responses.length === 0) {
      throw new Error(`unexpected extra request ${call.method} ${call.url}`);
    }
    const next = responses.shift();
    if (next instanceof Error) throw next;
    if (typeof next === "function") return next(url, init);
    const status = next.status ?? 200;
    const bodyText = next.raw !== undefined
      ? next.raw
      : (next.json === undefined ? "" : JSON.stringify(next.json));
    return {
      ok: status >= 200 && status < 300,
      status,
      statusText: next.statusText ?? "",
      text: async () => bodyText,
    };
  };
  return { fetchImpl, calls };
}

function makeClient(...responses) {
  const { fetchImpl, calls } = makeFetch(...responses);
  const client = new AnamnesisClient({
    baseUrl: `${BASE}///`, token: TOKEN, timeoutMs: 1000, fetchImpl,
  });
  return { client, calls };
}

function queryOf(url) {
  return Object.fromEntries(new URL(url).searchParams.entries());
}

function pathOf(url) {
  return new URL(url).pathname;
}

async function assertRejectsStatus(promise, status, pattern) {
  await assert.rejects(promise, (error) => {
    assert.ok(error instanceof AnamnesisError, `expected AnamnesisError, got ${error}`);
    assert.equal(error.status, status);
    if (pattern) assert.match(error.message, pattern);
    return true;
  });
}

// --- клиент: конструктор, заголовки, кодирование ---------------------------

test("constructor supports options and positional forms; baseUrl normalized; token hidden", () => {
  const { fetchImpl } = makeFetch();
  const a = new AnamnesisClient({ baseUrl: `${BASE}///`, token: TOKEN, timeoutMs: 123, fetchImpl });
  assert.equal(a.baseUrl, BASE);
  assert.equal(a.timeoutMs, 123);
  assert.equal(a.token, undefined);
  const visible = `${String(a)} ${inspect(a)} ${JSON.stringify(a)}`;
  assert.ok(!visible.includes(TOKEN), "token leaked in string/inspect/JSON");
  assert.ok(String(a).includes("***"));
  assert.deepEqual(JSON.parse(JSON.stringify(a)), { baseUrl: BASE, timeoutMs: 123 });

  const b = new AnamnesisClient(`${BASE}/`, TOKEN, { fetchImpl, timeoutMs: 55 });
  assert.equal(b.baseUrl, BASE);
  assert.equal(b.timeoutMs, 55);
  assert.ok(!String(b).includes(TOKEN));

  const c = new AnamnesisClient({ baseUrl: BASE, fetchImpl });
  assert.equal(c.timeoutMs, 30000);
  assert.ok(String(c).includes("token=''"));

  // (baseUrl, { token, ... }) тоже допустим
  const d = new AnamnesisClient(BASE, { token: TOKEN, fetchImpl, timeoutMs: 77 });
  assert.equal(d.timeoutMs, 77);
  assert.ok(String(d).includes("***"));
  assert.ok(!String(d).includes(TOKEN));

  assert.throws(() => new AnamnesisClient(), TypeError);
  assert.throws(() => new AnamnesisClient({}), TypeError);
  assert.throws(() => new AnamnesisClient({ baseUrl: "   ", fetchImpl }), TypeError);
  assert.throws(() => new AnamnesisClient({ baseUrl: BASE, fetchImpl: "nope" }), TypeError);
  assert.throws(() => new AnamnesisClient({ baseUrl: BASE, timeoutMs: -1, fetchImpl }), TypeError);
  assert.throws(() => new AnamnesisClient({ baseUrl: BASE, timeoutMs: Number.NaN, fetchImpl }), TypeError);
});

test("health without token: GET /health, no auth/content-type headers", async () => {
  const { fetchImpl, calls } = makeFetch(ok({ ok: true, facts: 3 }));
  const client = new AnamnesisClient({ baseUrl: BASE, fetchImpl });
  assert.deepEqual(await client.health(), { ok: true, facts: 3 });
  const call = calls[0];
  assert.equal(call.method, "GET");
  assert.equal(call.url, `${BASE}/health`);
  assert.equal(call.body, undefined);
  assert.equal(call.rawBody, undefined);
  assert.equal(call.headers.Accept, "application/json");
  assert.equal(call.headers.Authorization, undefined);
  assert.equal(call.headers["X-Context-Token"], undefined);
  assert.equal(call.headers["Content-Type"], undefined);
  assert.ok(call.signal instanceof AbortSignal);
  assert.equal(call.signal.aborted, false);
});

test("auth headers on all requests; Content-Type only with body", async () => {
  const { client, calls } = makeClient(ok({ ok: true, id: 1 }), ok({ ok: true }));
  await client.remember("hello");
  const post = calls[0];
  assert.equal(post.headers["X-Context-Token"], TOKEN);
  assert.equal(post.headers.Authorization, `Bearer ${TOKEN}`);
  assert.equal(post.headers["Content-Type"], "application/json");
  assert.equal(post.headers.Accept, "application/json");

  await client.health();
  const get = calls[1];
  assert.equal(get.headers["Content-Type"], undefined);
  assert.equal(get.body, undefined);
  assert.equal(get.headers["X-Context-Token"], TOKEN);
  assert.equal(get.headers.Authorization, `Bearer ${TOKEN}`);
  assert.ok(!JSON.stringify(calls).includes("User-Agent")); // JS ничего лишнего не шлёт
});

test("query encoding: Cyrillic, spaces, &, %, booleans, null/undefined skipped", async () => {
  const { client, calls } = makeClient(ok({ items: [] }));
  const original = "карта память & 100%";
  await client.recall(original, {
    limit: 5, budget: 1200, as_of: "2026-01-01T00:00:00", empty: null,
    missing: undefined, layers: true, some_flag: false,
  });
  const url = calls[0].url;
  assert.equal(pathOf(url), "/recall");
  assert.ok(!url.includes(" "));
  assert.ok(!url.includes("карта"));
  assert.equal(queryOf(url).q, original);
  assert.equal(queryOf(url).limit, "5");
  assert.equal(queryOf(url).budget, "1200");
  assert.equal(queryOf(url).layers, "true");
  assert.equal(queryOf(url).some_flag, "false");
  assert.ok(!Object.hasOwn(queryOf(url), "empty"));
  assert.ok(!Object.hasOwn(queryOf(url), "missing"));
  assert.ok(url.startsWith(`${BASE}/recall?`));
});

test("empty and whitespace responses become {}; json-only mock works", async () => {
  const { client } = makeClient(
    rawResponse(200, ""), rawResponse(204, "   \n"), ok({}),
  );
  assert.deepEqual(await client.health(), {});
  assert.deepEqual(await client.stats(), {});
  assert.deepEqual(await client.graphStats(), {});

  const fetchImpl = async () => ({
    status: 200, statusText: "OK", json: async () => ({ ok: true, viaJson: true }),
  });
  const jsonOnly = new AnamnesisClient({ baseUrl: BASE, fetchImpl });
  assert.deepEqual(await jsonOnly.health(), { ok: true, viaJson: true });
});

test("invalid JSON on 2xx raises AnamnesisError(null) with scrubbed snippet", async () => {
  const { client } = makeClient(rawResponse(200, `<html>oops ${TOKEN}</html>`));
  await assert.rejects(client.health(), (error) => {
    assert.ok(error instanceof AnamnesisError);
    assert.equal(error.status, null);
    assert.match(error.message, /invalid JSON/);
    assert.ok(error.payload.includes("<html>"));
    assert.ok(!String(error.payload).includes(TOKEN));
    assert.ok(String(error.payload).includes("***"));
    return true;
  });
});

// --- клиент: память --------------------------------------------------------

test("remember defaults, custom fields, extras and object form", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, id: 10, action: "inserted" }),
    ok({ ok: true, id: 11 }),
    ok({ ok: true, id: 12 }),
  );
  const result = await client.remember("PSU450 тянет одну карту ~180 Вт");
  assert.equal(result.id, 10);
  assert.equal(calls[0].method, "POST");
  assert.equal(pathOf(calls[0].url), "/remember");
  assert.deepEqual(calls[0].body, {
    text: "PSU450 тянет одну карту ~180 Вт",
    topic: "general", kind: "fact", tags: "", source: "sdk", pinned: false,
  });

  await client.remember("решение", {
    topic: "infra/power", kind: "constraint", tags: "power gpu",
    source: "unit-test", pinned: true, ttl_days: 30, priority: 90,
    expires_at: null, other: undefined,
  });
  const body = calls[1].body;
  assert.equal(body.text, "решение");
  assert.equal(body.topic, "infra/power");
  assert.equal(body.kind, "constraint");
  assert.equal(body.tags, "power gpu");
  assert.equal(body.source, "unit-test");
  assert.equal(body.pinned, true);
  assert.equal(body.ttl_days, 30);
  assert.equal(body.priority, 90);
  assert.ok(!Object.hasOwn(body, "expires_at"));
  assert.ok(!Object.hasOwn(body, "other"));

  await client.remember({ text: "объектом", topic: "docs", custom: 5 });
  assert.deepEqual(calls[2].body, {
    text: "объектом", topic: "docs", kind: "fact", tags: "", source: "sdk",
    pinned: false, custom: 5,
  });
});

test("rememberBulk wraps items, copies them and validates input", async () => {
  const items = [
    { text: "one", topic: "docs" },
    { text: "two", topic: "docs", kind: "document", source_path: "a.md" },
  ];
  const { client, calls } = makeClient(ok({ ok: true, count: 2, items: [{ id: 1 }, { id: 2 }] }));
  const result = await client.rememberBulk(items);
  assert.equal(result.count, 2);
  assert.equal(calls[0].method, "POST");
  assert.equal(pathOf(calls[0].url), "/remember_bulk");
  assert.deepEqual(calls[0].body, { items });
  assert.equal(calls[0].headers["Content-Type"], "application/json");

  for (const bad of ["oops", { text: "x" }, [1], [null], [[]]]) {
    // eslint-disable-next-line no-await-in-loop
    await assert.rejects(() => client.rememberBulk(bad), TypeError);
  }
  assert.equal(calls.length, 1);
});

test("recall accepts query string, params object and object form", async () => {
  const { client, calls } = makeClient(
    ok({ context: "", items: [] }),
    ok({ context: "kw", items: [] }),
    ok({ context: "obj", items: [] }),
    ok({ context: "fresh", items: [] }),
  );
  await client.recall();
  assert.deepEqual(queryOf(calls[0].url), { q: "" });
  await client.recall("kw", { limit: 3 });
  assert.deepEqual(queryOf(calls[1].url), { q: "kw", limit: "3" });
  await client.recall({ q: "obj", limit: 2, layers: true });
  assert.deepEqual(queryOf(calls[2].url), { q: "obj", limit: "2", layers: "true" });
  await client.recall("", { q: "fresh", budget: 400, flag: false });
  assert.deepEqual(queryOf(calls[3].url), { q: "fresh", budget: "400", flag: "false" });
});

test("feedback posts id and verdict forms", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, id: 7, verdict: "useful" }),
    ok({ ok: true, id: 7, verdict: "wrong" }),
    ok({ ok: true, id: 8, verdict: "useful" }),
  );
  await client.feedback(7);
  assert.equal(calls[0].method, "POST");
  assert.equal(pathOf(calls[0].url), "/feedback");
  assert.deepEqual(calls[0].body, { id: 7, verdict: "useful" });
  await client.feedback(7, "wrong");
  assert.deepEqual(calls[1].body, { id: 7, verdict: "wrong" });
  await client.feedback({ id: 8, verdict: "useful" });
  assert.deepEqual(calls[2].body, { id: 8, verdict: "useful" });
});

test("factHistory builds path and context_lines", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, versions: [] }),
    ok({ ok: true }),
    ok({ ok: true }),
  );
  assert.deepEqual(await client.factHistory(42), { ok: true, versions: [] });
  assert.equal(calls[0].method, "GET");
  assert.equal(pathOf(calls[0].url), "/fact/42/history");
  assert.deepEqual(queryOf(calls[0].url), { context_lines: "2" });

  await client.factHistory(7, 0);
  assert.equal(pathOf(calls[1].url), "/fact/7/history");
  assert.deepEqual(queryOf(calls[1].url), { context_lines: "0" });

  await client.factHistory(1, { context_lines: 4 });
  assert.equal(pathOf(calls[2].url), "/fact/1/history");
  assert.deepEqual(queryOf(calls[2].url), { context_lines: "4" });
});

test("context returns string, contextResponse returns dict", async () => {
  const { client, calls } = makeClient(
    ok({ context: "Помню всё", tokens: 12, items: [] }),
    ok({ context: "", pinned_only: true }),
    ok({ context: null }),
  );
  assert.equal(await client.context(), "Помню всё");
  assert.deepEqual(queryOf(calls[0].url), { budget: "800" });
  assert.deepEqual(await client.contextResponse(400), { context: "", pinned_only: true });
  assert.deepEqual(queryOf(calls[1].url), { budget: "400" });
  assert.equal(await client.context(), "");
});

test("forget supports id, topic, object forms and surfaces server 400", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, deleted: 1 }), ok({ ok: true, deleted: 2 }),
    ok({ ok: true, deleted: 3 }), ok({ ok: true, deleted: 4 }),
    ok({ detail: "give id or topic" }, 400),
  );
  assert.equal((await client.forget(7)).deleted, 1);
  assert.equal(calls[0].method, "DELETE");
  assert.equal(pathOf(calls[0].url), "/forget");
  assert.deepEqual(queryOf(calls[0].url), { id: "7" });
  await client.forget(null, "docs/old");
  assert.deepEqual(queryOf(calls[1].url), { topic: "docs/old" });
  assert.equal(calls[1].body, undefined);
  await client.forget({ id: 5 });
  assert.deepEqual(queryOf(calls[2].url), { id: "5" });
  await client.forget({ topic: "docs" });
  assert.deepEqual(queryOf(calls[3].url), { topic: "docs" });
  await assertRejectsStatus(client.forget(), 400, /give id or topic/);
  assert.deepEqual(queryOf(calls[4].url), {});
});

test("memory scopes: remember extras, recall filters/metadata, memories, forget, expire", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, id: 1 }),
    ok({ context: "", items: [] }),
    ok({ ok: true, count: 0, items: [], next_cursor: "" }),
    ok({ ok: true, count: 0, items: [], next_cursor: "c2" }),
    ok({ ok: true, dry_run: true }),
    ok({ ok: true, deleted: 0 }),
  );
  await client.remember("факт", {
    agent_id: "alpha", episode_id: "ep", metadata: { env: "prod", n: 5 },
  });
  assert.equal(calls[0].method, "POST");
  assert.equal(calls[0].body.agent_id, "alpha");
  assert.equal(calls[0].body.episode_id, "ep");
  assert.deepEqual(calls[0].body.metadata, { env: "prod", n: 5 });

  await client.recall("q", {
    agent_id: "alpha", episode_id: "ep", kind: "fact",
    tags: ["red", "blue"], source: "agent", created_from: "2026-01-01",
    metadata: { env: "prod", n: 5, flag: true, s: "true", none: null },
  });
  assert.equal(pathOf(calls[1].url), "/recall");
  let search = new URL(calls[1].url).searchParams;
  assert.equal(search.get("agent_id"), "alpha");
  assert.equal(search.get("episode_id"), "ep");
  assert.equal(search.get("kind"), "fact");
  assert.deepEqual(search.getAll("tags"), ["red", "blue"]);
  // JSON-типы: строка "true" остаётся строкой, null передаётся явно.
  assert.equal(search.get("metadata.env"), '"prod"');
  assert.equal(search.get("metadata.n"), "5");
  assert.equal(search.get("metadata.flag"), "true");
  assert.equal(search.get("metadata.s"), '"true"');
  assert.equal(search.get("metadata.none"), "null");

  const page = await client.memories({
    limit: 2, agent_id: "alpha", tags: ["a", "b"],
    metadata: { env: "prod" },
  });
  assert.equal(page.next_cursor, "");
  assert.equal(pathOf(calls[2].url), "/memories");
  search = new URL(calls[2].url).searchParams;
  assert.equal(search.get("limit"), "2");
  assert.equal(search.get("agent_id"), "alpha");
  assert.deepEqual(search.getAll("tags"), ["a", "b"]);
  assert.equal(search.get("metadata.env"), '"prod"');
  assert.equal(search.has("cursor"), false);
  await client.memories({ limit: 3, cursor: "c1", include_superseded: true });
  assert.deepEqual(queryOf(calls[3].url), {
    limit: "3", cursor: "c1", include_superseded: "true",
  });

  await client.expire({
    kinds: "tool", days: 3, limit: 10, dry_run: true,
    agent_id: "alpha", episode_id: "ep",
  });
  assert.equal(calls[4].method, "POST");
  assert.equal(pathOf(calls[4].url), "/expire");
  assert.deepEqual(queryOf(calls[4].url), {
    kinds: "tool", days: "3", limit: "10", dry_run: "true",
    agent_id: "alpha", episode_id: "ep",
  });

  await client.forget({ agent_id: "alpha", episode_id: "ep", dry_run: true });
  assert.equal(calls[5].method, "DELETE");
  assert.equal(pathOf(calls[5].url), "/forget");
  assert.deepEqual(queryOf(calls[5].url), {
    agent_id: "alpha", episode_id: "ep", dry_run: "true",
  });
  await assert.rejects(
    client.recall("q", { metadata: { nested: { x: 1 } } }), TypeError);
  await assert.rejects(
    client.recall("q", { metadata: { bad: Number.NaN } }), TypeError);
});

test("stats is GET /stats", async () => {
  const payload = { ok: true, facts: 5, pinned: 1, topics: [["docs", 3]] };
  const { client, calls } = makeClient(ok(payload));
  assert.deepEqual(await client.stats(), payload);
  assert.equal(calls[0].method, "GET");
  assert.equal(calls[0].url, `${BASE}/stats`);
});

// --- клиент: граф, код, платформа ------------------------------------------

test("graph methods: paths, query params, booleans, object options", async () => {
  const { client, calls } = makeClient(
    ...Array.from({ length: 14 }, () => ok({ ok: true })),
  );
  await client.graphSearch("power", 5);
  await client.graphSearch("Иван", { limit: 7, kind: "person" });
  await client.graphNode(42);
  await client.graphNode("fact:7");
  await client.graphNeighbors(42);
  await client.graphNeighbors(42, { hops: 2, limit: 10, directed: true, relation: "uses" });
  await client.graphPath(1, 2);
  await client.graphPath(1, 2, { maxHops: 3, directed: true, relation: "related" });
  await client.graphFacts(42);
  await client.graphFacts(42, { limit: 7, includeInvalid: true });
  await client.graphStats();
  await client.conflicts();
  await client.conflicts("resolved", 5);
  await client.conflicts(null);

  assert.equal(calls.length, 14);
  assert.ok(calls.every((call) => call.method === "GET"));
  assert.equal(pathOf(calls[0].url), "/graph/search");
  assert.deepEqual(queryOf(calls[0].url), { q: "power", limit: "5" });
  assert.deepEqual(queryOf(calls[1].url), { q: "Иван", limit: "7", kind: "person" });
  assert.equal(pathOf(calls[2].url), "/graph/node/42");
  assert.equal(pathOf(calls[3].url), "/graph/node/fact%3A7");
  assert.equal(pathOf(calls[4].url), "/graph/neighbors");
  assert.deepEqual(queryOf(calls[4].url), {
    id: "42", hops: "1", limit: "50", directed: "false",
  });
  assert.deepEqual(queryOf(calls[5].url), {
    id: "42", hops: "2", limit: "10", directed: "true", relation: "uses",
  });
  assert.equal(pathOf(calls[6].url), "/graph/path");
  assert.deepEqual(queryOf(calls[6].url), {
    src: "1", dst: "2", max_hops: "4", directed: "false",
  });
  assert.deepEqual(queryOf(calls[7].url), {
    src: "1", dst: "2", max_hops: "3", directed: "true", relation: "related",
  });
  assert.equal(pathOf(calls[8].url), "/graph/facts");
  assert.deepEqual(queryOf(calls[8].url), { id: "42", limit: "50" });
  assert.deepEqual(queryOf(calls[9].url), { id: "42", limit: "7", include_invalid: "true" });
  assert.equal(calls[10].url, `${BASE}/graph/stats`);
  assert.equal(pathOf(calls[11].url), "/conflicts");
  assert.deepEqual(queryOf(calls[11].url), { status: "open", limit: "20" });
  assert.deepEqual(queryOf(calls[12].url), { status: "resolved", limit: "5" });
  assert.deepEqual(queryOf(calls[13].url), { limit: "20" });
});

test("code methods: index body, all navigation endpoints, delete", async () => {
  const { client, calls } = makeClient(
    ...Array.from({ length: 21 }, () => ok({ ok: true })),
  );
  const files = [{ path: "app.py", text: "def f():\n    return 1\n" }];
  await client.codeIndex("repo", files);
  assert.deepEqual(calls[0].body, { repo: "repo", files, prune: false });
  assert.ok(!Object.hasOwn(calls[0].body, "force"));
  assert.equal(calls[0].method, "POST");
  assert.equal(pathOf(calls[0].url), "/code/index");
  assert.equal(calls[0].headers["Content-Type"], "application/json");
  await client.codeIndex("repo", files, true, true);
  assert.deepEqual(calls[1].body, { repo: "repo", files, prune: true, force: true });
  await client.codeIndex("repo", []);
  assert.deepEqual(calls[2].body.files, []);

  await client.codeRepos();
  await client.codeStatus();
  await client.codeOutline("repo");
  await client.codeOutline("repo", "src/app.py");
  await client.codeSearch("repo", "parse");
  await client.codeSearch("repo", "parse", { kind: "function", limit: 5 });
  await client.codeDefinition("repo", "parse");
  await client.codeDefinition("repo", "parse", { path: "src/app.py", limit: 3 });
  await client.codeReferences("repo", { symbolId: "sym_1" });
  await client.codeReferences("repo", "parse", null, "src/app.py", 7);
  await client.codeReferences("repo", "parse", "sym_1");
  await client.codeCallgraph("repo", "parse");
  await client.codeCallgraph("repo", "parse", { path: "src/app.py", direction: "out", depth: 3 });
  await client.codeImpact("repo", "parse");
  await client.codeImpact("repo", "parse", { path: "src/app.py", depth: 4, limit: 20 });
  await client.codeContext("repo", "where token checked");
  await client.codeContext("repo", "where token checked", 500);
  await client.codeDeleteRepo("repo");

  assert.equal(calls.length, 21);
  assert.equal(calls[3].url, `${BASE}/code/repos`);
  assert.equal(calls[4].url, `${BASE}/code/status`);
  assert.equal(pathOf(calls[5].url), "/code/outline");
  assert.deepEqual(queryOf(calls[5].url), { repo: "repo" });
  assert.deepEqual(queryOf(calls[6].url), { repo: "repo", path: "src/app.py" });
  assert.equal(pathOf(calls[7].url), "/code/search");
  assert.deepEqual(queryOf(calls[7].url), { repo: "repo", q: "parse", limit: "20" });
  assert.deepEqual(queryOf(calls[8].url), {
    repo: "repo", q: "parse", kind: "function", limit: "5",
  });
  assert.equal(pathOf(calls[9].url), "/code/definition");
  assert.deepEqual(queryOf(calls[9].url), { repo: "repo", name: "parse", limit: "10" });
  assert.deepEqual(queryOf(calls[10].url), {
    repo: "repo", name: "parse", path: "src/app.py", limit: "3",
  });
  assert.equal(pathOf(calls[11].url), "/code/references");
  assert.deepEqual(queryOf(calls[11].url), {
    repo: "repo", symbol_id: "sym_1", limit: "50",
  });
  assert.deepEqual(queryOf(calls[12].url), {
    repo: "repo", name: "parse", path: "src/app.py", limit: "7",
  });
  assert.deepEqual(queryOf(calls[13].url), {
    repo: "repo", symbol_id: "sym_1", name: "parse", limit: "50",
  });
  assert.equal(pathOf(calls[14].url), "/code/callgraph");
  assert.deepEqual(queryOf(calls[14].url), {
    repo: "repo", symbol: "parse", direction: "both", depth: "2",
  });
  assert.deepEqual(queryOf(calls[15].url), {
    repo: "repo", symbol: "parse", path: "src/app.py", direction: "out", depth: "3",
  });
  assert.equal(pathOf(calls[16].url), "/code/impact");
  assert.deepEqual(queryOf(calls[16].url), {
    repo: "repo", symbol: "parse", depth: "2", limit: "100",
  });
  assert.deepEqual(queryOf(calls[17].url), {
    repo: "repo", symbol: "parse", path: "src/app.py", depth: "4", limit: "20",
  });
  assert.equal(pathOf(calls[18].url), "/code/context");
  assert.deepEqual(queryOf(calls[18].url), {
    repo: "repo", q: "where token checked", budget: "800",
  });
  assert.deepEqual(queryOf(calls[19].url), {
    repo: "repo", q: "where token checked", budget: "500",
  });
  assert.equal(calls[20].method, "DELETE");
  assert.equal(pathOf(calls[20].url), "/code/repo");
  assert.deepEqual(queryOf(calls[20].url), { name: "repo" });
  assert.equal(calls[20].body, undefined);

  await assert.rejects(() => client.codeIndex("repo", "oops"), TypeError);
  await assert.rejects(() => client.codeIndex("repo", [1]), TypeError);
  await assert.rejects(() => client.codeIndex("repo", { path: "a" }), TypeError);
  assert.equal(calls.length, 21);
});

test("platform methods: whoami, tenants, tokens", async () => {
  const { client, calls } = makeClient(
    ...Array.from({ length: 15 }, () => ok({ ok: true })),
  );
  await client.whoami();
  await client.listTenants();
  await client.createTenant("acme");
  await client.createTenant("acme", "Acme Corp");
  await client.updateTenant("acme", { name: "Acme Corp", status: "suspended" });
  await client.updateTenant("a/b c", { status: "active", name: undefined });
  await client.createToken();
  await client.createToken({
    tenant: "acme", name: "ci", role: "viewer",
    scopes: ["read", "code:search"], expiresAt: "2027-01-01T00:00:00Z",
  });
  await client.createToken("acme", "ci", null, null, null);
  await client.listTokens();
  await client.listTokens({ tenant: "acme", includeRevoked: true });
  await client.listTokens("acme", true);
  await client.createToken({ tenant: "acme", name: "ci", expires_at: "E" });
  await client.listTokens({ tenant: "acme", include_revoked: true });
  await client.revokeToken("tok/2 x");

  assert.equal(calls.length, 15);
  assert.equal(calls[0].url, `${BASE}/platform/whoami`);
  assert.equal(calls[1].url, `${BASE}/platform/tenants`);
  assert.equal(calls[2].method, "POST");
  assert.equal(pathOf(calls[2].url), "/platform/tenants");
  assert.deepEqual(calls[2].body, { slug: "acme" });
  assert.deepEqual(calls[3].body, { slug: "acme", name: "Acme Corp" });
  assert.equal(calls[4].method, "PATCH");
  assert.equal(pathOf(calls[4].url), "/platform/tenants/acme");
  assert.deepEqual(calls[4].body, { name: "Acme Corp", status: "suspended" });
  assert.equal(pathOf(calls[5].url), "/platform/tenants/a%2Fb%20c");
  assert.deepEqual(calls[5].body, { status: "active" });

  assert.equal(calls[6].method, "POST");
  assert.equal(pathOf(calls[6].url), "/platform/tokens");
  assert.deepEqual(calls[6].body, { role: "editor" });
  assert.deepEqual(calls[7].body, {
    tenant: "acme", name: "ci", role: "viewer",
    scopes: ["read", "code:search"], expires_at: "2027-01-01T00:00:00Z",
  });
  assert.deepEqual(calls[8].body, { tenant: "acme", name: "ci" });
  assert.equal(calls[9].method, "GET");
  assert.equal(pathOf(calls[9].url), "/platform/tokens");
  assert.deepEqual(queryOf(calls[9].url), { include_revoked: "false" });
  assert.deepEqual(queryOf(calls[10].url), { tenant: "acme", include_revoked: "true" });
  assert.deepEqual(queryOf(calls[11].url), { tenant: "acme", include_revoked: "true" });
  assert.deepEqual(calls[12].body, { tenant: "acme", name: "ci", role: "editor", expires_at: "E" });
  assert.deepEqual(queryOf(calls[13].url), { tenant: "acme", include_revoked: "true" });
  assert.equal(calls[14].method, "DELETE");
  assert.equal(pathOf(calls[14].url), "/platform/tokens/tok%2F2%20x");
  assert.equal(calls[14].body, undefined);
});

test("extraction policy and platform policy methods", async () => {
  const { client, calls } = makeClient(
    ...Array.from({ length: 7 }, () => ok({ ok: true })),
  );
  await client.get_extraction_policy();
  await client.getPlatformPolicy();
  await client.getPlatformPolicy("team", "support");
  await client.get_platform_policy({ scope: "profile", id: "alice" });
  await client.list_platform_policy_versions({
    scope: "team", id: "support", limit: 10,
  });
  await client.put_platform_policy(
    { include: ["deploy"], categories: [{ name: "runbook" }] },
    { scope: "tenant", id: "default", expectedVersion: 0 },
  );
  await client.putPlatformPolicy({ enabled: false });
  await assert.rejects(() => client.putPlatformPolicy(["bad"]), TypeError);

  assert.equal(calls.length, 7);
  assert.equal(calls[0].method, "GET");
  assert.equal(calls[0].url, `${BASE}/policy/extraction`);
  assert.equal(calls[1].url, `${BASE}/platform/policy`);
  assert.deepEqual(queryOf(calls[2].url), { scope: "team", id: "support" });
  assert.deepEqual(queryOf(calls[3].url), { scope: "profile", id: "alice" });
  assert.equal(calls[4].method, "GET");
  assert.equal(pathOf(calls[4].url), "/platform/policy/versions");
  assert.deepEqual(queryOf(calls[4].url), {
    scope: "team", id: "support", limit: "10",
  });
  assert.equal(calls[5].method, "PUT");
  assert.equal(pathOf(calls[5].url), "/platform/policy");
  assert.deepEqual(calls[5].body, {
    policy: { include: ["deploy"], categories: [{ name: "runbook" }] },
    scope: "tenant", id: "default", expected_version: 0,
  });
  assert.deepEqual(calls[6].body, { policy: { enabled: false } });
});

test("team header and team/profile platform methods", async () => {
  const { fetchImpl, calls } = makeFetch(
    ...Array.from({ length: 14 }, () => ok({ ok: true })),
  );
  const client = new AnamnesisClient({
    baseUrl: `${BASE}///`, token: TOKEN, team: " Acme ", fetchImpl,
  });
  assert.equal(client.team, "acme");
  assert.deepEqual(JSON.parse(JSON.stringify(client)), {
    baseUrl: BASE, timeoutMs: 30000, team: "acme",
  });
  await client.listTeams();
  await client.createTeam("acme", "Acme");
  await client.createTeam("plain");
  await client.getTeam("a/b c");
  await client.updateTeam("acme", { name: "ACME", status: "disabled" });
  await client.listProfiles();
  await client.createProfile("alice", "Alice", "acme", "editor");
  await client.createProfile("bob");
  await client.updateProfile("alice", { status: "disabled" });
  await client.listTeamMembers("acme");
  await client.addTeamMember("acme", "carol", "reader");
  await client.updateTeamMember("acme", "carol", "editor");
  await client.removeTeamMember("acme", "carol");
  await client.createToken({ profile: "alice", name: "laptop", role: "editor" });

  assert.equal(calls.length, 14);
  assert.equal(pathOf(calls[0].url), "/platform/teams");
  assert.deepEqual(calls[1].body, { slug: "acme", name: "Acme" });
  assert.deepEqual(calls[2].body, { slug: "plain" });
  assert.equal(pathOf(calls[3].url), "/platform/teams/a%2Fb%20c");
  assert.equal(calls[4].method, "PATCH");
  assert.deepEqual(calls[4].body, { name: "ACME", status: "disabled" });
  assert.equal(pathOf(calls[5].url), "/platform/profiles");
  assert.deepEqual(calls[6].body, {
    slug: "alice", name: "Alice", team: "acme", role: "editor",
  });
  assert.deepEqual(calls[7].body, { slug: "bob" });
  assert.equal(calls[8].method, "PATCH");
  assert.equal(pathOf(calls[8].url), "/platform/profiles/alice");
  assert.deepEqual(calls[8].body, { status: "disabled" });
  assert.equal(pathOf(calls[9].url), "/platform/teams/acme/members");
  assert.equal(calls[10].method, "POST");
  assert.deepEqual(calls[10].body, { profile: "carol", role: "reader" });
  assert.equal(calls[11].method, "PATCH");
  assert.equal(pathOf(calls[11].url), "/platform/teams/acme/members/carol");
  assert.deepEqual(calls[11].body, { role: "editor" });
  assert.equal(calls[12].method, "DELETE");
  assert.equal(pathOf(calls[12].url), "/platform/teams/acme/members/carol");
  assert.deepEqual(calls[13].body, {
    profile: "alice", name: "laptop", role: "editor",
  });
  assert.ok(calls.every((call) => call.headers["X-Context-Team"] === "acme"));

  const { client: plain, calls: plainCalls } = makeClient(ok({ items: [] }));
  await plain.recall("x");
  assert.equal(plainCalls[0].headers["X-Context-Team"], undefined);
  assert.throws(() => new AnamnesisClient(
    { baseUrl: BASE, team: 42, fetchImpl }), TypeError);
});

test("snake_case aliases cover Python SDK method names", async () => {
  const aliases = [
    "remember_bulk", "get_extraction_policy", "fact_history", "context_response",
    "graph_search", "graph_node",
    "graph_neighbors", "graph_path", "graph_facts", "graph_stats",
    "code_index", "code_repos", "code_status", "code_outline", "code_search",
    "code_definition", "code_references", "code_callgraph", "code_impact",
    "code_context", "code_delete_repo", "list_tenants", "get_platform_policy",
    "list_platform_policy_versions", "put_platform_policy", "create_tenant",
    "update_tenant", "create_token", "list_tokens", "revoke_token",
    "list_teams", "create_team", "get_team", "update_team", "list_profiles",
    "create_profile", "update_profile", "list_team_members",
    "add_team_member", "update_team_member", "remove_team_member",
  ];
  const { client, calls } = makeClient(
    ...Array.from({ length: 9 }, () => ok({ ok: true })),
  );
  for (const alias of aliases) assert.equal(typeof client[alias], "function", alias);
  assert.equal(client.fact_history, client.factHistory);
  for (const name of ["remember", "recall", "context", "forget", "stats", "health",
    "conflicts", "whoami"]) {
    assert.equal(typeof client[name], "function", name);
  }
  assert.equal(typeof client.codeCallGraph, "function");
  assert.equal(typeof client.whoAmI, "function");
  await client.remember_bulk([{ text: "a" }]);
  await client.context_response(123);
  await client.graph_neighbors(7, 2, 5, true, "rel");
  await client.graph_search("q", 3);
  await client.code_search("r", "query");
  await client.code_delete_repo("r");
  await client.create_token({ name: "n" });
  await client.list_tokens("acme", true);
  await client.revoke_token("id");

  assert.equal(calls.length, 9);
  assert.deepEqual(calls[0].body, { items: [{ text: "a" }] });
  assert.deepEqual(queryOf(calls[1].url), { budget: "123" });
  assert.deepEqual(queryOf(calls[2].url), {
    id: "7", hops: "2", limit: "5", directed: "true", relation: "rel",
  });
  assert.deepEqual(queryOf(calls[3].url), { q: "q", limit: "3" });
  assert.deepEqual(queryOf(calls[4].url), { repo: "r", q: "query", limit: "20" });
  assert.equal(calls[5].method, "DELETE");
  assert.deepEqual(queryOf(calls[5].url), { name: "r" });
  assert.deepEqual(calls[6].body, { name: "n", role: "editor" });
  assert.deepEqual(queryOf(calls[7].url), { tenant: "acme", include_revoked: "true" });
  assert.equal(calls[8].method, "DELETE");
  assert.equal(pathOf(calls[8].url), "/platform/tokens/id");
});

// --- клиент: ошибки и таймауты ---------------------------------------------

test("AnamnesisError formats status and detail", () => {
  const plain = new AnamnesisError(null, "request timed out after 30ms");
  assert.equal(plain.status, null);
  assert.equal(plain.detail, "request timed out after 30ms");
  assert.equal(plain.message, "request timed out after 30ms");
  assert.equal(plain.payload, null);
  assert.ok(plain instanceof Error);
  const http = new AnamnesisError(404, "no such fact", { detail: "no such fact" });
  assert.equal(http.status, 404);
  assert.equal(http.detail, "no such fact");
  assert.equal(http.message, "HTTP 404: no such fact");
  assert.deepEqual(http.payload, { detail: "no such fact" });
});

test("HTTP errors: FastAPI detail string/list/dict, error/message keys, empty/non-JSON bodies", async () => {
  const { client, calls } = makeClient(
    ok({ detail: "no such fact" }, 404),
    ok({ detail: [{ loc: ["body", "text"], msg: "Field required", type: "missing" }] }, 422),
    ok({ detail: { code: "bad_scope", scope: "code" } }, 403),
    ok({ error: "missing id" }, 400),
    ok({ message: "wrong topic" }, 400),
    rawResponse(500, "", "Internal Server Error"),
    rawResponse(502, "bad gateway from proxy"),
    ok({ other: "no known key" }, 418),
  );

  await assert.rejects(client.graphNode(999), (error) => {
    assert.ok(error instanceof AnamnesisError);
    assert.equal(error.status, 404);
    assert.equal(error.detail, "no such fact");
    assert.equal(error.message, "HTTP 404: no such fact");
    assert.deepEqual(error.payload, { detail: "no such fact" });
    assert.ok(!String(error).includes(TOKEN));
    return true;
  });

  await assert.rejects(client.remember(""), (error) => {
    assert.equal(error.status, 422);
    assert.match(error.detail, /Field required/);
    assert.match(error.detail, /missing/);
    assert.match(error.message, /^HTTP 422:/);
    assert.deepEqual(error.payload, {
      detail: [{ loc: ["body", "text"], msg: "Field required", type: "missing" }],
    });
    return true;
  });

  await assert.rejects(client.codeRepos(), (error) => {
    assert.equal(error.status, 403);
    assert.match(error.detail, /bad_scope/);
    assert.match(error.detail, /code/);
    return true;
  });
  await assertRejectsStatus(client.health(), 400, /missing id/);
  await assertRejectsStatus(client.health(), 400, /wrong topic/);

  await assert.rejects(client.health(), (error) => {
    assert.equal(error.status, 500);
    assert.equal(error.detail, "Internal Server Error");
    assert.equal(error.message, "HTTP 500: Internal Server Error");
    assert.equal(error.payload, null);
    return true;
  });
  await assert.rejects(client.health(), (error) => {
    assert.equal(error.status, 502);
    assert.equal(error.detail, "bad gateway from proxy");
    assert.equal(error.payload, "bad gateway from proxy");
    return true;
  });
  await assert.rejects(client.health(), (error) => {
    assert.equal(error.status, 418);
    assert.match(error.detail, /other/);
    return true;
  });
  assert.equal(calls.length, 8);
});

test("token is scrubbed from HTTP error messages and nested payload", async () => {
  const { client } = makeClient(ok({
    detail: `rejected token ${TOKEN}`,
    echo: { headers: { "X-Context-Token": TOKEN }, items: [`a ${TOKEN}`] },
  }, 401));
  await assert.rejects(client.whoami(), (error) => {
    assert.equal(error.status, 401);
    const visible = `${String(error)} ${inspect(error)} ${JSON.stringify(error.payload)}`;
    assert.ok(!visible.includes(TOKEN), "token leaked in error");
    assert.ok(visible.includes("***"));
    assert.equal(error.payload.echo.items[0], "a ***");
    return true;
  });
});

test("network errors and non-Abort exceptions become AnamnesisError(null)", async () => {
  const { client } = makeClient(
    new TypeError(`fetch failed for ${TOKEN}`),
    new Error("boom"),
  );
  await assert.rejects(client.health(), (error) => {
    assert.ok(error instanceof AnamnesisError);
    assert.equal(error.status, null);
    assert.match(error.message, /network error: TypeError/);
    assert.match(error.message, /fetch failed/);
    assert.ok(!String(error).includes(TOKEN));
    assert.ok(String(error).includes("***"));
    assert.equal(error.payload, null);
    return true;
  });
  await assert.rejects(client.health(), (error) => {
    assert.equal(error.status, null);
    assert.match(error.message, /request failed: Error: boom/);
    return true;
  });
});

test("timeout fires even when fetchImpl ignores AbortSignal; signal is aborted", async () => {
  let aborted = false;
  const fetchImpl = async (_url, init) => {
    init.signal.addEventListener("abort", () => { aborted = true; });
    return new Promise(() => {}); // никогда не завершается и не слушает abort
  };
  const client = new AnamnesisClient({
    baseUrl: BASE, token: TOKEN, timeoutMs: 25, fetchImpl,
  });
  const started = Date.now();
  await assert.rejects(client.health(), (error) => {
    assert.ok(error instanceof AnamnesisError);
    assert.equal(error.status, null);
    assert.match(error.message, /request timed out after 25ms/);
    return true;
  });
  const elapsed = Date.now() - started;
  assert.ok(elapsed >= 15, `timeout fired too early: ${elapsed}ms`);
  assert.ok(elapsed < 3000, `timeout took too long: ${elapsed}ms`);
  assert.equal(aborted, true);
});

test("timeout works when fetchImpl rejects with AbortError on abort", async () => {
  const fetchImpl = async (_url, init) => new Promise((_resolve, reject) => {
    init.signal.addEventListener("abort", () => {
      const error = new Error("The operation was aborted");
      error.name = "AbortError";
      reject(error);
    });
  });
  const client = new AnamnesisClient({
    baseUrl: BASE, token: TOKEN, timeoutMs: 20, fetchImpl,
  });
  await assert.rejects(client.health(), (error) => {
    assert.ok(error instanceof AnamnesisError);
    assert.equal(error.status, null);
    assert.match(error.message, /request timed out after 20ms/);
    return true;
  });
});

test("timer is cleared after a successful request (signal is not aborted later)", async () => {
  const { fetchImpl, calls } = makeFetch(ok({ ok: true }));
  const client = new AnamnesisClient({
    baseUrl: BASE, token: TOKEN, timeoutMs: 30, fetchImpl,
  });
  assert.deepEqual(await client.health(), { ok: true });
  await new Promise((resolve) => { setTimeout(resolve, 70); });
  assert.equal(calls[0].signal.aborted, false);
});

// --- клиент: профиль, таймлайн и MemFS --------------------------------------

test("profile and timeline methods build REST requests and snake_case aliases", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, version: 1 }), ok({ ok: true }), ok({ ok: true, items: [] }),
    ok({ ok: true, deleted: 2 }), ok({ ok: true, id: 8 }), ok({ ok: true, items: [] }),
    ok({ ok: true, action: "updated" }), ok({ ok: true, deleted: 1 }),
  );
  await client.profileSlotSet("user", "name", "Иван", {
    kind: "string", confidence: 0.9, sourceFactId: 7,
  });
  assert.equal(pathOf(calls[0].url), "/profile/slot");
  assert.deepEqual(calls[0].body, {
    topic: "user", sub_topic: "name", value: "Иван", kind: "string",
    confidence: 0.9, source_fact_id: 7,
  });
  await client.profileSlotGet("user", "name");
  assert.deepEqual(queryOf(calls[1].url), { topic: "user", sub_topic: "name" });
  await client.profileList({ topicPrefix: "user", limit: 10, order: "desc" });
  assert.deepEqual(queryOf(calls[2].url), {
    limit: "10", order: "desc", topic_prefix: "user",
  });
  await client.profileClear("", true);
  assert.equal(pathOf(calls[3].url), "/profile");
  assert.deepEqual(queryOf(calls[3].url), { all: "true" });
  await client.timelineAdd({
    occurredAt: "2026-03-01", title: "Событие", factIds: [3], dedupeKey: "ev-1",
  });
  assert.equal(pathOf(calls[4].url), "/timeline");
  assert.deepEqual(calls[4].body, {
    occurred_at: "2026-03-01", title: "Событие", detail: "", fact_ids: [3],
    dedupe_key: "ev-1",
  });
  await client.timelineList({
    from: "2026-01-01", to: "2026-12-31", topicPrefix: "a", factId: 3,
  });
  assert.deepEqual(queryOf(calls[5].url), {
    limit: "50", order: "desc", from: "2026-01-01", to: "2026-12-31",
    topic_prefix: "a", fact_id: "3",
  });
  await client.timelineUpdate(8, { title: "Новое", factIds: [], topic: "" });
  assert.equal(pathOf(calls[6].url), "/timeline/event");
  assert.deepEqual(queryOf(calls[6].url), { id: "8" });
  assert.deepEqual(calls[6].body, { title: "Новое", topic: "", fact_ids: [] });
  await client.timelineDelete(8);
  assert.deepEqual(queryOf(calls[7].url), { id: "8" });
  // snake_case-алиасы указывают на те же функции
  assert.equal(client.profile_slot_get, client.profileSlotGet);
  assert.equal(client.timeline_add, client.timelineAdd);
  assert.equal(client.profile_get, client.profileGet);
  assert.equal(typeof client.profile_list, "function");
});

test("MemFS methods: write/read/import JSON and binary export", async () => {
  const { client, calls } = makeClient(
    ok({ ok: true, action: "created", rev: 1 }),
    ok({ ok: true, content: "x" }),
    ok({ ok: true, action: "noop" }),
    ok({ ok: true, action: "deleted" }),
    ok({ ok: true, files: {} }),
  );
  await client.memfsWrite("topics/a.md", "текст", {
    baseRev: 2, message: "msg",
  });
  assert.equal(pathOf(calls[0].url), "/memfs/file");
  assert.equal(queryOf(calls[0].url).path, "topics/a.md");
  assert.deepEqual(calls[0].body, {
    content: "текст", force: false, base_rev: 2, message: "msg",
  });
  await client.memfsRead("topics/a.md", 3);
  assert.deepEqual(queryOf(calls[1].url), { path: "topics/a.md", rev: "3" });
  await client.memfsImport(
    [{ path: "topics/b.md", content: "y" }],
    { mode: "replace", baseCommit: 4, dryRun: true },
  );
  assert.equal(pathOf(calls[2].url), "/memfs/import");
  assert.deepEqual(calls[2].body, {
    files: [{ path: "topics/b.md", content: "y" }], mode: "replace",
    force: false, dry_run: true, base_commit: 4,
  });
  await client.memfsDelete("topics/c.md", { baseRev: 1, message: "gone" });
  assert.equal(calls[3].method, "DELETE");
  assert.equal(queryOf(calls[3].url).base_rev, "1");
  await client.memfsExport("json", "all");
  assert.equal(pathOf(calls[4].url), "/memfs/export");
  assert.deepEqual(queryOf(calls[4].url), { format: "json", scope: "all" });
  // Бинарный экспорт использует #requestRaw и не пытается парсить tar как JSON.
  const payload = new TextEncoder().encode("fake-tar-bytes");
  const binaryClient = new AnamnesisClient({
    baseUrl: BASE,
    token: TOKEN,
    timeoutMs: 1000,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      headers: new Headers({
        "Content-Type": "application/gzip",
        "Content-Disposition": 'attachment; filename="memfs-default.git.tar.gz"',
        "X-Memfs-Commit": "12",
        "X-Memfs-Tree-Hash": "abc",
      }),
      arrayBuffer: async () => payload.buffer.slice(0),
    }),
  });
  const bin = await binaryClient.memfsExport("git-bare-tar");
  assert.equal(bin.filename, "memfs-default.git.tar.gz");
  assert.equal(bin.content_type, "application/gzip");
  assert.equal(bin.commit, "12");
  assert.equal(bin.tree_hash, "abc");
  assert.deepEqual([...bin.data], [...payload]);
  assert.equal(client.memfs_read, client.memfsRead);
  assert.equal(client.memfs_write, client.memfsWrite);
});

// --- коннекторы: вспомогательное -------------------------------------------

const createdDirs = [];
async function makeTmp(prefix = "anamnesis-sdk-") {
  const dir = await mkdtemp(path.join(os.tmpdir(), prefix));
  createdDirs.push(dir);
  return dir;
}

async function writeTree(root, files) {
  for (const [rel, content] of Object.entries(files)) {
    const target = path.join(root, ...rel.split("/"));
    // eslint-disable-next-line no-await-in-loop
    await mkdir(path.dirname(target), { recursive: true });
    // eslint-disable-next-line no-await-in-loop
    await writeFile(target, content);
  }
}

class FakeCodeClient {
  constructor() {
    this.calls = [];
  }

  async codeIndex(repo, files, prune = false, force = false) {
    this.calls.push({
      repo,
      files: files.map((file) => ({ ...file })),
      prune,
      force,
    });
    return { ok: true, repo, indexed: files.length };
  }
}

class FakeMemoryClient {
  constructor() {
    this.batches = [];
    this.nextId = 1;
  }

  async rememberBulk(items) {
    const batch = items.map((item) => ({ ...item }));
    this.batches.push(batch);
    const results = batch.map(() => ({ id: this.nextId++, action: "inserted" }));
    return { ok: true, count: batch.length, items: results };
  }
}

// --- коннекторы: CodeRepoConnector -----------------------------------------

test("connector constants match parser contract", () => {
  const expected = [
    "py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "go", "rs", "java",
    "c", "h", "cc", "cpp", "cxx", "hpp", "hh", "cs", "kt", "kts", "rb",
    "php", "swift", "sql", "sh", "bash", "zsh", "json", "yml", "yaml", "md",
  ];
  assert.deepEqual([...DEFAULT_EXTENSIONS].sort(), expected.sort());
  assert.equal(DEFAULT_EXTENSIONS.length, 31);
  for (const ignored of [".git", "node_modules", "vendor", ".venv", "venv",
    "dist", "build", "__pycache__", "target"]) {
    assert.ok(IGNORED_DIRS.has(ignored), ignored);
  }
});

test("isSecretPath: secrets and safe examples", () => {
  const secrets = [
    ".env", ".env.local", ".env.production", ".env.example.local", ".env.example.py",
    ".env.secret", "sub/.env", "sub/.env.staging",
    "server.pem", "certs/server.PEM", "tls.key", "private/id_rsa",
    "keys/id_rsa.pub", "id_ed25519", "id_ed25519_sk", "id_ecdsa", "id_dsa",
    "credentials.json", "sub/secrets.json", "config/credentials.json",
    ".npmrc", ".pypirc", ".netrc", ".git-credentials", "home/.npmrc",
    "home/.ssh/config", "home/.ssh/known_hosts", "home/.ssh/id_custom",
    "home/.aws/credentials", "sub/.aws/credentials", ".aws/credentials",
    "home\\.ssh\\config", "sub\\.aws\\credentials",
  ];
  for (const secret of secrets) assert.equal(isSecretPath(secret), true, secret);
  const safe = [
    ".env.example", ".env.sample", ".env.template", "sub/.env.example",
    ".env.local.example", "README.md", "src/app.py", "environment.py",
    "credentials.py", "secrets.md", "home/.aws/config", "keys/public.json",
    "docs/environment.md", "secrets/readme.md",
  ];
  for (const item of safe) assert.equal(isSecretPath(item), false, item);
});

test("CodeRepoConnector.collect: sorted posix paths, UTF-8, default/custom extensions, repo name", async () => {
  const root = await makeTmp();
  const files = {
    "src/b.py": "# привет\nprint('ёж')\n",
    "src/a.ts": "export const x = 1;\n",
    "README.md": "# Документация\n",
    "deploy/config.yml": "service: anamnesis\n",
    "data.json": '{"ok": true}\n',
    "app.jsx": "export default function App() { return null; }\n",
    "deep/nested/main.go": "package main\n",
    "src/UP.PY": "# верхний регистр расширения\n",
    "notes.txt": "not code\n",
    "image.png": Buffer.from([0x89, 0x50, 0x4e, 0x47, 0, 0]),
    Makefile: "all:\n\techo hi\n",
  };
  await writeTree(root, files);

  const connector = new CodeRepoConnector(root);
  assert.equal(connector.repo, path.basename(root));
  assert.equal(connector.root, path.resolve(root));
  const collected = await connector.collect();
  const paths = collected.map((item) => item.path);
  assert.deepEqual(paths, [
    "README.md", "app.jsx", "data.json", "deep/nested/main.go",
    "deploy/config.yml", "src/UP.PY", "src/a.ts", "src/b.py",
  ]);
  assert.ok(paths.every((item) => !item.includes("\\")));
  for (const item of collected) assert.deepEqual(Object.keys(item).sort(), ["path", "text"]);
  const byPath = Object.fromEntries(collected.map((item) => [item.path, item.text]));
  assert.equal(byPath["src/b.py"], files["src/b.py"]);
  assert.ok(byPath["src/b.py"].includes("привет"));
  assert.equal(byPath["README.md"], "# Документация\n");
  assert.equal(byPath["notes.txt"], undefined);
  assert.equal(byPath["image.png"], undefined);
  assert.equal(byPath["Makefile"], undefined);

  assert.equal(new CodeRepoConnector(root, { repo: "custom-name" }).repo, "custom-name");
  assert.equal(new CodeRepoConnector(root, "positional-repo").repo, "positional-repo");

  // пользовательские расширения заменяют набор по умолчанию
  const extRoot = await makeTmp();
  await writeTree(extRoot, {
    "a.FOO": "upper foo\n", "b.foo": "lower foo\n", "c.py": "py\n",
    "d.bar": "bar\n", README: "no extension\n", "e.md": "md\n",
  });
  const custom = new CodeRepoConnector(extRoot, { extensions: [".FOO", "bar"] });
  assert.deepEqual((await custom.collect()).map((item) => item.path), ["a.FOO", "b.foo", "d.bar"]);
  const extless = new CodeRepoConnector(extRoot, { extensions: [""] });
  assert.deepEqual((await extless.collect()).map((item) => item.path), ["README"]);
  const none = new CodeRepoConnector(extRoot, { extensions: [] });
  assert.deepEqual(await none.collect(), []);
});

test("CodeRepoConnector skips ignored directories at any depth", async () => {
  const root = await makeTmp();
  const files = { "keep.py": "keep\n", "src/ok.py": "ok\n", "build_tools/ok.py": "ok\n" };
  for (const ignored of IGNORED_DIRS) {
    files[`${ignored}/file.py`] = "ignored\n";
    files[`sub/${ignored}/nested.py`] = "ignored\n";
  }
  await writeTree(root, files);
  const paths = (await new CodeRepoConnector(root).collect()).map((item) => item.path);
  assert.deepEqual(paths, ["build_tools/ok.py", "keep.py", "src/ok.py"]);
});

test("CodeRepoConnector skips NUL, too-large files; replaces invalid UTF-8", async () => {
  const root = await makeTmp();
  await writeTree(root, {
    "small.py": "x = 1\n",
    "nul.py": Buffer.from("x = 1\u0000\n", "utf8"),
    "big.py": "y".repeat(101),
    "exact.py": "z".repeat(100),
    "invalid_utf8.py": Buffer.from([0x78, 0x20, 0x3d, 0x20, 0x27, 0xff, 0x27, 0x0a]),
  });
  const connector = new CodeRepoConnector(root, { maxFileBytes: 100 });
  const files = Object.fromEntries(
    (await connector.collect()).map((item) => [item.path, item.text]),
  );
  assert.deepEqual(Object.keys(files).sort(), ["exact.py", "invalid_utf8.py", "small.py"]);
  assert.equal(files["exact.py"], "z".repeat(100));
  assert.ok(files["invalid_utf8.py"].includes("\ufffd"));

  const noLimit = new CodeRepoConnector(root, { maxFileBytes: 1_000_000 });
  const noLimitPaths = (await noLimit.collect()).map((item) => item.path);
  assert.ok(noLimitPaths.includes("big.py"));
  assert.ok(!noLimitPaths.includes("nul.py"));
});

test("CodeRepoConnector does not follow symlinks (when available)", async () => {
  const root = await makeTmp();
  const outside = await makeTmp();
  await writeTree(root, { "real.py": "REAL = 1\n" });
  await writeTree(outside, { "secret.py": "OUTSIDE_SECRET = 1\n" });
  let fileLinked = true;
  let dirLinked = true;
  try {
    await symlink(path.join(outside, "secret.py"), path.join(root, "link.py"), "file");
  } catch {
    fileLinked = false;
  }
  try {
    await symlink(outside, path.join(root, "linked_dir"), "dir");
  } catch {
    dirLinked = false;
  }
  const collected = await new CodeRepoConnector(root).collect();
  assert.deepEqual(collected.map((item) => item.path), ["real.py"]);
  assert.ok(!collected[0].text.includes("OUTSIDE"));
  if (!fileLinked && !dirLinked) {
    // Windows без прав на symlink: правило проверено только для обычных файлов.
    assert.equal(collected.length, 1);
  }
});

test("CodeRepoConnector excludes: directory name, basename glob, relative path", async () => {
  const root = await makeTmp();
  await writeTree(root, {
    "src/app.py": "app\n",
    "generated/x.py": "generated\n",
    "lib/generated/y.py": "nested generated\n",
    "generated_code/ok.py": "ok\n",
    "web/app.min.js": "min\n",
    "web/app.js": "js\n",
    "docs/private/secret.py": "private\n",
    "docs/public/ok.py": "public\n",
    "other/app.min.js": "min\n",
  });
  const connector = new CodeRepoConnector(root, {
    excludes: ["generated", "*.min.js", "docs/private"],
  });
  assert.deepEqual((await connector.collect()).map((item) => item.path), [
    "docs/public/ok.py", "generated_code/ok.py", "src/app.py", "web/app.js",
  ]);
  const onlyGenerated = new CodeRepoConnector(root, { excludes: "generated" });
  const paths = (await onlyGenerated.collect()).map((item) => item.path);
  assert.ok(!paths.includes("generated/x.py"));
  assert.ok(paths.includes("generated_code/ok.py"));
});

test("CodeRepoConnector skips secret files before extension allowlist", async () => {
  const root = await makeTmp();
  await writeTree(root, {
    "keep.py": "KEEP = 1\n",
    "keep.md": "# keep\n",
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
    ".env.example": "TOKEN=\n",
    ".env.sample": "TOKEN=\n",
    ".env.template": "TOKEN=\n",
    ".env.local.example": "TOKEN=\n",
  });
  const connector = new CodeRepoConnector(root, {
    extensions: [
      "", "py", "md", "json", "example", "sample", "template", "local",
      "production", "pem", "key", "pub", "ssh", "aws", "npmrc",
    ],
  });
  const collected = await connector.collect();
  assert.deepEqual(collected.map((item) => item.path), [
    ".env.example", ".env.local.example", ".env.sample", ".env.template",
    "keep.md", "keep.py",
  ]);
  for (const item of collected) assert.ok(!item.text.toLowerCase().includes("secret"));
});

test("CodeRepoConnector payload/sync: one request, prune flag, repo default", async () => {
  const root = await makeTmp();
  await writeTree(root, { "b.py": "B = 2\n", "a.py": "A = 1\n", "c.py": "C = 3\n" });
  const connector = new CodeRepoConnector(root, { repo: "service-a" });
  const payload = await connector.payload();
  assert.deepEqual(Object.keys(payload).sort(), ["files", "prune", "repo"]);
  assert.equal(payload.repo, "service-a");
  assert.equal(payload.prune, true);
  assert.deepEqual(payload.files.map((item) => item.path), ["a.py", "b.py", "c.py"]);
  assert.equal((await connector.payload(false)).prune, false);

  const client = new FakeCodeClient();
  const result = await connector.sync(client, true);
  assert.equal(result.indexed, 3);
  assert.equal(client.calls.length, 1);
  assert.equal(client.calls[0].repo, "service-a");
  assert.deepEqual(client.calls[0].files, payload.files);
  assert.equal(client.calls[0].prune, true);
  assert.equal(client.calls[0].force, false);
  await connector.sync(client, false);
  assert.equal(client.calls.length, 2);
  assert.equal(client.calls[1].prune, false);

  const defaultClient = new FakeCodeClient();
  await new CodeRepoConnector(root).sync(defaultClient);
  assert.equal(defaultClient.calls[0].repo, path.basename(root));

  // запасной путь: клиент только со snake_case-методом code_index
  const snakeCalls = [];
  const snakeClient = {
    async code_index(repo, files, prune = false) {
      snakeCalls.push({ repo, files, prune });
      return { ok: true, indexed: files.length };
    },
  };
  assert.equal((await connector.sync(snakeClient, false)).indexed, 3);
  assert.equal(snakeCalls.length, 1);
  assert.equal(snakeCalls[0].repo, "service-a");
  assert.equal(snakeCalls[0].prune, false);
});

test("CodeRepoConnector maxFiles raises before network; binary files don't count", async () => {
  const root = await makeTmp();
  await writeTree(root, { "a.py": "a\n", "b.py": "b\n", "c.py": "c\n" });
  const connector = new CodeRepoConnector(root, { maxFiles: 2 });
  await assert.rejects(connector.collect(), (error) => {
    assert.match(error.message, /too many files/);
    assert.match(error.message, /maxFiles=2/);
    return true;
  });
  await assert.rejects(connector.payload(), /too many files/);
  const client = new FakeCodeClient();
  await assert.rejects(connector.sync(client), /too many files/);
  await assert.rejects(connector.syncBatched(client, false), /too many files/);
  assert.equal(client.calls.length, 0);

  const okConnector = new CodeRepoConnector(root, { maxFiles: 3 });
  assert.deepEqual(
    (await okConnector.collect()).map((item) => item.path), ["a.py", "b.py", "c.py"],
  );

  const rootWithBinary = await makeTmp();
  await writeTree(rootWithBinary, {
    "a.py": "a\n", "b.py": "b\n", "nul.py": Buffer.from("x\u0000", "utf8"),
  });
  const paths = (await new CodeRepoConnector(rootWithBinary, { maxFiles: 2 }).collect())
    .map((item) => item.path);
  assert.deepEqual(paths, ["a.py", "b.py"]);
});

test("CodeRepoConnector syncBatched: batches, unsafe prune, empty repo", async () => {
  const root = await makeTmp();
  const files = {};
  for (let index = 0; index < 5; index += 1) files[`f${index}.py`] = `x = ${index}\n`;
  await writeTree(root, files);

  const connector = new CodeRepoConnector(root, { batchFiles: 2 });
  const client = new FakeCodeClient();
  const results = await connector.syncBatched(client, false);
  assert.equal(results.length, 3);
  assert.equal(client.calls.length, 3);
  assert.deepEqual(client.calls.map((call) => call.files.length), [2, 2, 1]);
  assert.deepEqual(
    client.calls.flatMap((call) => call.files.map((item) => item.path)),
    ["f0.py", "f1.py", "f2.py", "f3.py", "f4.py"],
  );
  assert.ok(client.calls.every((call) => call.prune === false));

  const client2 = new FakeCodeClient();
  await assert.rejects(connector.syncBatched(client2, true), /prune=true/);
  assert.equal(client2.calls.length, 0);

  const single = new CodeRepoConnector(root, { batchFiles: 5 });
  const client3 = new FakeCodeClient();
  const oneResult = await single.syncBatched(client3, true);
  assert.equal(oneResult.length, 1);
  assert.equal(client3.calls.length, 1);
  assert.equal(client3.calls[0].prune, true);
  assert.equal(client3.calls[0].files.length, 5);

  const empty = await makeTmp();
  const emptyConnector = new CodeRepoConnector(empty);
  const client4 = new FakeCodeClient();
  assert.deepEqual(await emptyConnector.syncBatched(client4, false), []);
  assert.equal(client4.calls.length, 0);
  const client5 = new FakeCodeClient();
  const cleanup = await emptyConnector.syncBatched(client5, true);
  assert.equal(cleanup.length, 1);
  assert.deepEqual(client5.calls[0].files, []);
  assert.equal(client5.calls[0].prune, true);
});

test("CodeRepoConnector constructor validation and empty repository", async () => {
  const base = await makeTmp();
  assert.throws(() => new CodeRepoConnector(path.join(base, "missing")), /not a directory/);
  const filePath = path.join(base, "file.py");
  await writeFile(filePath, "x = 1\n");
  assert.throws(() => new CodeRepoConnector(filePath), /not a directory/);
  await assert.rejects(async () => new CodeRepoConnector(base, { maxFiles: 0 }), RangeError);
  await assert.rejects(async () => new CodeRepoConnector(base, { batchFiles: 0 }), RangeError);
  await assert.rejects(async () => new CodeRepoConnector(base, { maxFileBytes: -1 }), RangeError);

  const empty = await makeTmp();
  const connector = new CodeRepoConnector(empty);
  assert.deepEqual(await connector.collect(), []);
  assert.deepEqual(await connector.payload(), {
    repo: path.basename(empty), files: [], prune: true,
  });
  const client = new FakeCodeClient();
  const result = await connector.sync(client);
  assert.equal(result.indexed, 0);
  assert.equal(client.calls.length, 1);
  assert.deepEqual(client.calls[0].files, []);
});

// --- коннекторы: chunkText --------------------------------------------------

test("chunkText: empty/short/trimming", () => {
  assert.deepEqual(chunkText("", 10), []);
  assert.deepEqual(chunkText("   \n\n\t\n", 10), []);
  assert.deepEqual(chunkText("короткий текст", 100), ["короткий текст"]);
  assert.deepEqual(chunkText("  leading and trailing  \n", 100), ["  leading and trailing"]);
});

test("chunkText: packs paragraphs, exact limit, long paragraphs and hard splits", () => {
  const text = ["A".repeat(10), "B".repeat(10), "C".repeat(10)].join("\n\n");
  const chunks = chunkText(text, 25);
  assert.deepEqual(chunks, [`${"A".repeat(10)}\n\n${"B".repeat(10)}`, "C".repeat(10)]);
  assert.ok(chunks.every((chunk) => chunk.length <= 25));

  const exact = `${"A".repeat(10)}\n\n${"B".repeat(13)}`;
  assert.deepEqual(chunkText(exact, 25), [exact]);

  const long = `first line\nsecond line\n\n${"X".repeat(70)}\nshort`;
  assert.deepEqual(chunkText(long, 30), [
    "first line\nsecond line",
    "X".repeat(30),
    "X".repeat(30),
    `${"X".repeat(10)}\nshort`,
  ]);
  assert.deepEqual(chunkText("abcdefghij", 4), ["abcd", "efgh", "ij"]);
});

test("chunkText: CRLF normalization, content preservation, unicode and surrogate safety", () => {
  const original = `Первый абзац.\r\n\r\nВторой абзац.\r\nТретья строка.\r\n\r\n${"ё".repeat(50)}`;
  const chunks = chunkText(original, 20);
  assert.ok(chunks.every((chunk) => chunk.length > 0 && chunk.length <= 20));
  assert.ok(chunks.every((chunk) => !chunk.includes("\r")));
  assert.equal(chunks[0], "Первый абзац.");
  const joined = chunks.join("\n");
  for (const word of ["Первый абзац.", "Второй абзац.", "Третья строка."]) {
    assert.ok(joined.includes(word), word);
  }
  assert.equal(chunks.join("").split("ё").length - 1, 50);
  assert.deepEqual(chunkText("a\r\nb\r\n\r\nc", 3), chunkText("a\nb\n\nc", 3));

  const unicode = `${"😀".repeat(5)} Привет`;
  const small = chunkText(unicode, 7);
  assert.ok(small.every((chunk) => chunk.length > 0 && chunk.length <= 7));
  // суррогатные пары не разрезаны: каждый чанк — валидная строка без lone surrogate
  for (const chunk of small) {
    assert.ok(!/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/.test(chunk), "lone high surrogate");
    assert.ok(!/(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(chunk), "lone low surrogate");
  }
  assert.equal(small.join(""), unicode);
  assert.deepEqual(chunkText("abcdef", 1), ["a", "b", "c", "d", "e", "f"]);
});

test("chunkText validates arguments", () => {
  for (const bad of [0, -1, 1.5, Number.NaN, "10", null, false, true]) {
    assert.throws(() => chunkText("text", bad), RangeError, String(bad));
  }
  assert.throws(() => chunkText(Buffer.from("bytes"), 10), TypeError);
});

// --- коннекторы: MemoryDirectoryConnector -----------------------------------

test("MemoryDirectoryConnector: chunks, provenance, skip rules, batching and summary", async () => {
  const root = await makeTmp("anamnesis-docs-");
  await writeTree(root, {
    "docs/a.md": `${"A".repeat(25)}\n\n${"B".repeat(25)}\n\n${"C".repeat(25)}\n`,
    "docs/c.MD": "upper extension\n",
    "docs/nested/.hidden.md": "hidden note\n",
    "docs/sub/b.txt": `line1\nline2\n\n${"Ж".repeat(80)}\n`,
    "docs/skip.py": "print('not a doc')\n",
    "docs/empty.md": "",
    "docs/blank.md": "\n\n   \n\t\n",
    "docs/bin.md": Buffer.from("binary\u0000payload\n", "utf8"),
    "docs/id_rsa.md": "TOP SECRET KEY\n",
    "docs/.env.md": "TOP SECRET ENV\n",
    ".git/hooks.md": "hidden git\n",
    "node_modules/pkg/README.md": "hidden node module\n",
    "vendor/lib/readme.md": "hidden vendor\n",
    "build/out.md": "hidden build\n",
    "docs/.env.example": "not markdown\n",
  });
  const client = new FakeMemoryClient();
  const connector = new MemoryDirectoryConnector(client, root, {
    topic: "docs", extensions: [".md", ".txt"], maxChars: 60,
    source: "connector-files", batchSize: 2,
  });
  const items = await connector.collect();
  assert.equal(client.batches.length, 0); // collect() не ходит в сеть
  assert.deepEqual(items.map((item) => item.source_path), [
    ...Array(2).fill("docs/a.md"), "docs/c.MD", "docs/nested/.hidden.md",
    ...Array(3).fill("docs/sub/b.txt"),
  ]);
  assert.deepEqual(items.map((item) => item.source_line), [1, 5, 1, 1, 1, 4, 4]);
  assert.deepEqual(items.map((item) => item.text), [
    `${"A".repeat(25)}\n\n${"B".repeat(25)}`,
    "C".repeat(25),
    "upper extension",
    "hidden note",
    "line1\nline2",
    "Ж".repeat(60),
    "Ж".repeat(20),
  ]);
  for (const item of items) {
    assert.ok(item.text.length > 0 && item.text.length <= 60);
    assert.equal(item.topic, "docs");
    assert.equal(item.source, "connector-files");
    assert.equal(item.kind, "document");
    assert.ok(!item.source_path.includes("\\"));
    assert.ok(Number.isInteger(item.source_line) && item.source_line >= 1);
  }
  const visible = items.map((item) => item.text).join("\n");
  for (const forbidden of ["TOP SECRET", "hidden git", "hidden node module",
    "hidden vendor", "hidden build", "not a doc"]) {
    assert.ok(!visible.includes(forbidden), forbidden);
  }
  assert.ok(items.every((item) => !item.source_path.endsWith("id_rsa.md")));
  assert.ok(items.every((item) => !item.source_path.includes("/.env.")));

  const summary = await connector.sync();
  assert.equal(summary.files, 4);
  assert.equal(summary.chunks, 7);
  assert.equal(summary.batches, 4);
  assert.equal(summary.remembered, 7);
  assert.equal(summary.topic, "docs");
  assert.equal(summary.source, "connector-files");
  assert.equal(summary.responses.length, 4);
  assert.deepEqual(client.batches.map((batch) => batch.length), [2, 2, 2, 1]);
  assert.deepEqual(client.batches.flat(), items);
  assert.deepEqual(
    summary.responses.flatMap((response) => response.items.map((entry) => entry.id)),
    [1, 2, 3, 4, 5, 6, 7],
  );
});

test("MemoryDirectoryConnector: custom positional options, kind and batchSize", async () => {
  const root = await makeTmp("anamnesis-docs-");
  await writeTree(root, {
    "one.md": `Первый документ.\n\n${"a".repeat(30)}\n`,
    "two.md": "Второй документ.\n",
    "three.txt": "Текстовый файл.\n",
    "four.rst": "Не поддерживается по умолчанию.\n",
  });
  const client = new FakeMemoryClient();
  const connector = new MemoryDirectoryConnector(
    client, root, "my/topic", [".md"], 20, "my-source", 1, "note",
  );
  assert.deepEqual(await connector.collect(), [
    { text: "Первый документ.", topic: "my/topic", kind: "note", source: "my-source", source_path: "one.md", source_line: 1 },
    { text: "a".repeat(20), topic: "my/topic", kind: "note", source: "my-source", source_path: "one.md", source_line: 3 },
    { text: "a".repeat(10), topic: "my/topic", kind: "note", source: "my-source", source_path: "one.md", source_line: 3 },
    { text: "Второй документ.", topic: "my/topic", kind: "note", source: "my-source", source_path: "two.md", source_line: 1 },
  ]);
  const summary = await connector.sync();
  assert.equal(summary.files, 2);
  assert.equal(summary.chunks, 4);
  assert.equal(summary.batches, 4);
  assert.equal(summary.remembered, 4);
  assert.deepEqual(client.batches.map((batch) => batch.length), [1, 1, 1, 1]);
  assert.ok(client.batches.every((batch) => batch[0].text.length <= 20));
});

test("MemoryDirectoryConnector: unicode/newlines and invalid UTF-8", async () => {
  const root = await makeTmp("anamnesis-docs-");
  await writeTree(root, {
    "unicode.md": `Привет, мир!\r\n\r\n${"😀".repeat(5)}\r\n\r\nхвост`,
    "bad.md": Buffer.from([0x6f, 0x6b, 0x20, 0xff, 0x20, 0x62, 0x61, 0x64, 0x0a]),
  });
  const client = new FakeMemoryClient();
  const connector = new MemoryDirectoryConnector(client, root, {
    topic: "uni", extensions: [".md"], maxChars: 25,
  });
  const all = await connector.collect();
  const unicodeItems = all.filter((item) => item.source_path === "unicode.md");
  assert.deepEqual(unicodeItems.map((item) => item.text), [
    `Привет, мир!\n\n${"😀".repeat(5)}`,
    "хвост",
  ]);
  assert.deepEqual(unicodeItems.map((item) => item.source_line), [1, 5]);
  assert.ok(unicodeItems.every((item) => !item.text.includes("\r")));
  assert.ok(!unicodeItems.map((item) => item.text).join("").includes("\ufffd"));
  const badItems = all.filter((item) => item.source_path === "bad.md");
  assert.equal(badItems.length, 1);
  assert.ok(badItems[0].text.includes("\ufffd"));
  assert.ok(badItems[0].text.startsWith("ok "));
});

test("MemoryDirectoryConnector: empty dir, validation, default extensions, snake_case client", async () => {
  const empty = await makeTmp("anamnesis-docs-");
  const client = new FakeMemoryClient();
  const emptyConnector = new MemoryDirectoryConnector(client, empty);
  assert.deepEqual(await emptyConnector.collect(), []);
  assert.deepEqual(await emptyConnector.sync(), {
    files: 0, chunks: 0, batches: 0, remembered: 0,
    topic: "docs", source: "connector-files", responses: [],
  });
  assert.equal(client.batches.length, 0);

  assert.throws(() => new MemoryDirectoryConnector(client, path.join(empty, "missing")), /not a directory/);
  const filePath = path.join(empty, "file.md");
  await writeFile(filePath, "x");
  assert.throws(() => new MemoryDirectoryConnector(client, filePath), /not a directory/);
  assert.throws(() => new MemoryDirectoryConnector(client, empty, { maxChars: 0 }), RangeError);
  assert.throws(() => new MemoryDirectoryConnector(client, empty, { maxChars: true }), RangeError);
  assert.throws(() => new MemoryDirectoryConnector(client, empty, { batchSize: 0 }), RangeError);
  assert.throws(() => new MemoryDirectoryConnector(client, empty, { batchSize: 1.5 }), RangeError);

  const root = await makeTmp("anamnesis-docs-");
  await writeTree(root, {
    "readme.md": "# Readme\n", "guide.txt": "Guide\n",
    "script.py": "print('no')\n", "data.json": '{"no": true}\n',
  });
  const defaults = new MemoryDirectoryConnector(client, root);
  const paths = (await defaults.collect()).map((item) => item.source_path);
  assert.deepEqual(paths, ["guide.txt", "readme.md"]);

  // запасной путь: клиент только со snake_case-методом remember_bulk
  const batches = [];
  const snakeClient = {
    async remember_bulk(items) {
      batches.push(items);
      return { ok: true, count: items.length };
    },
  };
  const snakeConnector = new MemoryDirectoryConnector(snakeClient, root, { batchSize: 1 });
  const snakeSummary = await snakeConnector.sync();
  assert.equal(snakeSummary.chunks, 2);
  assert.equal(snakeSummary.batches, 2);
  assert.equal(snakeSummary.remembered, 2);
  assert.equal(batches.length, 2);
});

test("MemoryDirectoryConnector: source_path is truncated to 512 chars", async () => {
  const root = await makeTmp("anamnesis-docs-");
  const deepRoot = path.join(root, "deep");
  const segment = "d".repeat(60);
  const rel = `${Array(10).fill(segment).join("/")}/note.md`;
  await writeTree(deepRoot, { [rel]: "deep note\n" });
  const client = new FakeMemoryClient();
  const items = await new MemoryDirectoryConnector(client, deepRoot).collect();
  assert.equal(items.length, 1);
  assert.equal(items[0].source_path.length, 512);
  assert.equal(items[0].text, "deep note");
});

test("work task tracker methods and snake_case aliases", async () => {
  const responses = Array.from({ length: 80 }, () => ({ json: { ok: true } }));
  const { client, calls } = makeClient(...responses);
  const last = () => calls[calls.length - 1];

  await client.workStats();
  assert.equal(last().method, "GET");
  assert.equal(pathOf(last().url), "/work/stats");

  await client.workProjects({ status: "active", includeArchived: true, limit: 7, offset: 3 });
  assert.equal(last().method, "GET");
  assert.equal(pathOf(last().url), "/work/projects");
  assert.deepEqual(queryOf(last().url), {
    status: "active", include_archived: "true", limit: "7", offset: "3",
  });

  await client.workProjectCreate("alpha", "Alpha", "Desc");
  assert.deepEqual(last().body, { key: "alpha", name: "Alpha", description: "Desc" });
  assert.equal(pathOf(last().url), "/work/projects");

  await client.workProject("my key");
  assert.equal(last().method, "GET");
  assert.equal(pathOf(last().url), "/work/projects/my%20key");

  await client.workProjectUpdate("alpha", { name: "New", status: undefined });
  assert.equal(last().method, "PATCH");
  assert.deepEqual(last().body, { name: "New" });

  await client.workProjectArchive("alpha");
  assert.equal(last().method, "DELETE");
  assert.equal(pathOf(last().url), "/work/projects/alpha");

  await client.workProjectEvents("alpha", {
    kind: "created", actorId: "account:1", limit: 5, beforeId: 9, order: "asc",
  });
  assert.equal(pathOf(last().url), "/work/projects/alpha/events");
  assert.deepEqual(queryOf(last().url), {
    kind: "created", actor_id: "account:1", limit: "5", before_id: "9", order: "asc",
  });

  await client.workReady({
    project: "alpha", kind: "task", assigneeAgent: "bot", agent_id: "agent:1",
    ownerProfileSlug: "ed", episodeId: "ep-1", parentId: 4, limit: 5, offset: 2,
  });
  assert.equal(last().method, "GET");
  assert.equal(pathOf(last().url), "/work/ready");
  assert.deepEqual(queryOf(last().url), {
    project: "alpha", kind: "task", assignee_agent: "bot", agent_id: "agent:1",
    owner_profile_slug: "ed", episode_id: "ep-1", parent_id: "4",
    limit: "5", offset: "2",
  });

  await client.workTasks({
    project: "alpha", status: "pending", kind: "bug", ready: true, blocked: false,
    assignee_agent: "bot", agentId: "agent:1", ownerProfileSlug: "ed",
    episode_id: "ep-1", parentId: 4, projectId: 2, includeArchived: true,
    limit: 5, offset: 2, order: "ready",
  });
  assert.equal(pathOf(last().url), "/work/tasks");
  assert.deepEqual(queryOf(last().url), {
    project: "alpha", status: "pending", kind: "bug", ready: "true", blocked: "false",
    assignee_agent: "bot", agent_id: "agent:1", owner_profile_slug: "ed",
    episode_id: "ep-1", parent_id: "4", project_id: "2",
    include_archived: "true", limit: "5", offset: "2", order: "ready",
  });

  await client.workTaskCreate({
    title: "Fix", project: "alpha", project_id: 2, kind: "bug", priority: 5,
    parentId: null,
  });
  assert.equal(last().method, "POST");
  assert.deepEqual(last().body, {
    title: "Fix", project: "alpha", project_id: 2, kind: "bug", priority: 5,
  });
  await assert.rejects(async () => client.workTaskCreate({}), TypeError);

  await client.workTask(3);
  assert.equal(pathOf(last().url), "/work/tasks/3");

  await client.workTaskUpdate(3, {
    title: "New", status: "active", parentId: null, version: 2,
  });
  assert.equal(last().method, "PATCH");
  assert.deepEqual(last().body, {
    title: "New", status: "active", parent_id: null, version: 2,
  });

  await client.workTaskArchive(3, 2);
  assert.equal(last().method, "DELETE");
  assert.deepEqual(queryOf(last().url), { version: "2" });
  await client.workTaskArchive(3);
  assert.deepEqual(queryOf(last().url), {});

  await client.workTaskRestore(3, 4);
  assert.equal(last().method, "POST");
  assert.equal(pathOf(last().url), "/work/tasks/3/restore");
  assert.deepEqual(last().body, { version: 4 });
  await client.workTaskRestore(3);
  assert.equal(last().rawBody, undefined);

  await client.workClaim(3, { agent: "agent-1", ttlSeconds: 120, force: true, version: 2 });
  assert.equal(pathOf(last().url), "/work/tasks/3/claim");
  assert.deepEqual(last().body, {
    agent: "agent-1", force: true, ttl_seconds: 120, version: 2,
  });
  await client.workRelease(3, { agent: "agent-1", version: 2 });
  assert.equal(pathOf(last().url), "/work/tasks/3/release");
  assert.deepEqual(last().body, { agent: "agent-1", force: false, version: 2 });

  await client.workEvents({
    taskId: 3, project: "alpha", project_id: 2, episodeId: "ep-1",
    kind: "progress", actorId: "agent:1", limit: 10, beforeId: 11, order: "asc",
  });
  assert.equal(pathOf(last().url), "/work/events");
  assert.deepEqual(queryOf(last().url), {
    task_id: "3", project: "alpha", project_id: "2", episode_id: "ep-1",
    kind: "progress", actor_id: "agent:1", limit: "10", before_id: "11",
    order: "asc",
  });

  await client.workEvent(8);
  assert.equal(pathOf(last().url), "/work/events/8");

  await client.workTaskEvents(3, {
    kind: "checkpoint", actor_id: "agent:1", limit: 5, beforeId: 7, order: "asc",
  });
  assert.equal(pathOf(last().url), "/work/tasks/3/events");
  assert.deepEqual(queryOf(last().url), {
    kind: "checkpoint", actor_id: "agent:1", limit: "5", before_id: "7",
    order: "asc",
  });

  await client.workTaskEventAdd(3, "checkpoint", {
    body: "Done", data: { current: 1, total: 2 }, episodeId: "ep-1", version: 2,
  });
  assert.equal(last().method, "POST");
  assert.equal(pathOf(last().url), "/work/tasks/3/events");
  assert.deepEqual(last().body, {
    kind: "checkpoint", body: "Done", data: { current: 1, total: 2 },
    episode_id: "ep-1", version: 2,
  });
  await client.workCheckpoint(3, { body: "p", data: { note: "x" } });
  assert.deepEqual(last().body, {
    kind: "checkpoint", body: "p", data: { note: "x" },
  });
  await client.workTaskEventAdd(3, { kind: "progress", data: { current: 1, total: 3 } });
  assert.deepEqual(last().body, {
    kind: "progress", data: { current: 1, total: 3 },
  });
  await client.workTaskEventAdd(3, "blocked");
  assert.deepEqual(last().body, { kind: "blocked" });

  await client.workDependencies(3);
  assert.equal(pathOf(last().url), "/work/tasks/3/dependencies");
  await client.workDependencyAdd(3, 4, "relates");
  assert.equal(last().method, "POST");
  assert.deepEqual(last().body, { depends_on: 4, relation: "relates" });
  await client.workDependencyRemove(3, 4, "relates");
  assert.equal(last().method, "DELETE");
  assert.equal(pathOf(last().url), "/work/tasks/3/dependencies/4");
  assert.deepEqual(queryOf(last().url), { relation: "relates" });

  await client.workTaskSessions(3);
  assert.equal(pathOf(last().url), "/work/tasks/3/sessions");
  await client.workLinkSession(3, "ep-1", {
    role: "supporting", agentId: "a", title: "T", version: 2,
  });
  assert.equal(last().method, "POST");
  assert.deepEqual(last().body, {
    episode_id: "ep-1", role: "supporting", agent_id: "a", title: "T", version: 2,
  });
  await client.workUnlinkSession(3, "ep-1", 2);
  assert.equal(last().method, "DELETE");
  assert.equal(pathOf(last().url), "/work/tasks/3/sessions/ep-1");
  assert.deepEqual(queryOf(last().url), { version: "2" });
  await client.workTaskFacts(3);
  assert.equal(pathOf(last().url), "/work/tasks/3/facts");
  await client.workTaskFactLink(3, 7);
  assert.deepEqual(last().body, { fact_id: 7 });
  await client.workTaskFactUnlink(3, 7);
  assert.equal(pathOf(last().url), "/work/tasks/3/facts/7");

  await client.workSessions({ agentId: "a", status: "active", limit: 5, offset: 1 });
  assert.deepEqual(queryOf(last().url), {
    agent_id: "a", status: "active", limit: "5", offset: "1",
  });
  await client.workSessionCreate("ep-1", { agentId: "a", title: "T", status: "ended" });
  assert.equal(pathOf(last().url), "/work/sessions");
  assert.deepEqual(last().body, {
    episode_id: "ep-1", status: "ended", agent_id: "a", title: "T",
  });
  await client.workSessionCreate("ep-1");
  assert.deepEqual(last().body, { episode_id: "ep-1", status: "active" });
  await client.workSession("ep-1");
  assert.equal(pathOf(last().url), "/work/sessions/ep-1");
  await client.workSessionUpdate("ep-1", { title: "New", status: "ended", agent_id: "b" });
  assert.equal(last().method, "PATCH");
  assert.deepEqual(last().body, { agent_id: "b", title: "New", status: "ended" });

  await client.workEventFacts(8);
  assert.equal(pathOf(last().url), "/work/events/8/facts");
  await client.workEventFactLink(8, 7);
  assert.equal(last().method, "POST");
  assert.deepEqual(last().body, { fact_id: 7 });
  await client.workEventFactUnlink(8, 7);
  assert.equal(last().method, "DELETE");
  assert.equal(pathOf(last().url), "/work/events/8/facts/7");

  // snake_case-алиасы совпадают с методами Python SDK.
  for (const [snake, camel] of Object.entries({
    work_stats: "workStats",
    work_projects: "workProjects",
    work_project_create: "workProjectCreate",
    work_project: "workProject",
    work_project_update: "workProjectUpdate",
    work_project_archive: "workProjectArchive",
    work_project_events: "workProjectEvents",
    work_ready: "workReady",
    work_tasks: "workTasks",
    work_task_create: "workTaskCreate",
    work_task: "workTask",
    work_task_update: "workTaskUpdate",
    work_task_archive: "workTaskArchive",
    work_task_restore: "workTaskRestore",
    work_claim: "workClaim",
    work_release: "workRelease",
    work_events: "workEvents",
    work_event: "workEvent",
    work_task_events: "workTaskEvents",
    work_task_event_add: "workTaskEventAdd",
    work_checkpoint: "workCheckpoint",
    work_dependencies: "workDependencies",
    work_dependency_add: "workDependencyAdd",
    work_dependency_remove: "workDependencyRemove",
    work_task_sessions: "workTaskSessions",
    work_link_session: "workLinkSession",
    work_unlink_session: "workUnlinkSession",
    work_task_facts: "workTaskFacts",
    work_task_fact_link: "workTaskFactLink",
    work_task_fact_unlink: "workTaskFactUnlink",
    work_sessions: "workSessions",
    work_session_create: "workSessionCreate",
    work_session: "workSession",
    work_session_update: "workSessionUpdate",
    work_event_facts: "workEventFacts",
    work_event_fact_link: "workEventFactLink",
    work_event_fact_unlink: "workEventFactUnlink",
  })) {
    assert.equal(client[snake], client[camel], `${snake} -> ${camel}`);
  }
  await client.work_stats();
  assert.equal(pathOf(last().url), "/work/stats");
  await client.work_checkpoint(3, { body: "alias" });
  assert.equal(pathOf(last().url), "/work/tasks/3/events");
  assert.deepEqual(last().body, { kind: "checkpoint", body: "alias" });
});

// --- запуск -----------------------------------------------------------------

async function main() {
  let failed = 0;
  for (const { name, fn } of tests) {
    try {
      // eslint-disable-next-line no-await-in-loop
      await fn();
      console.log(`ok - ${name}`);
    } catch (error) {
      failed += 1;
      console.error(`NOT OK - ${name}`);
      console.error(error && error.stack ? error.stack : error);
    }
  }
  try {
    for (const dir of createdDirs) {
      // eslint-disable-next-line no-await-in-loop
      await rm(dir, { recursive: true, force: true });
    }
  } catch (error) {
    console.error(`cleanup failed: ${error}`);
    failed += 1;
  }
  console.log(`\n${tests.length - failed}/${tests.length} tests passed`);
  if (failed > 0) process.exitCode = 1;
}

await main();
