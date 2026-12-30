"""Политики извлечения (этап 7): валидация, применение и control-plane API."""
from __future__ import annotations

import pytest

import anamnesis
import extraction_policy as ep


# --- чистые правила ---------------------------------------------------------

def test_normalize_defaults_and_strict_validation():
    assert ep.normalize_policy({}) == ep.default_policy()
    p = ep.normalize_policy({
        "enabled": False,
        "include": ["Deploy", "deploy", " rollback "],
        "exclude": ["secret"],
        "max_facts_per_message": 3,
        "max_facts_per_session": 12,
        "preferred_kind": "Decision",
        "preferred_topic": "ops/release",
        "language": "pt_BR",
        "categories": [{"name": "Runbook", "description": " Как запускать "}],
        "instructions_user": "Не сохраняй эмоции.",
        "instructions_assistant": "Сохраняй только проверенное.",
    })
    assert p["enabled"] is False
    assert p["include"] == ["Deploy", "rollback"]
    assert p["preferred_kind"] == "decision"
    assert p["language"] == "pt-br"
    assert p["categories"] == [{"name": "runbook",
                                "description": "Как запускать"}]
    for bad in (
        {"unknown": 1},
        {"include": "deploy"},
        {"max_facts_per_message": True},
        {"max_facts_per_message": 0},
        {"max_facts_per_session": 1001},
        {"language": "russian"},
        {"preferred_kind": "Bad Kind"},
        {"categories": [{"name": "bad name", "description": ""}]},
        {"categories": [{"name": "ok", "extra": "x"}]},
        {"categories": [{"name": "ok"}, {"name": "ok"}]},
        {"instructions_user": 5},
    ):
        with pytest.raises(ep.PolicyError):
            ep.normalize_policy(bad)


def test_policy_size_limit():
    big = {
        "include": [f"x{i}-" + "x" * 115 for i in range(50)],
        "exclude": [f"y{i}-" + "y" * 115 for i in range(50)],
        "categories": [{"name": f"c{i}", "description": "d" * 500}
                       for i in range(32)],
        "instructions_user": "u" * 4000,
        "instructions_assistant": "a" * 4000,
    }
    with pytest.raises(ep.PolicyError, match="байт"):
        ep.normalize_policy(big)


def test_apply_policy_include_exclude_limits_categories_and_groups():
    policy = ep.normalize_policy({
        "include": ["deploy"],
        "exclude": ["secret"],
        "max_facts_per_message": 2,
        "max_facts_per_session": 5,
        "preferred_kind": "decision",
        "preferred_topic": "ops",
        "categories": [{"name": "runbook", "description": "Запуск"}],
    })
    items = [
        {"text": "deploy releases use kubernetes", "message": 1},
        {"text": "deploy rotation handle secret", "message": 1},
        {"text": "deploy timeout is 30", "topic": "given", "message": 1,
         "kind": "constraint", "category": "runbook"},
        {"text": "deploy logs are retained", "message": 1},
        {"text": "deploy uses helm", "message": 2},
        {"text": "deploy version is seven", "message": 2},
        {"text": "unrelated chatter", "message": 3},
        {"text": "note", "tags": "deploy", "message": 3,
         "category": "unknown"},
        {"text": "deploy one more", "message": 4},
    ]
    accepted, decisions = ep.apply_policy(items, policy)
    assert [a["text"] for a in accepted] == [
        "deploy releases use kubernetes",
        "deploy timeout is 30",
        "deploy uses helm",
        "deploy version is seven",
        "note",
    ]
    assert accepted[0]["kind"] == "decision" and accepted[0]["topic"] == "ops"
    assert accepted[1]["kind"] == "constraint" and accepted[1]["topic"] == "given"
    assert accepted[1]["category"] == "runbook"
    assert accepted[3]["category"] == ""
    by_index = {d["index"]: d for d in decisions}
    assert [d["reason"] for d in decisions] == [
        "accepted", "excluded: secret", "accepted", "per_message_limit",
        "accepted", "accepted", "not_included", "accepted",
        "per_session_limit",
    ]
    assert by_index[7].get("note") == "category_invalid"
    assert all("message" not in a for a in accepted)


def test_policy_allows_text_and_disabled_policy():
    policy = ep.normalize_policy({"include": ["deploy"], "exclude": ["secret"]})
    assert ep.policy_allows_text(policy, "Deploy service", topic="ops")[0]
    assert not ep.policy_allows_text(policy, "my secret note")[0]
    assert ep.policy_allows_text(policy, "my secret note")[1].startswith("excluded:")
    assert ep.policy_allows_text(policy, "chatter") == (False, "not_included")
    off = ep.normalize_policy({"enabled": False, "include": ["deploy"]})
    accepted, decisions = ep.apply_policy([{"text": "chatter"}], off)
    assert len(accepted) == 1 and decisions[0]["reason"] == "policy_disabled"


def test_policy_prompt_block_is_trusted_and_only_when_applied():
    policy = ep.normalize_policy({
        "include": ["deploy"], "exclude": ["secret"], "language": "ru",
        "categories": [{"name": "runbook", "description": "Запуск"}],
        "instructions_user": "USER-RULE",
        "instructions_assistant": "ASSISTANT-RULE",
    })
    eff = {"applied": True, "scope": "team", "id": "support",
           "ref": "team:t_support", "version": 3, "policy": policy}
    block = ep.policy_prompt_block(eff)
    assert "team:t_support" in block and '"version": 3' in block
    assert "USER-RULE" in block and "ASSISTANT-RULE" in block
    assert "runbook" in block and "кодом ru" in block
    assert "недоверенные" in block
    assert ep.policy_prompt_block({"applied": False, "policy": policy}) == ""


# --- API политик ------------------------------------------------------------

def _h(token: str = "", team: str = "") -> dict:
    headers: dict[str, str] = {}
    if token:
        headers["X-Context-Token"] = token
    if team:
        headers["X-Context-Team"] = team
    return headers


def _put(client, scope, sid, policy, expected_version=None, headers=None):
    body = {"scope": scope, "id": sid, "policy": policy}
    if expected_version is not None:
        body["expected_version"] = expected_version
    return client.put("/platform/policy", headers=headers or {}, json=body)


def test_policy_api_versions_rbac_and_validation(client):
    initial = client.get("/platform/policy")
    assert initial.status_code == 200
    j = initial.json()
    assert j["exists"] is False and j["version"] == 0
    assert j["scope"] == "tenant" and j["id"] == "default"
    assert client.get("/policy/extraction").json()["applied"] is False

    p1 = {"max_facts_per_message": 3, "include": ["deploy"],
          "categories": [{"name": "runbook", "description": "Запуск"}]}
    r = _put(client, "tenant", "default", p1, expected_version=0)
    assert r.status_code == 200, r.text
    j1 = r.json()
    assert j1["version"] == 1 and j1["exists"] is True
    assert j1["policy"]["max_facts_per_session"] == 100
    assert j1["policy"]["categories"][0]["name"] == "runbook"
    assert _put(client, "tenant", "default", p1, expected_version=0).status_code == 409

    p2 = {"max_facts_per_message": 5, "include": ["release"]}
    r2 = _put(client, "tenant", "default", p2, expected_version=1)
    assert r2.status_code == 200, r2.text
    assert r2.json()["version"] == 2
    hist = client.get("/platform/policy/versions",
                      params={"scope": "tenant", "id": "default"}).json()
    assert [x["version"] for x in hist["items"]] == [2, 1]
    assert hist["items"][1]["policy"]["max_facts_per_message"] == 3
    assert hist["items"][1]["policy"]["include"] == ["deploy"]

    eff = client.get("/policy/extraction").json()
    assert eff["applied"] is True and eff["version"] == 2
    assert eff["ref"] == "tenant:default"
    assert eff["policy"]["include"] == ["release"]

    # Валидация и неизвестные поля — 400, а не молчаливое применение.
    for bad in (
        {"include": "deploy"},
        {"max_facts_per_message": 0},
        {"unknown_field": True},
        {"language": "not a language"},
    ):
        rr = _put(client, "tenant", "default", bad)
        assert rr.status_code == 400
        assert "policy" in rr.json()["detail"] or "include" in rr.json()["detail"] \
            or "max_facts" in rr.json()["detail"] or "language" in rr.json()["detail"]

    # Другой тенант: свой admin может менять только свой store.
    assert client.post("/platform/tenants", json={"slug": "acme"}).status_code == 200
    editor = client.post("/platform/tokens", json={
        "tenant": "acme", "role": "editor"}).json()["token"]
    admin = client.post("/platform/tokens", json={
        "tenant": "acme", "role": "admin"}).json()["token"]
    reader = client.post("/platform/tokens", json={
        "tenant": "acme", "role": "reader"}).json()["token"]
    assert _put(client, "tenant", "acme", {"include": ["acme"]},
                headers=_h(editor)).status_code == 403
    assert _put(client, "tenant", "default", {"include": ["hijack"]},
                headers=_h(admin)).status_code == 403
    assert client.get("/platform/policy", headers=_h(admin)).status_code == 200
    assert _put(client, "tenant", "acme", {"include": ["acme"]},
                headers=_h(admin)).status_code == 200
    assert client.get("/platform/policy", headers=_h(admin)).json()["version"] == 1
    eff_acme = client.get("/policy/extraction", headers=_h(reader)).json()
    assert eff_acme["applied"] is True
    assert eff_acme["ref"] == "tenant:acme"
    # root по-прежнему видит default, а не чужой store.
    assert client.get("/policy/extraction").json()["ref"] == "tenant:default"
    assert client.get("/platform/policy",
                      params={"scope": "tenant", "id": "acme"}).status_code == 200
    # scope=tenant не используется для store команды/профиля.
    assert client.post("/platform/teams", json={"slug": "support"}).status_code == 200
    assert _put(client, "tenant", "t_support", {}).status_code == 400
    assert _put(client, "tenant", "nope", {}).status_code == 404


def test_team_policy_profile_override_and_permissions(client):
    assert client.post("/platform/teams", json={"slug": "support"}).status_code == 200
    assert client.post("/platform/profiles", json={
        "slug": "alice", "team": "support", "role": "admin"}).status_code == 200
    assert client.post("/platform/profiles", json={
        "slug": "bob", "team": "support", "role": "editor"}).status_code == 200
    alice = client.post("/platform/tokens", json={
        "profile": "alice", "role": "admin"}).json()["token"]
    bob = client.post("/platform/tokens", json={
        "profile": "bob", "role": "admin"}).json()["token"]
    team_tok = client.post("/platform/tokens", json={
        "tenant": "t_support", "role": "admin"}).json()["token"]

    assert _put(client, "team", "support",
                {"include": ["teamrule"], "max_facts_per_message": 4}).status_code == 200
    # Участник команды с правом admin может менять командную политику.
    assert _put(client, "team", "support",
                {"include": ["teamrule"], "max_facts_per_message": 4},
                expected_version=1, headers=_h(alice)).status_code == 200
    # Bob — только editor в команде, менять политику не может.
    assert _put(client, "team", "support", {}, headers=_h(bob)).status_code == 403
    # Чужой профиль тоже нельзя.
    assert _put(client, "profile", "alice", {}, headers=_h(bob)).status_code == 403

    # Прямой токен на store команды: политика команды, без профильного override.
    eff_team = client.get("/policy/extraction", headers=_h(team_tok)).json()
    assert eff_team["applied"] is True
    assert eff_team["ref"] == "team:t_support" and eff_team["version"] == 2
    assert eff_team["scope"] == "team" and eff_team["id"] == "support"

    # У alice пока нет личной политики — действует командная.
    eff_alice = client.get("/policy/extraction",
                           headers=_h(alice, "support")).json()
    assert eff_alice["ref"] == "team:t_support"
    # Bob (тоже через team header) видит ту же командную политику.
    assert client.get("/policy/extraction", headers=_h(bob, "support")).json()[
        "ref"] == "team:t_support"

    # Профильная политика переопределяет командную только для alice.
    r = _put(client, "profile", "alice", {
        "include": ["profilerule"], "language": "ru",
        "categories": [{"name": "personal", "description": "Личное"}]},
        headers=_h(alice))
    assert r.status_code == 200, r.text
    eff_alice = client.get("/policy/extraction",
                           headers=_h(alice, "support")).json()
    assert eff_alice["applied"] is True
    assert eff_alice["ref"] == "profile:u_alice" and eff_alice["version"] == 1
    assert eff_alice["policy"]["include"] == ["profilerule"]
    # Bob по-прежнему получает командную.
    assert client.get("/policy/extraction", headers=_h(bob, "support")).json()[
        "ref"] == "team:t_support"

    # Отключённая профильная политика не откатывается к командной.
    r = _put(client, "profile", "alice",
             {"enabled": False, "include": ["profilerule"]},
             headers=_h(alice))
    assert r.status_code == 200 and r.json()["version"] == 2
    eff_alice = client.get("/policy/extraction",
                           headers=_h(alice, "support")).json()
    assert eff_alice["applied"] is False
    assert eff_alice["ref"] == "profile:u_alice"
    assert eff_alice["reason"] == "disabled" and eff_alice["policy"]["enabled"] is False

    # Без team-заголовка токен alice работает со своим личным store.
    eff_personal = client.get("/policy/extraction", headers=_h(alice)).json()
    assert eff_personal["ref"] == "profile:u_alice"
    # root может управлять любой областью.
    assert _put(client, "profile", "alice", {"include": ["root"]}).status_code == 200
    assert _put(client, "profile", "alice", {}).status_code == 200
