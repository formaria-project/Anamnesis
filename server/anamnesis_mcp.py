#!/usr/bin/env python3
"""anamnesis_mcp - stdio MCP server exposing anamnesis memory to AI agents.

No third-party dependencies: JSON-RPC 2.0 over stdin/stdout plus urllib.
Works on Linux and Windows.

Environment:
  ANAMNESIS_URL    default http://127.0.0.1:8090
  ANAMNESIS_TOKEN  token from /etc/anamnesis/anamnesis.env
  ANAMNESIS_TEAM   optional team slug: all memory tools work in the shared
                  team store (X-Context-Team); empty means personal store.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.parse
import urllib.request

URL = os.environ.get("ANAMNESIS_URL", "http://127.0.0.1:8090").rstrip("/")
TOKEN = os.environ.get("ANAMNESIS_TOKEN", "").strip()
TEAM = os.environ.get("ANAMNESIS_TEAM", "").strip()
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
                "agent_id": {"type": "string", "description": "Only facts of this agent (memory scope)"},
                "episode_id": {"type": "string", "description": "Only facts of this session/episode"},
                "kind": {"type": "string", "description": "Only facts of this kind (fact|decision|chat|...)"},
                "tags": {"type": ["string", "array"], "items": {"type": "string"},
                         "description": "Comma-separated or list; every tag must match"},
                "source": {"type": "string", "description": "Only facts with this source"},
                "created_from": {"type": "string", "description": "Created at/after (ISO date or timestamp)"},
                "created_to": {"type": "string", "description": "Created at/before (ISO date covers whole day)"},
                "occurred_from": {"type": "string", "description": "Event occurred at/after (ISO date or timestamp)"},
                "occurred_to": {"type": "string", "description": "Event occurred at/before (ISO date covers whole day)"},
                "metadata": {"type": "object",
                             "description": "Equality filters on flat metadata, e.g. {\"env\": \"prod\", \"n\": 5}; string \"true\" differs from boolean true",
                             "additionalProperties": {"type": ["string", "number", "boolean", "null"]}},
                "min_score": {"type": "number", "minimum": 0, "maximum": 1,
                              "description": "Drop lexical candidates below this score_no_decay (0..1); exact entity hits are kept"},
                "track_hits": {"type": "boolean",
                               "description": "Update hits/use_count/last_used_at for returned facts; default false"},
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
                "agent_id": {"type": "string", "description": "Memory scope: short lowercase slug (a-z0-9_.-)"},
                "episode_id": {"type": "string", "description": "Session or run id this fact belongs to"},
                "metadata": {"type": "object",
                             "description": "Flat JSON object with scalar values only (no secrets); max 32 keys, 4 KiB",
                             "additionalProperties": {"type": ["string", "number", "boolean", "null"]}},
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
        "description": (
            "Delete a fact by id, or facts by topic/agent_id/episode_id. "
            "Scope parameters limit deletion to that agent or episode; "
            "at least one selector is required."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "topic": {"type": "string"},
                "agent_id": {"type": "string", "description": "Limit deletion to this agent scope"},
                "episode_id": {"type": "string", "description": "Limit deletion to this session/episode"},
                "dry_run": {"type": "boolean", "description": "Count matches without deleting"},
            },
        },
    },
    {
        "name": "memory_feedback",
        "description": (
            "Record explicit usefulness feedback for one fact: 'useful' raises "
            "its rank in memory_search (up to 1.5x), 'wrong' lowers it (down to "
            "0.5x). Feedback is independent of hits/use_count and repeat calls "
            "add more votes. Returns the counters and current multiplier."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "minimum": 1,
                       "description": "Fact id from memory_search results"},
                "verdict": {"type": "string", "enum": ["useful", "wrong"]},
            },
            "required": ["id", "verdict"],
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
        "name": "memory_profile",
        "description": (
            "Structured profile slots (topic, sub_topic, value, confidence, "
            "source, version). Separate from facts: slots do not decay and are "
            "not rewritten by consolidation. Actions: list, get, set, delete, clear."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["list", "get", "set", "delete", "clear"]},
                "topic": {"type": "string"},
                "sub_topic": {"type": "string"},
                "value": {"type": "string"},
                "kind": {"type": "string"},
                "confidence": {"type": "number"},
                "source": {"type": "string"},
                "source_fact_id": {"type": "integer"},
                "topic_prefix": {"type": "string"},
                "limit": {"type": "integer"},
                "cursor": {"type": "string"},
                "order": {"type": "string", "enum": ["asc", "desc"]},
                "all": {"type": "boolean", "description": "For clear: wipe all profile slots"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "memory_timeline",
        "description": (
            "Dated timeline events with granularity and optional links to facts. "
            "Events are not facts and do not decay. Actions: list, get, add, "
            "update, delete. Time filters 'from'/'to' are ISO dates/timestamps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["list", "get", "add", "update", "delete"]},
                "id": {"type": "integer"},
                "occurred_at": {"type": "string"},
                "granularity": {"type": "string",
                                "enum": ["year", "month", "day", "hour", "minute", "second"]},
                "title": {"type": "string"},
                "detail": {"type": "string"},
                "source": {"type": "string"},
                "topic": {"type": "string"},
                "topic_prefix": {"type": "string"},
                "fact_ids": {"type": "array", "items": {"type": "integer"}},
                "dedupe_key": {"type": "string"},
                "from": {"type": "string"},
                "to": {"type": "string"},
                "q": {"type": "string"},
                "fact_id": {"type": "integer"},
                "limit": {"type": "integer"},
                "cursor": {"type": "string"},
                "order": {"type": "string", "enum": ["asc", "desc"]},
            },
            "required": ["action"],
        },
    },
    {
        "name": "memory_fs",
        "description": (
            "MemFS: database-authoritative markdown memory (profile.md, "
            "profile/**, topics/**, timeline/**). write returns canonical markdown "
            "with block ids; existing files need base_rev unless force is true. "
            "Actions: tree, read, write, delete, search, history, diff, rollback, "
            "export, import. export returns base64 for binary formats; import can "
            "take files or a base64 tar/zip archive."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["tree", "read", "write", "delete", "search",
                                    "history", "diff", "rollback", "export", "import"]},
                "path": {"type": "string"},
                "prefix": {"type": "string"},
                "include": {"type": "string"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
                "rev": {"type": "integer"},
                "from_rev": {"type": "integer"},
                "to_rev": {"type": "integer"},
                "context_lines": {"type": "integer"},
                "content": {"type": "string"},
                "base_rev": {"type": "integer"},
                "force": {"type": "boolean"},
                "message": {"type": "string"},
                "q": {"type": "string"},
                "format": {"type": "string",
                           "enum": ["json", "tar", "tar.gz", "zip", "git-bare-tar"]},
                "scope": {"type": "string", "enum": ["docs", "all"]},
                "files": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"path": {"type": "string"},
                                   "content": {"type": "string"}},
                    "required": ["path", "content"]}},
                "mode": {"type": "string", "enum": ["merge", "replace"]},
                "base_commit": {"type": "integer"},
                "dry_run": {"type": "boolean"},
                "archive_base64": {"type": "string"},
                "content_type": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "platform_whoami",
        "description": "Show the tenant, profile, team, role, scopes and auth mode of the configured token (ANAMNESIS_TEAM selects the team).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "work_ready",
        "description": (
            "List ready work tasks: pending/active, in an active project, "
            "not archived, unblocked and without an active claim; highest "
            "priority first, then oldest. Works in the current profile or "
            "team store (ANAMNESIS_TEAM). Returns tasks and total count."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project key"},
                "kind": {"type": "string",
                         "enum": ["goal", "task", "bug", "idea"]},
                "assignee_agent": {"type": "string"},
                "agent_id": {"type": "string",
                             "description": "Assignee, claimant or session agent"},
                "owner_profile_slug": {"type": "string"},
                "episode_id": {"type": "string",
                               "description": "Tasks linked to this session"},
                "parent_id": {"type": "integer"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "offset": {"type": "integer", "minimum": 0},
            },
        },
    },
    {
        "name": "work_create",
        "description": (
            "Create a tracked task in the current work store. title is "
            "required; project (key) or project_id selects the board. kind: "
            "goal|task|bug|idea; status: pending|active|blocked|paused|done|"
            "cancelled; priority 0..100. Returns the task with version and "
            "journal event."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "project": {"type": "string", "description": "Project key"},
                "project_id": {"type": "integer"},
                "parent_id": {"type": "integer"},
                "kind": {"type": "string",
                         "enum": ["goal", "task", "bug", "idea"]},
                "description": {"type": "string"},
                "acceptance": {"type": "string"},
                "status": {"type": "string",
                           "enum": ["pending", "active", "blocked", "paused",
                                    "done", "cancelled"]},
                "priority": {"type": "integer", "minimum": 0, "maximum": 100},
                "stage": {"type": "string"},
                "owner_profile_slug": {"type": "string"},
                "assignee_agent": {"type": "string"},
                "progress_current": {"type": "integer", "minimum": 0},
                "progress_total": {"type": "integer", "minimum": 0},
            },
            "required": ["title"],
        },
    },
    {
        "name": "work_update",
        "description": (
            "Update only the supplied fields of a tracked task. Pass version "
            "to guard against concurrent edits (409 on mismatch); parent_id "
            "null detaches the task from its parent. Changing status writes "
            "a journal event. For progress notes use work_checkpoint."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "version": {"type": "integer", "minimum": 1},
                "parent_id": {"type": ["integer", "null"]},
                "kind": {"type": "string",
                         "enum": ["goal", "task", "bug", "idea"]},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "acceptance": {"type": "string"},
                "status": {"type": "string",
                           "enum": ["pending", "active", "blocked", "paused",
                                    "done", "cancelled"]},
                "priority": {"type": "integer", "minimum": 0, "maximum": 100},
                "stage": {"type": "string"},
                "owner_profile_slug": {"type": "string"},
                "assignee_agent": {"type": "string"},
                "progress_current": {"type": "integer", "minimum": 0},
                "progress_total": {"type": "integer", "minimum": 0},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "work_checkpoint",
        "description": (
            "Append a checkpoint (or progress) journal event to a task: body "
            "text and/or data, optionally with current/total counters that "
            "also update task progress. Optional episode_id links the event "
            "to a session; version guards concurrency. Returns task and event."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "kind": {"type": "string",
                         "enum": ["checkpoint", "progress"],
                         "description": "Default checkpoint"},
                "body": {"type": "string"},
                "data": {"type": "object"},
                "current": {"type": "integer", "minimum": 0},
                "total": {"type": "integer", "minimum": 0},
                "episode_id": {"type": "string"},
                "version": {"type": "integer", "minimum": 1},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "work_link_session",
        "description": (
            "Link an episode/session to a task (role primary or supporting), "
            "creating the work_session card if it does not exist yet. A new "
            "primary session replaces the previous primary; repeated links "
            "are idempotent. Returns task, session and link details."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "episode_id": {"type": "string"},
                "role": {"type": "string", "enum": ["primary", "supporting"]},
                "agent_id": {"type": "string",
                             "description": "Session agent for a new card"},
                "title": {"type": "string",
                          "description": "Session title for a new card"},
                "version": {"type": "integer", "minimum": 1},
            },
            "required": ["task_id", "episode_id"],
        },
    },
]


def _call(method: str, path: str, body=None, params=None):
    url = URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if TOKEN:
        req.add_header("X-Context-Token", TOKEN)
    if TEAM:
        req.add_header("X-Context-Team", TEAM)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _call_raw(method: str, path: str, body=None, params=None,
              raw_body: bytes | None = None, content_type: str | None = None):
    url = URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    if raw_body is not None:
        data = raw_body
    else:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if TOKEN:
        req.add_header("X-Context-Token", TOKEN)
    if TEAM:
        req.add_header("X-Context-Team", TEAM)
    if data is not None:
        req.add_header("Content-Type", content_type or "application/json")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read(), {str(k).lower(): str(v) for k, v in resp.headers.items()}


def _dispatch(name: str, args: dict) -> str:
    if name == "memory_search":
        params = {
            "q": args["query"],
            "limit": int(args.get("limit", 6)),
            "budget": int(args.get("budget", 800)),
        }
        for key in ("agent_id", "episode_id", "kind", "source",
                    "created_from", "created_to", "occurred_from", "occurred_to"):
            value = args.get(key)
            if value not in (None, ""):
                params[key] = value
        tags = args.get("tags")
        if tags not in (None, "", []):
            params["tags"] = tags
        metadata = args.get("metadata")
        if metadata is not None:
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be an object of scalar values")
            for key, value in metadata.items():
                if not isinstance(key, str) or not key:
                    raise ValueError("metadata keys must be non-empty strings")
                if isinstance(value, (dict, list, tuple)):
                    raise ValueError("metadata values must be scalars")
                # Сервер разбирает значение как JSON: строка "true" должна
                # остаться строкой, а не стать boolean; числа/boolean/null — как есть.
                params["metadata." + key] = json.dumps(value, ensure_ascii=False)
        if args.get("min_score") is not None:
            params["min_score"] = float(args["min_score"])
        if args.get("track_hits") is not None:
            params["track_hits"] = "true" if args["track_hits"] else "false"
        res = _call("GET", "/recall", params=params)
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
        for key in ("agent_id", "episode_id"):
            if args.get(key) not in (None, ""):
                body[key] = args[key]
        if args.get("metadata") is not None:
            body["metadata"] = args["metadata"]
        res = _call("POST", "/remember", body=body)
        return f"stored id={res['id']} ({res['action']})"
    if name == "memory_context":
        res = _call("GET", "/context", params={"budget": int(args.get("budget", 800))})
        return res.get("context") or "(memory is empty)"
    if name == "memory_forget":
        params = {}
        if args.get("id") is not None:
            params["id"] = int(args["id"])
        if args.get("topic"):
            params["topic"] = args["topic"]
        for key in ("agent_id", "episode_id"):
            if args.get(key) not in (None, ""):
                params[key] = args[key]
        if not params:
            raise ValueError("give id, topic, agent_id or episode_id")
        if args.get("dry_run"):
            params["dry_run"] = "true"
        res = _call("DELETE", "/forget", params=params)
        verb = "would delete" if args.get("dry_run") else "deleted"
        return f"{verb} {res.get('count', res.get('deleted', 0))} fact(s)"
    if name == "memory_feedback":
        verdict = str(args.get("verdict") or "").strip().lower()
        if verdict not in ("useful", "wrong"):
            raise ValueError("verdict must be 'useful' or 'wrong'")
        if args.get("id") is None:
            raise ValueError("id is required")
        fid = int(args["id"])
        res = _call("POST", "/feedback", body={"id": fid, "verdict": verdict})
        return (f"feedback {res.get('verdict', verdict)} for id="
                f"{res.get('id', fid)}: useful={res.get('useful_count', 0)}, "
                f"wrong={res.get('wrong_count', 0)}, "
                f"multiplier={res.get('feedback_multiplier', 1.0)}")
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
    if name == "memory_profile":
        action = str(args.get("action") or "").strip().lower()
        if action == "list":
            params = {}
            for key in ("topic", "topic_prefix", "kind", "cursor", "order"):
                if args.get(key) not in (None, ""):
                    params[key] = args[key]
            if args.get("limit") is not None:
                params["limit"] = int(args["limit"])
            res = _call("GET", "/profile", params=params)
        elif action == "get":
            res = _call("GET", "/profile/slot", params={
                "topic": args["topic"], "sub_topic": args["sub_topic"]})
        elif action == "set":
            body = {"topic": args["topic"], "sub_topic": args["sub_topic"],
                    "value": args["value"]}
            for key in ("kind", "confidence", "source", "source_fact_id"):
                if key in args and args[key] is not None:
                    body[key] = args[key]
            res = _call("POST", "/profile/slot", body=body)
        elif action == "delete":
            res = _call("DELETE", "/profile/slot", params={
                "topic": args["topic"], "sub_topic": args["sub_topic"]})
        elif action == "clear":
            params = {}
            if args.get("topic"):
                params["topic"] = args["topic"]
            if args.get("all"):
                params["all"] = "true"
            res = _call("DELETE", "/profile", params=params)
        else:
            raise ValueError("memory_profile action: list|get|set|delete|clear")
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "memory_timeline":
        action = str(args.get("action") or "").strip().lower()
        if action == "list":
            params = {}
            for key in ("from", "to", "q", "source", "topic", "topic_prefix",
                        "cursor", "order"):
                if args.get(key) not in (None, ""):
                    params[key] = args[key]
            for key in ("fact_id", "limit"):
                if args.get(key) is not None:
                    params[key] = int(args[key])
            res = _call("GET", "/timeline", params=params)
        elif action == "get":
            res = _call("GET", "/timeline/event", params={"id": int(args["id"])})
        elif action == "add":
            body = {"occurred_at": args["occurred_at"], "title": args["title"],
                    "detail": args.get("detail", "")}
            for key in ("granularity", "source", "topic", "fact_ids", "dedupe_key"):
                if key in args and args[key] is not None:
                    body[key] = args[key]
            res = _call("POST", "/timeline", body=body)
        elif action == "update":
            body = {}
            for key in ("occurred_at", "granularity", "title", "detail", "source",
                        "topic", "fact_ids", "dedupe_key"):
                if key in args and args[key] is not None:
                    body[key] = args[key]
            res = _call("PATCH", "/timeline/event", params={"id": int(args["id"])},
                        body=body)
        elif action == "delete":
            res = _call("DELETE", "/timeline/event", params={"id": int(args["id"])})
        else:
            raise ValueError("memory_timeline action: list|get|add|update|delete")
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "memory_fs":
        action = str(args.get("action") or "").strip().lower()
        path = args.get("path", "")
        if action == "tree":
            params = {"prefix": args.get("prefix", ""),
                      "include": args.get("include", "docs,service"),
                      "limit": int(args.get("limit", 500)),
                      "offset": int(args.get("offset", 0))}
            res = _call("GET", "/memfs/tree", params=params)
        elif action == "read":
            params = {"path": path}
            if args.get("rev") is not None:
                params["rev"] = int(args["rev"])
            res = _call("GET", "/memfs/file", params=params)
        elif action == "write":
            body = {"content": args["content"], "force": bool(args.get("force", False))}
            if args.get("base_rev") is not None:
                body["base_rev"] = int(args["base_rev"])
            if args.get("message") is not None:
                body["message"] = args["message"]
            res = _call("PUT", "/memfs/file", params={"path": path}, body=body)
        elif action == "delete":
            params = {"path": path, "force": bool(args.get("force", False)),
                      "message": args.get("message", "")}
            if args.get("base_rev") is not None:
                params["base_rev"] = int(args["base_rev"])
            res = _call("DELETE", "/memfs/file", params=params)
        elif action == "search":
            res = _call("GET", "/memfs/search", params={
                "q": args.get("q", ""), "path": path,
                "limit": int(args.get("limit", 20))})
        elif action == "history":
            res = _call("GET", "/memfs/history", params={
                "path": path, "limit": int(args.get("limit", 50)),
                "offset": int(args.get("offset", 0))})
        elif action == "diff":
            res = _call("GET", "/memfs/diff", params={
                "path": path, "from_rev": int(args.get("from_rev", 0)),
                "to_rev": int(args.get("to_rev", 0)),
                "context_lines": int(args.get("context_lines", 3))})
        elif action == "rollback":
            body = {"to_rev": int(args["to_rev"]),
                    "force": bool(args.get("force", False))}
            if args.get("base_rev") is not None:
                body["base_rev"] = int(args["base_rev"])
            if args.get("message") is not None:
                body["message"] = args["message"]
            res = _call("POST", "/memfs/rollback", params={"path": path}, body=body)
        elif action == "export":
            raw, headers = _call_raw("GET", "/memfs/export", params={
                "format": args.get("format", "json"),
                "scope": args.get("scope", "docs")})
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError("export is larger than 2 MiB; use HTTP /memfs/export")
            disposition = headers.get("content-disposition", "")
            filename = ""
            if "filename=" in disposition:
                filename = disposition.split("filename=", 1)[1].strip().strip('"')
            return json.dumps({
                "filename": filename,
                "content_type": headers.get("content-type", ""),
                "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                "base64": base64.b64encode(raw).decode("ascii"),
                "commit": headers.get("x-memfs-commit"),
                "tree_hash": headers.get("x-memfs-tree-hash"),
            }, ensure_ascii=False, separators=(",", ":"))
        elif action == "import":
            params = {
                "mode": args.get("mode", "merge"),
                "force": bool(args.get("force", False)),
                "dry_run": bool(args.get("dry_run", False)),
                "message": args.get("message", ""),
            }
            if args.get("base_commit") is not None:
                params["base_commit"] = int(args["base_commit"])
            if args.get("archive_base64"):
                data = base64.b64decode(args["archive_base64"], validate=True)
                ctype = args.get("content_type") or "application/zip"
                raw, _h = _call_raw("POST", "/memfs/import", params=params,
                                    raw_body=data, content_type=ctype)
                res = json.loads(raw.decode("utf-8"))
            else:
                res = _call("POST", "/memfs/import", body={
                    "files": args.get("files") or [],
                    "mode": args.get("mode", "merge"),
                    "force": bool(args.get("force", False)),
                    "dry_run": bool(args.get("dry_run", False)),
                    "message": args.get("message", ""),
                    **({"base_commit": int(args["base_commit"])}
                       if args.get("base_commit") is not None else {}),
                })
        else:
            raise ValueError(
                "memory_fs action: tree|read|write|delete|search|history|diff|"
                "rollback|export|import")
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "platform_whoami":
        return json.dumps(_call("GET", "/platform/whoami"),
                          ensure_ascii=False, separators=(",", ":"))
    if name == "work_ready":
        params = {}
        for key in ("project", "kind", "assignee_agent", "agent_id",
                    "owner_profile_slug", "episode_id"):
            value = args.get(key)
            if value not in (None, ""):
                params[key] = value
        for key in ("parent_id", "limit", "offset"):
            value = args.get(key)
            if value is not None:
                params[key] = int(value)
        res = _call("GET", "/work/ready", params=params or None)
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "work_create":
        body = {}
        for key in ("project", "project_id", "parent_id", "kind", "title",
                    "description", "acceptance", "status", "priority", "stage",
                    "owner_profile_slug", "assignee_agent",
                    "progress_current", "progress_total"):
            value = args.get(key)
            if value is not None:
                body[key] = value
        if not body.get("title"):
            raise ValueError("work_create: title is required")
        res = _call("POST", "/work/tasks", body=body)
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "work_update":
        task_id = args.get("task_id")
        if task_id is None:
            raise ValueError("work_update: task_id is required")
        body = {}
        for key in ("parent_id", "kind", "title", "description", "acceptance",
                    "status", "priority", "stage", "owner_profile_slug",
                    "assignee_agent", "progress_current", "progress_total",
                    "version"):
            if key in args and (args[key] is not None or key == "parent_id"):
                body[key] = args[key]
        if not body:
            raise ValueError("work_update: no fields to update")
        res = _call("PATCH", f"/work/tasks/{int(task_id)}", body=body)
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "work_checkpoint":
        task_id = args.get("task_id")
        if task_id is None:
            raise ValueError("work_checkpoint: task_id is required")
        data = args.get("data")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("work_checkpoint: data must be an object")
        payload = dict(data)
        for key in ("current", "total"):
            if args.get(key) is not None:
                payload[key] = int(args[key])
        body = {"kind": args.get("kind") or "checkpoint"}
        if args.get("body") not in (None, ""):
            body["body"] = str(args["body"])
        if payload:
            body["data"] = payload
        if args.get("episode_id"):
            body["episode_id"] = str(args["episode_id"])
        if args.get("version") is not None:
            body["version"] = int(args["version"])
        res = _call("POST", f"/work/tasks/{int(task_id)}/events", body=body)
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    if name == "work_link_session":
        task_id = args.get("task_id")
        episode_id = args.get("episode_id")
        if task_id is None or not episode_id:
            raise ValueError(
                "work_link_session: task_id and episode_id are required")
        body = {"episode_id": str(episode_id),
                "role": args.get("role") or "primary"}
        for key in ("agent_id", "title"):
            if args.get(key) not in (None, ""):
                body[key] = str(args[key])
        if args.get("version") is not None:
            body["version"] = int(args["version"])
        res = _call("POST", f"/work/tasks/{int(task_id)}/sessions", body=body)
        return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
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
                "serverInfo": {"name": "anamnesis", "version": "0.2.0"},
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
    except Exception as exc:
        print(f"anamnesis_mcp: stdin/stdout reconfigure failed ({exc})",
              file=sys.stderr, flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            print(f"anamnesis_mcp: bad json ({exc})", file=sys.stderr, flush=True)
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
