"""Select the window header's status word and tone."""

WORDS = (
    "Örnek veri",
    "Eşleştirilmedi",
    "Sürüm uyuşmuyor",
    "Servis çalışmıyor",
    "Predator'a ulaşılamıyor",
    "Bağlanıyor",
    "Senden bekliyor",
    "Düşünüyor",
    "Dinliyor",
    "Konuşuyor",
    "Hazır",
    "Bilinmiyor",
)


def _text(value: object) -> str:
    if type(value) is str:
        return value
    if issubclass(type(value), str):
        try:
            # Use the subclass's str() result with plain string comparisons.
            return str.__str__(str(value))
        except BaseException:
            return ""
    return ""


def word(mode, link, ring, address="", reason="", waiting=0) -> dict[str, str]:
    """Return the first matching header status. waiting: typed turns queued (TURNQUEUE1R)."""
    mode = _text(mode)
    if mode == "sample":
        return {"word": "Örnek veri", "tone": "busy"}
    if mode == "unpaired":
        return {"word": "Eşleştirilmedi", "tone": "down"}
    if _text(reason) == "wire_version":
        return {"word": "Sürüm uyuşmuyor", "tone": "down"}

    link = _text(link)
    if link == "unreachable":
        if _text(address).startswith("127."):
            return {"word": "Servis çalışmıyor", "tone": "down"}
        return {"word": "Predator'a ulaşılamıyor", "tone": "down"}
    if link == "unknown":
        return {"word": "Bağlanıyor", "tone": "busy"}

    ring = _text(ring)
    if ring == "needs_you":
        return {"word": "Senden bekliyor", "tone": "needs_you"}
    if ring in ("thinking", "understanding"):
        if type(waiting) is int and 1 <= waiting <= 3:  # a plain int only; port caps it at WAITING_MAX
            return {"word": f"sırada ({waiting})", "tone": "busy"}
        return {"word": "Düşünüyor", "tone": "busy"}
    if ring == "listening":
        return {"word": "Dinliyor", "tone": "busy"}
    if ring == "speaking":
        return {"word": "Konuşuyor", "tone": "busy"}
    if link == "ok" and ring == "idle":
        return {"word": "Hazır", "tone": "ok"}
    return {"word": "Bilinmiyor", "tone": "busy"}
