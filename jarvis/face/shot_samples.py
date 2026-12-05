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
        "readyLabel": "hazır bekleyen 3 dilim", "waiting": "", "usagePct": 42, "planPct": 55, "limitPct": 95,
        "usageLabel": "%42", "usageDetail": "plan çizgisi %55 · sıfırlanmada tahmin %70",
        "resetLabel": "sıfırlanma Pzt 11:00 · 3 gün kaldı", "todayCount": "5", "todayDetail": "",
        "lanes": [{"id": "FACEDEMO1", "title": "bilinmiyor", "model": "bilinmiyor", "doing": "test koşuyor", "age": "4 dk"},
                  {"id": "TALKDEMO2", "title": "bilinmiyor", "model": "bilinmiyor", "doing": "rapor yazıyor",
                   "age": "12 dk"}],
        "idleLabel": "2 hat boşta · sıradaki: FACEDEMO3", "staleMark": "", "readError": "", "conveyorLabel": "",
        "queue": [], "plan": [], "summary": "",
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
        **_canvas(),
    }


# FACECILA12: one sample per canvas surface, named f<frame>_ (1 Main, 2 Durumlar, 3 Halka, 4 Tam, 5 AltCubuk,
# 6 Konveyor, 7 Kisayol); every text is copied from the canvas frame, no field the view model lacks.
_LONG = ("Bu şu anki haliyle küçücük bir chat sayfası gibi. Bizim mesajlarımız genelde çok uzun oluyor, o kadar "
         "küçük satırlara sığmaz; daha okunaklı bir şey lazım. Bir de N6 sırasında kiminle konuşacağım? Bunu "
         "bitirip doğrudan JARVIS'le konuşmaya başlayayım mı?")
_SHORT = "Kabuğu ilk kez nasıl açıp bakacağım, bir de N6 sırasında ne değişecek?"
_ANSWER = ("N6 bitene kadar dosya üzerinden konuşmak seni yavaşlatıyor. Pencere, konuşma servisi ve salt okuma "
           "sınırlı beyin oturumu hazır olduğunda doğrudan JARVIS'le konuşursun; N6 hatlarda devam eder.")
_DOCK = "JARVIS'e masaüstünden konuşayım; söylediğim küçük kutuda dursun, okuyup göndereyim."


def _s(text):
    return [{"s": text, "b": False, "i": False, "c": False, "href": ""}]


def _b(kind, **given):
    return {"t": kind, "level": 0, "spans": [], "items": [], "head": [], "rows": [], "align": [], "lang": "",
            "text": "", **given}


def _row(who, at, blocks, source="", voice=-1, minutes=0, kind="text"):
    return {"kind": kind, "who": who, "sourceLabel": source, "time": at, "voiceSeconds": voice,
            "readMinutes": minutes, "blocks": blocks, "cardId": "", "chips": [], "system": kind == "earlier"}


def _table():
    return _b("table", head=[_s("Parça"), _s("Ne yapar"), _s("Durum")], align=["", "", ""], rows=[
        [_s("Pencere"), _s("Uzun metni okunur gösterir"), _s("Tasarımda")],
        [_s("Konuşma servisi"), _s("Tek kayıt, iki görünüm"), _s("Son düzeltmede")],
        [_s("Beyin oturumu"), _s("Repoyu yalnız okur"), _s("İncelemede")],
        [_s("Canlı deneme"), _s("Sınırların canlı kanıtı"), _s("Senin iznini bekliyor")]])


def _main_reply():
    return [_b("h", level=2, spans=_s("Evet: önce yüz ve beyin, N6 yanında sürer")), _b("p", spans=_s(_ANSWER)),
            _b("h", level=3, spans=_s("En az ne lazım")), _table()]


def _composer(state="empty", **given):
    return {"state": state, "text": "", "canSend": False, "sendReason": "internal", "talkLabel": "Konuş",
            "elapsed": -1, "mode": "yazili", "corrections": [], "splitNote": "", **given}


def _canvas():
    header = {"status": {"word": "Hazır", "tone": "ok"}, "ring": "idle", "link": "ok"}
    understood = _composer("understood", text=_LONG, canSend=True, sendReason="",
                           corrections=[["çağrış", "JARVIS"], ["en altı", "N6"]])
    return {
        "f1_header_full": header,
        "f1_header_reader": dict(header),
        "f1_turn_blocks": {"rows": {"j2": _row("jarvis", "00:57", [
            _b("h", level=2, spans=_s("Pencereyi açmak ve ilk bakış")),
            _b("p", spans=_s("Pencere örnek veriyle kendi başına açılır; hiçbir şeye bağlı değildir. Bakarken üç "
                             "şeye dikkat et, gerisini ben düzeltirim.")),
            _b("ol", items=[_s("Uzun bir cevabı kaydırmadan rahat okuyabiliyor musun?"),
                            _s("Halkanın altı durumu birbirinden ayırt ediliyor mu?"),
                            _s("Alt çubuktaki düğmelerin hepsine fareyle tek hamlede ulaşıyor musun?")]),
            _b("code", lang="powershell", text="python -m jarvis.face.shell"),
            _b("note", text="Not.", spans=_s("Tablo, dosya ya da kod istediğinde sağdaki bölme açılır; konuşma "
                                             "yerinde kalır.")),
            _b("p", spans=_s("N6 hatlarda aynı hızla sürer. Değişen tek şey, senin konuştuğun yer: dosya "
                             "aktarımı yerine bu pencere."))], minutes=3)}},
        "f1_salih_long": {"rows": {"s1": _row("salih", "00:51", [_b("p", spans=_s(_LONG))], "Telefon")}},
        "f1_salih_short": {"rows": {"s2": _row("salih", "00:55", [_b("p", spans=_s(_SHORT))])}},
        "f1_reply_actions": {"rows": {"j1": _row("jarvis", "00:53", [_b("p", spans=_s(_ANSWER))])}},
        "f1_turns_collapsed": {"rows": {"e1": _row("jarvis", "23:10 – 00:40", [], minutes=14, kind="earlier"),
                                        "s1": _row("salih", "00:51", [_b("p", spans=_s(_LONG))], "Telefon")}},
        "f1_turn_read_minutes": {"rows": {"j1": _row("jarvis", "00:53", _main_reply(), minutes=2)}},
        "f2_card_basis": {"cards": {"c4": {**_card("c4", "Plan", _PLAN_TITLE, _PLAN_BODY, True, "4 dk kaldı", True,
                                                   "", ""), "basisAvailable": True}}},
        "f2_notice_info": {"notices": {"n3": {"kind": "info", "strong": "Telefon bağlantısı yok.",
                                              "text": "Yazdıkların kayıtta; bağlanınca sırayla gider.",
                                              "actionLabel": "", "actionId": ""}}},
        "f3_ring_idle": {"composer": _composer(), "ring": "idle"},
        "f3_ring_listening": {"composer": _composer("listening", talkLabel="Bitir", elapsed=12), "ring": "listening"},
        "f3_ring_needs_you": {"composer": _composer(), "ring": "needs_you"},
        "f4_rail_recap": {"topics": {"groupLabel": "JARVIS geliştirme", "items": [
            _topic("t1", "Yeni yüz", "az önce", "Okuma penceresi, halka ve onay kartı taslakta.", current=True),
            _topic("t2", "N6", "2 saat önce", "Kalan parçalar hatlarda sürüyor."),
            _topic("t3", "CI hızı", "dün", "Parça sayısı arttı; gölge iş ölçüyor."),
            _topic("t4", "API kredisi", "", "Günlük tavan kararı açık.", needs_you=True),
        ]}, "recapAvailable": True},
        "f5_composer_idle": {"composer": _composer()},
        "f5_composer_typing": {"composer": _composer("typing", text=_SHORT, canSend=True, sendReason="")},
        "f5_composer_listening": {"composer": _composer("listening", talkLabel="Bitir", elapsed=12),
                                  "talkAvailable": True},
        "f5_composer_understood": {"composer": understood},
        "f5_talk_available": {"composer": _composer(), "talkAvailable": True},
        "f6_konveyor_quota": {"pane": {"tab": "konveyor"}, "board": {
            **_board(), "updatedLabel": "Çalışıyor · 3 dk önce", "lanesMax": "8", "readyLabel": "hazır bekleyen 6 dilim",
            "usagePct": 79, "planPct": 76, "usageLabel": "%79",
            "usageDetail": "plan çizgisi %76 · sıfırlanmada tahmin %94",
            "resetLabel": "sıfırlanma Prş 22:00 · 20 sa kaldı", "todayCount": "14",
            "todayDetail": "dün 16 · önceki gün 17",
            "lanes": [{"id": "TALKCORE1", "title": "Konuşma çekirdeği", "model": "opus / high", "doing": "yazılıyor",
                       "age": "18 dk"},
                      {"id": "INT-TRAIN70", "title": "Entegrasyon", "model": "sonnet", "doing": "CI bekliyor",
                       "age": "28 dk"}],
            "idleLabel": "6 hat boşta · sıradaki: BRAINPORT1",
            "plan": [{"label": label, "current": False} for label in ("TALKCORE1", "BRAINPORT1", "FACEMD1 · FACEGEO1", "N6")],
            "summary": "Yeni yüz ve beyin öne alındı. Büyük konuşma servisi parkta, küçük çekirdek sırada."}},
        "f7_dock_open": {"composer": _composer("understood", text=_DOCK, canSend=True, sendReason="",
                                               corrections=[["çağrış", "JARVIS"]]), "ring": "idle",
                         "talkAvailable": True},
        "f7_dock_closed": {"composer": _composer(), "ring": "idle", "talkAvailable": True},
    }
