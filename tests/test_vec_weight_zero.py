"""vec_w=0 вЂ” СЌС‚Рѕ В«РєР°РЅР°Р»Р° РЅРµС‚В», Р° РЅРµ В«РєР°РЅР°Р» СЃ РЅСѓР»РµРІС‹Рј РІРєР»Р°РґРѕРјВ».

Р”Рѕ С„РёРєСЃР° /recall РїСЂРё vec_w=0 РІСЃС‘ СЂР°РІРЅРѕ:
  * СЃС‡РёС‚Р°Р» СЌРјР±РµРґРґРёРЅРі Р·Р°РїСЂРѕСЃР° (412 РјСЃ РїСЂРѕС‚РёРІ 157 РЅР° С‚РѕРј Р¶Рµ РёРЅСЃС‚Р°РЅСЃРµ);
  * РІР»РёРІР°Р» РЅР°Р№РґРµРЅРЅС‹Рµ РІРµРєС‚РѕСЂРѕРј С„Р°РєС‚С‹ РІ РІС‹РґР°С‡Сѓ СЃРѕ СЃРєРѕСЂРѕРј 0.0, Рё РѕРЅРё РІС‹С‚РµСЃРЅСЏР»Рё
    Р»РµРєСЃРёС‡РµСЃРєРёРµ С…РёС‚С‹ (Р·Р°РјРµСЂ РЅР° 220 РєРµР№СЃР°С…: 152 РїРѕРїР°РґР°РЅРёСЏ РїСЂРѕС‚РёРІ 158 Р±РµР· РІРµРєС‚РѕСЂР°).
"""

import anamnesis


def _seed(client, texts):
    for t in texts:
        r = client.post("/remember", json={"text": t, "topic": "t", "kind": "fact"})
        assert r.status_code == 200, r.text


def test_vec_w_zero_does_not_call_embedder(client, monkeypatch):
    _seed(client, ["Р°Р»СЊС„Р° Р·Р°РїРёСЃСЊ РїСЂРѕ РµР¶РёРєРѕРІ", "Р±РµС‚Р° Р·Р°РїРёСЃСЊ РїСЂРѕ РєРѕС‚РёРєРѕРІ"])

    calls = []

    async def boom(text):
        calls.append(text)
        raise AssertionError("СЌРјР±РµРґРґРёРЅРі РїСЂРё vec_w=0 РЅРµ РЅСѓР¶РµРЅ")

    monkeypatch.setattr(anamnesis, "_embed", boom)
    r = client.get("/recall", params={"q": "РµР¶РёРєРё", "vec_w": 0, "fts_w": 1,
                                      "ent_w": 0, "track_hits": "false"})
    assert r.status_code == 200, r.text
    assert calls == []
    assert r.json()["items"], "Р»РµРєСЃРёС‡РµСЃРєРёР№ РєР°РЅР°Р» РѕР±СЏР·Р°РЅ РѕС‚РґР°С‚СЊ С…РѕС‚СЊ С‡С‚Рѕ-С‚Рѕ"


def test_vec_w_positive_still_embeds(client, monkeypatch):
    _seed(client, ["РґРµР»СЊС‚Р° Р·Р°РїРёСЃСЊ РїСЂРѕ СЃСѓСЃР»РёРєРѕРІ"])
    calls = []

    async def fake_embed(text):
        calls.append(text)
        return [0.0] * 1024

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    monkeypatch.setattr(anamnesis, "_vec_ready", False)
    r = client.get("/recall", params={"q": "СЃСѓСЃР»РёРєРё", "vec_w": 0.5, "fts_w": 1,
                                      "ent_w": 0, "track_hits": "false"})
    assert r.status_code == 200, r.text
    assert calls == ["СЃСѓСЃР»РёРєРё"], "РїСЂРё vec_w>0 СЌРјР±РµРґРґРёРЅРі РѕР±СЏР·Р°С‚РµР»РµРЅ"

