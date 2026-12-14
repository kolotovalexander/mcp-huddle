"""``message_send`` / ``message_targets`` orchestration.

Ties together target resolution, the hops/idempotency guards, the envelope,
the ordered postmen in :mod:`.methods`, and the delivery log. See
``docs/delivery.md`` for the full behavioral contract.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Optional

from . import caller as caller_mod
from . import config as delivery_config
from . import envelope as envelope_mod
from . import idempotency
from . import methods
from . import native_route
from . import ownership
from . import resume_watch
from . import targets as targets_mod

# "native"/"resume" tokens in a harness's configured order map to one
# concrete method id per harness.
_NATIVE_METHOD = {
    "claude": "claude.native",
    "codex": "codex.native",
    "hermes": "hermes.native",
    "opencode": "opencode.native",
}
_RESUME_METHOD = {
    "claude": "claude.resume",
    "codex": "codex.resume",
    "hermes": "hermes.resume",
    "opencode": "opencode.resume",
    "agy": "agy.resume",
}


def _method_id(harness: str, token: str) -> str:
    if token == "spool":
        return "spool"
    if token == "native":
        return _NATIVE_METHOD.get(harness, f"{harness}.native")
    if token == "resume":
        return _RESUME_METHOD.get(harness, f"{harness}.resume")
    if "." in token:
        return token
    return f"{harness}.{token}"


def _applicability_skip_reason(method_id: str, target: targets_mod.Target,
                                cfg: delivery_config.DeliveryConfig) -> Optional[str]:
    """Return why `method_id` should not even be attempted for this target,
    or None if it's worth trying."""
    if method_id == "claude.native" and target.live is not True:
        # Tri-state: only a confirmed-alive session (pid alive AND socket
        # reachable) is native-eligible -- an "unknown" state (None) must
        # not be treated as good enough, same as a confirmed-dead one.
        return "target is not live" if target.live is False else "target liveness is unknown"
    if method_id == "claude.resume" and target.live is not False:
        # Only a *confirmed dead* session may be resumed -- "live" and
        # "unknown" both block it (an unknown state falls through to spool
        # instead of risking a fork of a possibly-live session's history).
        return "target is live; claude.native is used instead" if target.live else \
            "target liveness is unknown; refusing to risk forking a possibly-live session"
    hermes_kind = (target.extra or {}).get("hermes_kind")
    if method_id == "hermes.native":
        if hermes_kind == "session":
            return "target is a hermes session id, not a peer -- hermes.native needs hermes:peer:<peer[/agent]>"
        if not (target.extra or {}).get("peer"):
            return "no peer name given"
    if method_id == "hermes.resume" and hermes_kind == "peer":
        return "target is a hermes peer, not a session id -- hermes.resume needs hermes:session:<id>"
    if method_id == "opencode.native" and not cfg.opencode_server_url():
        return "opencode.server_url not configured"
    return None


def _run_method(method_id: str, target: targets_mod.Target, envelope_text: str,
                 cfg: delivery_config.DeliveryConfig, msg_id: str) -> methods.MethodResult:
    if method_id == "spool":
        return methods.spool(target, envelope_text, cfg, msg_id)
    fn = methods.DISPATCH.get(method_id)
    if fn is None:
        return methods.MethodResult(False, method_id, "unknown method")
    return fn(target, envelope_text, cfg)


def _log_attempt(msg_id: str, to: str, harness: str, method: str, ok: bool,
                  detail: str, text: str) -> None:
    entry = {
        "ts": time.time(),
        "msg_id": msg_id,
        "to": to,
        "harness": harness,
        "method": method,
        "ok": ok,
        "detail": detail,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "text_len": len(text),
    }
    path = delivery_config.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _refusal(msg_id: str, note: str, reason: Optional[str] = None,
             suggested_tool: Optional[str] = None) -> str:
    out = {
        "msg_id": msg_id, "delivered": False, "method": None, "attempts": [], "note": note,
    }
    if reason is not None:
        # Policy guards set this; every pre-existing refusal path
        # keeps its old shape (no "reason" key) for backward compatibility.
        out["reason"] = reason
    if suggested_tool is not None:
        out["suggested_tool"] = suggested_tool
    return json.dumps(out)


def message_send(to: str, text: str, mode: str = "auto", from_name: str = "",
                  reply_to: str = "", idempotency_key: str = "",
                  caller: "caller_mod.Caller | None" = None,
                  native_routes=None, sender_harness: str = "",
                  native_unavailable_reason: str = "",
                  notice_room_id: str = "") -> str:
    """Send `text` to `to`, trying delivery methods per the configured order
    (or a single forced method). Returns a JSON string:
    ``{msg_id, delivered, method, attempts, note}``.

    Honesty: ``delivered=True`` for a ``*.resume`` method means the resume
    process was *started*, not that it was read; for ``spool`` it means the
    envelope was written for a hook to pick up later, not that it was read.

    Idempotency: when ``idempotency_key`` is given, the key is atomically
    reserved *before* anything is sent (see ``idempotency.reserve``). A
    concurrent call with the same key while the first is still in flight
    never sends and returns ``{"status": "in_progress", "msg_id": <the
    in-flight call's msg_id>}`` instead of the usual result shape -- there is
    no result yet to hand back. A repeat after the first call finished
    returns that finished call's result JSON verbatim.

    ``notice_room_id``: optional Huddle room that gets a notice if a detached
    ``*.resume`` started here is later killed by the idle watchdog (no
    output/transcript activity for ``MCP_HUDDLE_WAKE_STUCK_SEC``). Without
    it the kill is only logged. There is no other timeout on a resume.

    ``caller``: policy input built by the server.py tool wrapper (see
    ``delivery/caller.py`` and docs/delivery.md) describing whether this
    call came from a Huddle-spawned read-only discussant. ``None`` (the
    default) means "not a Huddle-spawned agent" -- unchanged behavior. When
    set, a read-only (or unknown-readonly) caller is refused with reason
    ``"readonly_caller"`` before anything else is attempted -- no spool, no
    subprocess, no idempotency side effect beyond the refusal itself.
    """
    msg_id = uuid.uuid4().hex[:16]
    cfg = delivery_config.load()

    # For callers that explicitly attest a native route, make the route
    # decision before reserving an idempotency key. Preserve the authorization
    # order: resolve only to run the existing readonly and Huddle-ownership
    # guards first. Nonmatching or unknown declarations continue through the
    # pre-existing path below without changing its idempotency behavior.
    if native_routes is not None or sender_harness:
        try:
            declared_target = targets_mod.resolve(to)
        except (targets_mod.AmbiguousTarget, targets_mod.TargetNotFound):
            declared_target = None
        if declared_target is not None:
            readonly_reason = caller_mod.check_readonly_caller(
                caller, to, cfg, declared_target,
            )
            if readonly_reason:
                return _refusal(
                    msg_id,
                    "refused: caller is a read-only Huddle discussant (or its read-only "
                    "status is unknown) -- message_send would launder that restriction",
                    reason=readonly_reason,
                )
            owned_reason = ownership.check_not_huddle_owned(declared_target)
            if owned_reason:
                return _refusal(
                    msg_id,
                    "refused: this target is a session/thread Huddle itself currently owns "
                    "via an active wake claim -- delivering now would run two turns in one history",
                    reason=owned_reason,
                )
            native_refusal = native_route.refusal_for_declared_route(
                declared_target, native_routes, original_target=to,
            )
            if native_refusal is None:
                native_refusal = native_route.refusal_for_same_harness(
                    declared_target, sender_harness, native_unavailable_reason,
                )
            if native_refusal:
                return _refusal(
                    msg_id, native_refusal["note"],
                    reason=native_refusal["reason"],
                    suggested_tool=native_refusal.get("suggested_tool"),
                )

    if idempotency_key:
        reservation = idempotency.reserve(idempotency_key, msg_id)
        if reservation.status == "done":
            return reservation.result
        if reservation.status == "in_progress":
            return json.dumps({"status": "in_progress", "msg_id": reservation.msg_id})
        if reservation.status == "unknown":
            # A prior owner for this key died before recording whether it
            # delivered. Never auto-retried -- see idempotency.py. Surface it
            # distinctly (delivered=None, not False) so a caller doesn't
            # mistake "we don't know" for "it definitely failed".
            return json.dumps({
                "status": "unknown_outcome",
                "msg_id": reservation.msg_id,
                "delivered": None,
                "note": ("a prior sender for this idempotency_key died before its outcome was "
                         "recorded; whether it delivered is unknown and this is never "
                         "automatically retried -- use a new idempotency_key to force a resend"),
            })
        msg_id = reservation.msg_id  # == our own msg_id in the normal (uncontended) case

    def _finish(result_json: str) -> str:
        if idempotency_key:
            idempotency.finish(idempotency_key, msg_id, result_json)
        return result_json

    try:
        hops = envelope_mod.next_hops(text, cfg.hops_limit())
    except envelope_mod.HopsExceeded as exc:
        return _finish(_refusal(msg_id, f"refused: hops {exc.hops} >= limit {exc.limit}"))

    try:
        target = targets_mod.resolve(to)
    except targets_mod.AmbiguousTarget as exc:
        return _finish(_refusal(msg_id, "ambiguous target: " + ", ".join(exc.candidates)))
    except targets_mod.TargetNotFound as exc:
        return _finish(_refusal(msg_id, f"target not found: {exc}"))

    readonly_reason = caller_mod.check_readonly_caller(caller, to, cfg, target)
    if readonly_reason:
        _log_attempt(msg_id, to, target.harness, f"refused:{readonly_reason}", False,
                     "readonly caller refused before any delivery attempt", text)
        return _finish(_refusal(
            msg_id,
            "refused: caller is a read-only Huddle discussant (or its read-only "
            "status is unknown) -- message_send would launder that restriction",
            reason=readonly_reason,
        ))

    if not cfg.harness_enabled(target.harness):
        return _finish(_refusal(msg_id, f"refused: harness {target.harness!r} is disabled by config"))

    owned_reason = ownership.check_not_huddle_owned(target)
    if owned_reason:
        _log_attempt(msg_id, to, target.harness, f"refused:{owned_reason}", False,
                     "huddle-owned session refused before any delivery attempt", text)
        return _finish(_refusal(
            msg_id,
            "refused: this target is a session/thread Huddle itself currently owns "
            "via an active wake claim -- delivering now would run two turns in one history",
            reason=owned_reason,
        ))

    if mode == "auto":
        order_tokens = cfg.order(target.harness)
        method_ids = [_method_id(target.harness, tok) for tok in order_tokens]
    else:
        method_id = mode if "." in mode or mode == "spool" else _method_id(target.harness, mode)
        if method_id != "spool":
            # A forced full method id (e.g. "claude.resume") must belong to
            # the harness the target actually resolved to -- otherwise a
            # caller could force e.g. `to="agy:..."` with `mode="claude.resume"`
            # and have it dispatch a Claude resume against an agy id (the
            # `claude -p --resume ...` cross-harness dispatch this guards
            # against). Refuse before attempting anything.
            forced_harness = method_id.split(".", 1)[0]
            if forced_harness != target.harness:
                return _finish(_refusal(
                    msg_id,
                    f"refused: forced mode {mode!r} belongs to harness {forced_harness!r} "
                    f"but {to!r} resolved to harness {target.harness!r}",
                ))
        method_ids = [method_id]

    attempts = []
    delivered = False
    delivered_method = None
    # Set when a `*.native` attempt fails ambiguously (e.g. a timeout) --
    # meaning we can't rule out the target session being live. The paired
    # `*.resume` method for the SAME harness is then never auto-attempted:
    # resuming a possibly-live session would risk forking its history.
    resume_blocked = False
    for method_id in method_ids:
        if not cfg.method_enabled(method_id):
            attempts.append({"method": method_id, "ok": False, "detail": "disabled by config"})
            continue
        skip_reason = _applicability_skip_reason(method_id, target, cfg)
        if not skip_reason and resume_blocked and method_id.endswith(".resume"):
            skip_reason = ("skipped: the preceding native attempt failed ambiguously "
                            "(timeout or unrecognized error) -- resuming could fork a live session")
        if skip_reason:
            attempts.append({"method": method_id, "ok": False, "detail": skip_reason})
            continue

        env_text = envelope_mod.build_envelope(
            from_name=from_name, method=method_id, msg_id=msg_id, hops=hops,
            reply_to=reply_to, text=text,
        )
        room_token = resume_watch.notice_room.set(notice_room_id or "")
        try:
            result = _run_method(method_id, target, env_text, cfg, msg_id)
        finally:
            resume_watch.notice_room.reset(room_token)
        _log_attempt(msg_id, to, target.harness, method_id, result.ok, result.detail, text)
        attempts.append({"method": method_id, "ok": result.ok, "detail": result.detail})
        if method_id.endswith(".native") and not result.ok and result.ambiguous:
            resume_blocked = True
        if result.ok:
            delivered = True
            delivered_method = method_id
            break

    if not delivered:
        note = "not delivered: all methods failed, were skipped, or were disabled"
    elif delivered_method == "spool":
        note = "spooled (delivered when a hook reads it) -- not confirmed read by the recipient"
    elif delivered_method.endswith(".resume"):
        note = "resume process started -- not confirmed read by the recipient"
    else:
        note = "delivered to the recipient's live session"

    out = json.dumps({
        "msg_id": msg_id,
        "delivered": delivered,
        "method": delivered_method,
        "attempts": attempts,
        "note": note,
    })
    return _finish(out)


def message_targets(harness: str = "") -> list:
    """List resolvable targets (never returns tokens or file contents)."""
    cfg = delivery_config.load()
    out = []
    for t in targets_mod.list_targets(harness):
        order_tokens = cfg.order(t.harness)
        method_ids = [_method_id(t.harness, tok) for tok in order_tokens]
        out.append({
            "harness": t.harness,
            "id": t.id,
            "name": t.name,
            "live": t.live if t.live is not None else "unknown",
            "methods": method_ids,
        })
    return out
