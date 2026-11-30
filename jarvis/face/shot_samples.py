"""Made-up face values for visual checks: one plain dict of face properties per named state.

No imports, files, network or clock: every call builds fresh literals, so a caller may change what it gets.
"""

_PLAN_TITLE = "Sırayı değiştir: önce yüz ve beyin, N6 yanında sürsün"
_PLAN_BODY = "Dayanak: 00:51 ve 00:55'teki sözlerin. Onaylarsan karar kaydına işlenir; süre dolarsa ret sayılır."


def _card(card_id, class_label, title, body, waiting, left, can_decide, lock_note, result):
    return {"cardId": card_id, "title": title, "body": body, "classLabel": class_label, "waiting": waiting,
            "leftLabel": left, "canDecide": can_decide, "lockNote": lock_note, "basisAvailable": False,
            "resultLabel": result}


def _pair(status, message):
    return {"address": "127.0.0.1", "port": "48117", "code": "", "name": "Nitro", "status": status,
            "message": message, "errors": {}, "canSubmit": False}


def _topic(topic_id, title, age, summary, current=False, needs_you=False):
    return {"topicId": topic_id, "title": title, "ageLabel": age, "summary": summary, "current": current,
            "needsYou": needs_you}


def _board():
    return {
        "state": "ok", "updatedLabel": "Çalışıyor · 2 dk önce", "lanesRunning": "2", "lanesMax": "4",
        "readyLabel": "hazır bekleyen 3 dilim", "waiting": "1", "usagePct": 42, "planPct": 55, "limitPct": 95,
        "usageLabel": "%42", "usageDetail": "plan çizgisi %55 · sıfırlanmada tahmin %70",
        "resetLabel": "sıfırlanma Pzt 11:00 · 3 gün kaldı", "todayCount": "5", "todayDetail": "",
        "lanes": [{"id": "FACEDEMO1", "doing": "test koşuyor", "age": "4 dk"},
                  {"id": "TALKDEMO2", "doing": "rapor yazıyor", "age": "12 dk"}],
        "idleLabel": "2 hat boşta · sıradaki: FACEDEMO3", "plan": [], "summary": "",
    }


def samples() -> dict:
    """Return name -> face values for each visual-check state."""
    return {
        "card_plan_local": {"cards": {"c1": _card(
            "c1", "Plan", _PLAN_TITLE, _PLAN_BODY, True, "4 dk kaldı", True, "", "")}},
        "card_security_remote": {"cards": {"c2": _card(
            "c2", "Güvenlik", "Korumalı dosya değişikliği için anahtar",
            "Ayar dosyasına tek satır eklenecek; başka dosyaya dokunulmaz.", True, "4 dk kaldı", False,
            "Bu onay yalnız Predator'daki pencereden verilir.", "")}},
        "card_decided": {"cards": {"c3": _card(
            "c3", "Plan", _PLAN_TITLE, _PLAN_BODY, False, "", False, "", "Onaylandı · 12:04")}},
        # No retry command exists on main, so the error notice offers no action (K8).
        "notice_error": {"notices": {"n1": {"kind": "error", "strong": "Cevap üretilemedi.",
                                            "text": "Sözün kayıtta duruyor, kaybolmadı.",
                                            "actionLabel": "", "actionId": ""}}},
        "notice_secret": {"notices": {"n2": {"kind": "secret", "strong": "", "text": "Telefona giden kopya: ",
                                             "mono": "[gizli içerik var; PC'de bak]",
                                             "tail": " · asıl metin yalnız burada."}}},
        "pair_start": {"pair": {"address": "", "port": "48117", "code": "", "name": "", "status": "idle",
                                "message": "", "errors": {}, "canSubmit": False}},
        "pair_failed": {"pair": _pair("failed", "Kod yanlış ya da süresi dolmuş. Predator'dan yeni kod al.")},
        "pair_done": {"pair": _pair("done", "Eşleşti")},
        "pair_code": {"pairCode": {"visible": True, "codeText": "1234 5678", "leftLabel": "4:59",
                                   "note": "Bu kodu öbür bilgisayardaki pencereye yaz. Kod bir kez kullanılır."}},
        "pane_kalanlar": {"pane": {"tab": "kalanlar"}, "remaining": {
            "title": "Kalanlar", "updatedLabel": "bugün 09:40", "rows": [
                {"part": "Yeni yüz", "work": "Onay kartı ve uyarı şeridi", "status": "sürüyor", "tone": "normal"},
                {"part": "Mikrofon", "work": "Cihaz seçimini onayla", "status": "senden bekliyor",
                 "tone": "needs_you"},
                {"part": "Telefon", "work": "Sesli mesaj akışı", "status": "sonra", "tone": "later"},
                {"part": "Rapor", "work": "Haftalık özet", "status": "bitti", "tone": "normal"},
            ]}},
        "pane_konveyor": {"pane": {"tab": "konveyor"}, "board": _board()},
        "rail_four_topics": {"topics": {"groupLabel": "Bu proje", "items": [
            _topic("t1", "Konuşma yüzü", "2 sa", "Ray ve kart düzeni.", current=True),
            _topic("t2", "Telefon", "dün", "Telegram bağlantısı.", needs_you=True),
            _topic("t3", "Mikrofon", "3 gün", "Ses seviyesi."),
            _topic("t4", "Kurulum", "1 hf", "Paket."),
        ]}},
        # "statuses" is a placeholder key: main has no header-status face binding yet; rename it to that binding's name when it lands.
        "status_each_tone": {"statuses": [
            {"word": "Hazır", "tone": "ok"},
            {"word": "Düşünüyor", "tone": "busy"},
            {"word": "Senden bekliyor", "tone": "needs_you"},
            {"word": "Predator'a ulaşılamıyor", "tone": "down"},
        ]},
    }
