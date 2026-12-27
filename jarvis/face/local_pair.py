"""FACELOCAL1: the window on the service's own PC pairs itself, with no human step.

At service start ensure() leaves a valid device key for 127.0.0.1:<port> in that user's keystore.
Pure logic over an injected devices.Registry and keystore.KeyStore; no network, no ctypes.
* Local identity is the device id stored here, never the name: every other live device named
  LOCAL_NAME (an old local pairing, or a remote one that took the name) is revoked.
* Never two live local devices, never a live local device without a stored key.
* Refusal("registry_busy") means try again: another writer holds the registry. It says nothing about the
  stored key, so nothing is revoked or paired because of it. The same holds for registry_unreadable, the
  answer when the registry or its lock file cannot be used at all.
* Every outcome is a LocalDevice or a Refusal; the code and the key never leave this module.
"""
from __future__ import annotations

from dataclasses import dataclass

from jarvis.face.devices import MAX_DEVICES, Paired, Refusal, RegistryBusy
from jarvis.face.keystore import PORT_MAX, PORT_MIN, DeviceKey
from jarvis.face.keystore import Refusal as StoreRefusal

LOCAL_NAME = "local window"
LOCAL_IP = "127.0.0.1"
_FAILED = object()  # what a call that raised returns: never None (save's success), never a valid value
_BUSY = Refusal("registry_busy")


@dataclass(frozen=True)
class LocalDevice:
    device_id: str


def _call(fn, *args):
    """fn(*args), _BUSY when the registry is held, or _FAILED when it raises; the exception (which may carry a
    secret) is dropped."""
    try:
        return fn(*args)
    except RegistryBusy:
        return _BUSY
    except Exception:
        return _FAILED


def _live_local(listed):
    return [d for d in listed if not d.revoked and d.name == LOCAL_NAME]


def _revoke_local(devices, keep=None):
    """Revoke every live LOCAL_NAME device except keep: None when done, else the Refusal that says why not."""
    listed = _call(devices.list)
    if type(listed) is not tuple:
        return Refusal("revoke_failed")
    for device in _live_local(listed):
        if device.id != keep:
            done = _call(devices.revoke, device.id)
            if getattr(done, "revoked", False) is not True:
                return _BUSY if done is _BUSY else Refusal("revoke_failed")
    return None


def _stored_id(devices, store, port, now, listed):
    """The stored key's device id when it is a live local device for 127.0.0.1:port, None when
    it is not, or the registry's Refusal when it could not say: held (busy) or unusable (unreadable)."""
    if _call(store.load_address) != (LOCAL_IP, port):
        return None
    key = _call(store.load)
    if not isinstance(key, DeviceKey):
        return None
    found = _call(devices.check, key.reveal(), now)
    if type(found) is Refusal and found.reason in ("registry_busy", "registry_unreadable"):
        return found
    return found if type(found) is str and found in {d.id for d in _live_local(listed)} else None


def ensure(devices, store, port, now):
    """LocalDevice(device_id) for the window on this PC, or Refusal; never raises.
    lock_refusal is asked before the revoke and pair calls, not together with them: a writer that takes the lock in
    between and keeps it past LOCK_WAIT leaves the device refused in memory and a Refusal here (it fails closed)."""
    if type(port) is not int or not PORT_MIN <= port <= PORT_MAX:
        return Refusal("bad_port")
    if store is None or isinstance(store, StoreRefusal):  # keystore.default() refused: no DPAPI, no LOCALAPPDATA
        return Refusal("keystore_unavailable")
    listed = _call(devices.list)
    if type(listed) is not tuple:
        return Refusal("registry_unreadable")
    kept = _stored_id(devices, store, port, now, listed)
    if type(kept) is Refusal:
        return kept
    if kept is None and sum(not d.revoked for d in listed) >= MAX_DEVICES and not _live_local(listed):
        return Refusal("device_cap")
    if kept is None or any(d.id != kept for d in _live_local(listed)):
        # a revoke refuses the device in memory even when it is not written: ask for the lock before the first one
        unusable = _call(devices.lock_refusal)
        if unusable is not None:
            return unusable if type(unusable) is Refusal else Refusal("registry_unreadable")
    if kept is not None:
        return _revoke_local(devices, keep=kept) or LocalDevice(kept)
    failed = _revoke_local(devices)
    if failed is not None:
        return failed
    code = _call(devices.issue_code, now)
    paired = _call(devices.pair, code, LOCAL_NAME, now) if type(code) is str else None
    if paired in (_BUSY, Refusal("registry_unreadable")):
        return paired  # nothing was written, so there is nothing to clean up
    if not isinstance(paired, Paired):
        _revoke_local(devices)  # a pair that raised after writing must not leave a keyless device
        return Refusal("device_cap" if getattr(paired, "reason", "") == "too_many_devices" else "pair_failed")
    if _call(store.save, paired.key) is not None or _call(store.save_address, LOCAL_IP, port) is not None:
        _revoke_local(devices)
        return Refusal("keystore_save_failed")
    return LocalDevice(paired.device.id)
