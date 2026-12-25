#!/usr/bin/env python3
"""contextd_mcp - stdio MCP server exposing contextd memory to AI agents.

No third-party dependencies: JSON-RPC 2.0 over stdin/stdout plus urllib.
Works on Linux and Windows.

Environment:
  CONTEXTD_URL    default http://127.0.0.1:8090
  CONTEXTD_TOKEN  token from /etc/contextd/contextd.env
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request

URL = os.environ.get("CONTEXTD_URL", "http://127.0.0.1:8090").rstrip("/")
TOKEN = os.environ.get("CONTEXTD_TOKEN", "").strip()
PROTOCOL = "2025-06-18"

TOOLS = [
    {
        "name": "memory_search",
        "description": (
            "Search long-term memory for facts relevant to the current task. "
            "Call this before answering questions about past decisions, "
            "project conventions, printer settings or model configuration."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for"},
                "limit": {"type": "integer", "description": "Max facts, default 6"},
                "budget": {"type": "integer", "description": "Token budget, default 800"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_write",
        "description": (
            "Store one atomic fact (1-2 sentences) in long-term memory. "
            "Use for decisions, constraints, settings and paths worth remembering."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The fact itself"},
                "topic": {"type": "string", "description": "e.g. solidcraft/bracket"},
                "kind": {"type": "string", "description": "fact|decision|constraint|settings|path"},
                "tags": {"type": "string", "description": "Space separated tags"},
                "pinned": {"type": "boolean", "description": "Always include in context"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "memory_context",
        "description": "Return the pinned, always-on memory block for this project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "budget": {"type": "integer", "description": "Token budget, default 800"},
            },
        },
    },
    {
        "name": "memory_forget",
        "description": "Delete a fact by id, or every fact of a topic.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "topic": {"type": "string"},
            },
        },
    },
    {
        "name": "memory_graph",
        "description": (
            "Explore the typed knowledge graph: find entity/fact nodes, walk "
            "typed relations up to four hops, find a shortest path, list facts "
            "linked to a node, or inspect open conflicts. Use memory_search for "
            "plain text recall; graph results are evidence for multi-hop and "
            "relationship questions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["search", "neighbors", "path", "facts",
                                    "conflicts", "stats"]},
                "query": {"type": "string", "description": "Node name/key for search"},
                "id": {"type": "integer", "description": "Node id for neighbors/facts"},
                "src": {"type": "integer", "description": "Source node id for path"},
                "dst": {"type": "integer", "description": "Destination node id for path"},
                "hops": {"type": "integer", "description": "1-4, default 1"},
                "limit": {"type": "integer", "description": "Max items, default 20"},
                "directed": {"type": "boolean", "description": "Follow edge direction"},
                "relation": {"type": "string", "description": "Filter by edge kind"},
                "kind": {"type": "string", "description": "Node kind filter for search"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "code_index",
        "description": (
            "Index or update source files for code understanding. Send file "
            "contents; secret paths and ignored directories are rejected server-side. "
            "The server stores symbols/edges and returns indexed/skipped counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository name"},
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "required": ["path", "text"],
                    },
                },
                "prune": {"type": "boolean", "description": "Remove files absent from payload"},
                "force": {"type": "boolean", "description": "Reindex unchanged files"},
            },
            "required": ["repo", "files"],
        },
    },
    {
        "name": "code_navigate",
        "description": (
            "Navigate indexed source code by AST/structural symbols: search "
            "camelCase/snake_case, file outline, definition, references, call graph "
            "callers/callees, change impact, or a compact context bundle. Use repo "
            "names from GET /code/repos."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["repos", "status", "search", "outline", "definition",
                                    "symbol", "references", "callgraph", "impact",
                                    "context"]},
                "repo": {"type": "string"},
                "path": {"type": "string", "description": "File path for outline/definition/disambiguation"},
                "query": {"type": "string", "description": "Search query for search/context"},
                "name": {"type": "string", "description": "Symbol name for definition/references"},
                "symbol": {"type": "string", "description": "Symbol name for callgraph/impact"},
                "symbol_id": {"type": "integer", "description": "Exact symbol id"},
                "kind": {"type": "string"},
                "limit": {"type": "integer"},
                "direction": {"type": "string", "enum": ["callers", "callees", "both"]},
                "depth": {"type": "integer", "description": "1-4"},
                "budget": {"type": "integer", "description": "Token budget for context"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "platform_whoami",
        "description": "Show the tenant, role, scopes and auth mode of the configured token.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _call(method: str, path: str, body=None, params=None):
    url = URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if TOKEN:
        req.add_header("X-Context-Token", TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _dispatch(name: str, args: dict) -> str:
    if name == "memory_search":
        res = _call(
            "GET",
            "/recall",
            params={
                "q": args["query"],
                "limit": int(args.get("limit", 6)),
                "budget": int(args.get("budget", 800)),
            },
        )
        block = res.get("context") or "(nothing found)"
        return f"{block}\n\n[used ~{res.get('tokens_est', 0)} tokens, vectors={res.get('vectors')}]"
    if name == "memory_write":
        body = {
            "text": args["text"],
            "topic": args.get("topic", "general"),
            "kind": args.get("kind", "fact"),
            "tags": args.get("tags", ""),
            "source": "agent",
            "pinned": bool(args.get("pinned", False)),
        }
        res = _call("POST", "/remember", body=body)
        return f"stored id={res['id']} ({res['action']})"
    if name == "memory_context":
        res = _call("GET", "/context", params={"budget": int(args.get("budget", 800))})
        return res.get("context") or "(memory is empty)"
    if name == "memory_forget":
        params = {}
        if "id" in args:
            params["id"] = int(args["id"])
        if "topic" in args:
            params["topic"] = args["topic"]
        if not params:
            raise ValueError("give id or topic")
        res = _call("DELETE", "/forget", params=params)
        return f"deleted {res.get('deleted', 0)} fact(s)"
    if name == "memory_graph":
        action = str(args.get("action") or "").strip().lower()
        if action == "search":
            params = {"q": args.get("query", ""), "limit": int(args.get("limit", 20))}
            if args.get("kind"):
                params["kind"] = args["kind"]
            res = _call("GET", "/graph/search", params=params)
        elif action == "neighbors":
            params = {"id": int(args["id"]), "hops": int(args.get("hops", 1)),
                      "limit": int(args.get("limit", 50)),
                      "directed": str(bool(args.get("directed", False))).lower()}
            if args.get("relation"):
                params["relation"] = args["relation"]
            res = _call("GET", "/graph/neighbors", params=params)
        elif action == "path":
            params = {"src": int(args["src"]), "dst": int(args["dst"]),
                      "max_hops": int(args.get("hops", 4)),
                      "directed": str(bool(args.get("directed", False))).lower()}
            if args.get("relation"):
                params["relation"] = args["relation"]
            res = _call("GET", "/graph/path", params=params)
        elif action == "facts":
            res = _call("GET", "/graph/facts",
                        params={"id": int(args["id"]),
                                "limit": int(args.get("limit", 50))})
        elif action == "conflicts":
            res = _call("GET", "/conflicts",
                        params={"limit": int(args.get("limit", 20)), "status": "open"})
        elif action == "stats":
            res = _call("GET", "/graph/stats")
        else:
            raise ValueError("memory_graph action: search|neighbors|path|facts|conflicts|stats")
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "code_index":
        res = _call("POST", "/code/index", body={
            "repo": args["repo"],
            "files": args.get("files") or [],
            "prune": bool(args.get("prune", False)),
            "force": bool(args.get("force", False)),
        })
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "code_navigate":
        action = str(args.get("action") or "").strip().lower()
        if action == "repos":
            res = _call("GET", "/code/repos")
        elif action == "status":
            res = _call("GET", "/code/status")
        elif action == "search":
            params = {"repo": args["repo"], "q": args.get("query", ""),
                      "limit": int(args.get("limit", 20))}
            if args.get("kind"):
                params["kind"] = args["kind"]
            res = _call("GET", "/code/search", params=params)
        elif action == "outline":
            params = {"repo": args["repo"]}
            if args.get("path"):
                params["path"] = args["path"]
            res = _call("GET", "/code/outline", params=params)
        elif action == "definition":
            params = {"repo": args["repo"], "name": args["name"],
                      "limit": int(args.get("limit", 10))}
            if args.get("path"):
                params["path"] = args["path"]
            res = _call("GET", "/code/definition", params=params)
        elif action == "symbol":
            res = _call("GET", "/code/symbol",
                        params={"repo": args["repo"], "id": int(args["symbol_id"])})
        elif action == "references":
            params = {"repo": args["repo"],
                      "limit": int(args.get("limit", 50))}
            if args.get("name"):
                params["name"] = args["name"]
            if args.get("symbol_id"):
                params["symbol_id"] = int(args["symbol_id"])
            if args.get("path"):
                params["path"] = args["path"]
            res = _call("GET", "/code/references", params=params)
        elif action in ("callgraph", "impact"):
            params = {"repo": args["repo"], "depth": int(args.get("depth", 2))}
            if args.get("symbol"):
                params["symbol"] = args["symbol"]
            if args.get("symbol_id"):
                params["symbol_id"] = int(args["symbol_id"])
            if args.get("path"):
                params["path"] = args["path"]
            if action == "callgraph":
                params["direction"] = args.get("direction", "both")
                res = _call("GET", "/code/callgraph", params=params)
            else:
                params["limit"] = int(args.get("limit", 100))
                res = _call("GET", "/code/impact", params=params)
        elif action == "context":
            res = _call("GET", "/code/context", params={
                "repo": args["repo"], "q": args["query"],
                "budget": int(args.get("budget", 800))})
        else:
            raise ValueError(
                "code_navigate action: repos|status|search|outline|definition|"
                "symbol|references|callgraph|impact|context")
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "platform_whoami":
        return json.dumps(_call("GET", "/platform/whoami"),
                          ensure_ascii=False, separators=(",", ":"))
    raise ValueError(f"unknown tool: {name}")


def handle(req: dict):
    mid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "contextd", "version": "0.1.0"},
            },
        }
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            text = _dispatch(name, args)
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"content": [{"type": "text", "text": text}]},
            }
        except Exception as exc:  # tool errors go back as content, not protocol errors
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": f"error: {exc}"}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"unknown method: {method}"},
    }


def main() -> None:
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            print(f"contextd_mcp: bad json ({exc})", file=sys.stderr, flush=True)
            continue
        if isinstance(req, list):
            responses = [handle(r) for r in req]
            responses = [r for r in responses if r]
            if responses:
                print(json.dumps(responses, ensure_ascii=False), flush=True)
            continue
        resp = handle(req)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
