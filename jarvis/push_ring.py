"""Make the operator's phone ring through Pushover, with one fixed sentence.

ring() sends TEXT and nothing else: no parameter reaches the text, a title, a url or an
attachment. The phone repeats the alert until it is acknowledged, or until stop() cancels it.
Facts: https://pushover.net/api (priority 2 = emergency, retry >= 30 s, expire <= 10800 s,
at most 50 repeats).

Nothing here retries, logs, reads a clock or writes a file. The caller hands in the state of
the limit, the time and a compare-and-set for that state (see ring). Every outcome is a typed
result; no exception text is kept, because it could quote a key.
"""

import contextlib
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from jarvis import telegram_token
from jarvis.telegram_token import Token

HOST = "api.pushover.net"
TEXT = "JARVIS: acil uyarı var. Ayrıntı Telegram'da."
PRIORITY = 2
RETRY_S = 60
EXPIRE_S = 3000  # 50 repeats, the most that Pushover makes
TIMEOUT_S = 10  # for each step of the socket; attn_service limits the whole call
MAX_ANSWER_BYTES = 16 * 1024

APP_TARGET = "pushover-app"
USER_TARGET = "pushover-user"

RING_GAP_S = 5 * 60
DAY_S = 24 * 60 * 60  # a rolling day, so midnight does not open a second dozen
RINGS_PER_DAY = 12

_MESSAGES = "/1/messages.json"
_ID = re.compile(r"[A-Za-z0-9]{30}")  # keys and receipts have the same form
_PATHS = re.compile(r"/1/messages\.json|/1/receipts/[A-Za-z0-9]{30}/cancel\.json")


@dataclass(frozen=True, slots=True)
class Ringing:
    receipt: str  # for stop()


@dataclass(frozen=True, slots=True)
class Stopped:
    pass


@dataclass(frozen=True, slots=True)
class Refused:
    """Not done, and the same call must not be made again as it is."""

    reason: str
    status: int | None = None


@dataclass(frozen=True, slots=True)
class Failed:
    """Trouble on the way or at Pushover. The phone may ring all the same."""

    kind: str  # timeout | network | http_status | too_large | bad_response
    status: int | None = None


def _well_formed(text: object) -> bool:
    return type(text) is str and _ID.fullmatch(text) is not None


@dataclass(frozen=True, slots=True)
class Keys:
    """Both keys, each in a Token: masked in every text form, no pickle."""

    app: Token
    user: Token

    def __post_init__(self) -> None:
        for key in (self.app, self.user):
            if type(key) is not Token or not _well_formed(key.value()):
                raise ValueError("malformed key")


Reader = Callable[[str], "str | None"]
Transport = Callable[[urllib.request.Request, float], object]
State = tuple[int, ...]  # when the last rings were claimed, in whole unix seconds
Claim = Callable[[State, State], bool]


def read_keys(reader: Reader | None = None) -> Keys | Refused:
    """Both keys from the Windows Credential Manager. reader(target) -> str, None = no entry.

    The default reader is the one of telegram_token. It reads an entry as UTF-16LE first, as
    cmdkey and the Windows dialog store it; a key stored as UTF-8 is refused as malformed.
    """
    if reader is None:
        if sys.platform != "win32":
            return Refused("not_windows")
        reader = telegram_token._cred_read
    found = []
    for target in (APP_TARGET, USER_TARGET):
        try:
            raw = reader(target)
        except Exception:  # its text may quote the entry
            return Refused("read_error")
        if raw is None:
            return Refused("missing")
        if not _well_formed(raw):
            return Refused("malformed")
        found.append(Token(raw))
    return Keys(*found)


def default_opener() -> urllib.request.OpenerDirector:
    """HTTPS only, certificates checked, no proxy; a redirect is an error, never followed."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        urllib.request.HTTPDefaultErrorHandler(),  # every non-2xx, 3xx included, raises
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def https_transport(request: urllib.request.Request, timeout: float) -> object:
    """The real transport for ring() and stop(): one host, two paths, one try."""
    if (request.type != "https" or request.host != HOST
            or _PATHS.fullmatch(request.selector) is None):
        raise ValueError("not a Pushover request of this module")
    return default_opener().open(request, timeout=timeout)


def ring(keys: Keys, transport: Transport, *, state: State, now: int,
         claim: Claim) -> Ringing | Refused | Failed:
    """Ring once, if the limit allows it.

    state is what the caller has stored, () at first. claim(state, new_state) must store
    new_state in one atomic step, only while state is still the stored one, and return True;
    it is called once, before the send. The claim is never given back: after a Failed nobody
    knows whether the phone rings, and a Refused call must not be repeated as it is.
    """
    if type(keys) is not Keys:
        return Refused("invalid_keys")
    if not callable(transport):  # known before the claim: nothing can ring, so no ring is used up
        return Refused("invalid_transport")
    new_state = _next_state(state, now)
    if type(new_state) is Refused:
        return new_state
    try:
        claimed = claim(state, new_state)
    except Exception:
        return Refused("claim_failed")
    if claimed is not True:
        return Refused("not_claimed")
    answer = _post(keys, _MESSAGES, {
        "user": keys.user.value(), "message": TEXT,
        "priority": PRIORITY, "retry": RETRY_S, "expire": EXPIRE_S,
    }, transport)
    if type(answer) is not dict:
        return answer
    receipt = answer.get("receipt")
    if not _is_receipt(keys, receipt):
        return Failed("bad_response")
    return Ringing(receipt)


def stop(keys: Keys, receipt: str, transport: Transport) -> Stopped | Refused | Failed:
    """End the repeats of one ring, when the alert was seen elsewhere."""
    if type(keys) is not Keys:
        return Refused("invalid_keys")
    if not _is_receipt(keys, receipt):
        return Refused("invalid_receipt")
    answer = _post(keys, f"/1/receipts/{receipt}/cancel.json", {}, transport)
    return Stopped() if type(answer) is dict else answer


def _is_receipt(keys: Keys, receipt: object) -> bool:
    """A key has the form of a receipt; it must reach neither a result nor a path."""
    return _well_formed(receipt) and receipt not in (keys.app.value(), keys.user.value())


def _next_state(state: State, now: int) -> State | Refused:
    if type(now) is not int:
        return Refused("invalid_time")
    if (type(state) is not tuple or len(state) > RINGS_PER_DAY
            or any(type(at) is not int for at in state)):
        return Refused("invalid_state")
    # More than a day ahead is no ring of today but one written by a wrong clock: it is left out,
    # or it would silence every urgent ring until the clock has passed it.
    state = tuple(at for at in state if at - now <= DAY_S)
    # Another time after now (the clock went back) counts as just rung: the limit stays shut.
    if any(now - at < RING_GAP_S for at in state):
        return Refused("too_soon")
    today = tuple(at for at in state if now - at < DAY_S)
    if len(today) >= RINGS_PER_DAY:
        return Refused("day_limit")
    return (*today, now)


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def _trouble(err: Exception) -> Failed:
    cause = err.reason if isinstance(err, urllib.error.URLError) else err
    return Failed("timeout" if isinstance(cause, TimeoutError) else "network")


def _post(keys: Keys, path: str, fields: dict[str, object],
          transport: Transport) -> dict[str, object] | Refused | Failed:
    """One POST, one try. The parsed answer only when Pushover says that it was done."""
    form = urllib.parse.urlencode({"token": keys.app.value(), **fields})
    request = urllib.request.Request(
        f"https://{HOST}{path}", data=form.encode("ascii"), method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        response = transport(request, TIMEOUT_S)
    except urllib.error.HTTPError as err:  # non-2xx from the default opener
        response = err
    except Exception as err:
        return _trouble(err)
    try:
        return _read(response)
    except Exception as err:
        return _trouble(err)
    finally:
        with contextlib.suppress(Exception):
            response.close()


def _read(response: object) -> dict[str, object] | Refused | Failed:
    status = getattr(response, "status", None)
    if type(status) is not int:
        return Failed("bad_response")
    if 300 <= status < 400:
        return Refused("redirect", status)
    if 400 <= status < 500:
        return Refused("client_error", status)
    if status != 200:
        return Failed("http_status", status)
    raw = response.read(MAX_ANSWER_BYTES + 1)
    if len(raw) > MAX_ANSWER_BYTES:
        return Failed("too_large")
    try:
        answer = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError):
        return Failed("bad_response")
    if type(answer) is not dict or type(answer.get("status")) is not int or answer["status"] != 1:
        return Failed("bad_response")
    return answer
