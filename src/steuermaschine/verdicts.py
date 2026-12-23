"""Review digests and verdict receipts: the one store `sm review verdict` writes and the write commands read.

A digest becomes reviewable when a run stops at it (the engine) or when a command that produced it registers it here
(`register`), so a verdict can be recorded when no run is waiting (an interrupted run, a hand route). A write command
that applies reviewed bytes calls `require_independent`: it refuses unless an approving receipt exists for the digest
and its reviewer is not one of the agents that produced the bytes.

A digest can also bind a commit of code (`need_check`). Then an approval is recorded only when the cheap checks of
exactly that commit were green: a plugin's check command writes one check receipt per commit (`record_check`), and
`sm review verdict --approve` refuses without it (`missing_check`), naming the command that writes it. These four
functions live in `engine` (the engine asks `missing_check` itself on every resume, so no pipeline can leave it out)
and are named here too, where the verdicts are."""

from __future__ import annotations

from typing import Any

from .config import environment
from .engine import (
    CHECKS,
    DIGEST_KIND,
    RENEWED,
    SUPERSEDED,
    VERDICT_LEDGER,
    Refuse,
    check_receipt,
    deferred_for_digest,
    deferred_note,
    digest_verdict,
    head_verdict,
    missing_check,
    need_check,
    record_check,
    record_head_verdict,
    superseded,
    taken_over_for_digest,
    taken_over_note,
    verdict_sha256,
)

KIND = DIGEST_KIND
CI_CHANGE = "ci_change"  # a verdict on a commit whose CI paths changed since the last release: the release gate needs it
KINDS = ("", CI_CHANGE)  # "": a verdict on prepared bytes (the 04ro gate)
__all__ = ["CHECKS", "CI_CHANGE", "KIND", "KINDS", "RENEWED", "SUPERSEDED", "authors_of", "check_receipt", "current_agent",
           "deferred_for_digest", "deferred_note", "digest_verdict", "head_verdict", "missing_check", "need_check", "record_check",
           "record_head_verdict", "register", "require_independent", "supersede", "superseded", "taken_over_for_digest",
           "taken_over_note", "verdict_sha256"]


def current_agent() -> str:
    """Who drives the command: the same default as `--as` of a pipeline run."""
    return environment().steuermaschine_agent or "coordinator"


def register(store: Any, digest: str, source: str, author: str | None = None) -> None:
    """Record that `author` (default: the current agent) produced the bytes with this digest, through `source`."""
    who = author or current_agent()
    with store.lock(f"{KIND}.{digest}"):
        data = store.load(KIND, digest) or {"digest": digest, "authors": [], "sources": []}
        if who not in data["authors"]:
            data["authors"].append(who)
        if source not in data["sources"]:
            data["sources"].append(source)
        store.save(KIND, digest, data)


def authors_of(store: Any, digest: str, run_states: list[dict[str, Any]]) -> set[str]:
    """Every agent that produced the digest: the runs stopped at it, and the commands that registered it."""
    found = {s.get("author") for s in run_states if any(st.get("digest") == digest for st in s.get("steps", {}).values())}
    found |= set((store.load(KIND, digest) or {}).get("authors", []))
    return {a for a in found if a}


def require_independent(store: Any, digest: str, run_states: list[dict[str, Any]], recorded: str, kind: str = "", head: str = "", scope: str = "") -> dict[str, Any]:
    """The approving verdict receipt for `digest`, or a Refuse naming the command that records it. With `kind`
    (`CI_CHANGE`), only a receipt of that kind counts: a verdict on prepared bytes never covers a CI change. With `head`, only
    a verdict recorded for exactly that commit counts (`head_verdict`)."""
    receipt = head_verdict(store, digest, head, scope) if head else digest_verdict(store, digest)
    if not receipt:
        raise Refuse(f"no verdict is recorded for {digest}: the digest alone is not a review", recorded)
    if kind and receipt.get("kind", "") != kind:
        raise Refuse(f"the verdict for {digest[:12]} is not a {kind} verdict: a review of the CI change itself is needed", recorded)
    if receipt.get("verdict") != "approve":
        raise Refuse(f"the recorded verdict for {digest[:12]} is '{receipt.get('verdict')}' by {receipt.get('reviewer')}: "
                     f"{receipt.get('notes', '')}. Change the work; new bytes get a new review", recorded)
    if receipt.get("reviewer") in authors_of(store, digest, run_states):
        raise Refuse(f"the verdict for {digest[:12]} was recorded by {receipt.get('reviewer')}, who also produced these bytes: "
                     "a different agent must review", recorded)
    if receipt.get("scope"):
        proof = scoped_proof(store, digest, head, scope)
        if not proof or receipt.get("reviewer") in proof["authors"]:
            raise Refuse("missing independent scoped review evidence", recorded)
    elif unchecked := missing_check(store, digest):
        raise Refuse(unchecked, recorded)
    return dict(receipt)


def supersede(store: Any, digest: str, head: str, reviewer: str, reason: str, at: float) -> dict[str, Any]:
    """Withdraw `reviewer`'s own reject of `digest` (at `head`, or the digest verdict): one new receipt naming the prior
    verdict's sha256, the reason and the time; the prior receipt stays. Refuse for an approve, another reviewer's verdict,
    a renewed digest verdict, or nothing to withdraw (pfl5)."""
    if head:
        live = [e for e in (store.load(VERDICT_LEDGER, f"{digest}.{head}") or {}).get("entries", []) if not superseded(store, digest, e)]
        mine = [e for e in live if e.get("reviewer") == reviewer]
        prior = mine[-1] if mine else (live[-1] if live else None)
    else:
        receipt = store.get_receipt("verdicts", digest)
        if receipt and superseded(store, digest, receipt):
            raise Refuse(f"the verdict for {digest[:12]} was superseded once already: a renewed verdict stands, only a reject can be "
                         "withdrawn and only once", "sm review next")
        prior = receipt
    if not prior:
        raise Refuse(f"no verdict for {digest[:12]}" + (f" at {head[:12]}" if head else "") + " to supersede", "sm review next")
    if prior.get("reviewer") != reviewer:
        raise Refuse(f"only {prior.get('reviewer')}, who recorded it, may supersede this verdict", "sm review next")
    if prior.get("verdict") != "reject":
        raise Refuse("only a reject can be superseded; an approve never is", "sm review next")
    data = {"digest": digest, "head": head, "reviewer": reviewer, "reason": reason, "at": at,
            "prior_sha256": verdict_sha256(prior), "prior": prior}
    store.put_receipt(SUPERSEDED, f"{digest}.{data['prior_sha256']}", data)
    return data


def scoped_proof(store: Any, digest: str, head: str, scope: str) -> dict[str, Any]:
    """A trusted producer's check evidence for one review, head and operation."""
    from .hashing import sha256_text

    key = sha256_text(f"{digest}/{head}/{scope}")
    proof = store.get_receipt("review.proofs", key)
    if not isinstance(proof, dict) or (proof.get("digest"), proof.get("head"), proof.get("scope")) != (digest, head, scope):
        return {}
    authors = proof.get("authors")
    if not isinstance(authors, list) or not authors or not all(isinstance(a, str) and a.strip() for a in authors):
        return {}
    return proof


def register_scoped_proof(store: Any, digest: str, head: str, scope: str, evidence: dict[str, Any], producers: set[str]) -> None:
    from .hashing import sha256_text

    key = sha256_text(f"{digest}/{head}/{scope}")
    if not producers:
        raise Refuse("no source producers registered for this head")
    proof = dict(evidence, digest=digest, head=head, scope=scope, authors=sorted(producers | {current_agent()}))
    try:
        store.put_receipt("review.proofs", key, proof)
    except FileExistsError:
        if scoped_proof(store, digest, head, scope) != proof:
            raise Refuse("different evidence already registered for this scoped review") from None
