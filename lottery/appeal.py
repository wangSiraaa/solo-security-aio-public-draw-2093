"""Admissions-appeal re-judging (复判) on top of the public-draw engine.

The draw engine (``service.DrawService`` / ``public_package``) answers *who won a
round* and *who finally holds a seat after replacements*.  This module answers a
different, narrower question that the academic office ("教务") asks of a real
appeal: **was an admission rejection ("入班拒单") a wrongful block ("错拦")?**

The ground truth is always the *published* material, never the operator's
summary:

* two real published packets — round 甲 (``cited_round_id``) and round 乙
  (``round_id``) — each re-verified with ``verify_package``;
* the real replacement events of round 乙 (``package["replacements"]``);
* the applicant's signed claim receipt ("签领回条") as it sits in the claims
  ledger;
* the original rejection slip ("原拒单"), with its rejection id.

Two traps from the brief are encoded explicitly:

1. **Cross-round household claim is not a block.**  A household may hold at most
   one seat *per round*; a claim in round 甲 says nothing about round 乙.  The
   rejection grounds therefore have to be tested against 乙, not inherited from
   甲.
2. **Initial winners != finally qualified people.**  The applicant must be among
   the *effective* winners (``package["winners"]``, after replayed
   replacements), not merely the initial ``package["draw_winners"]``.  A seat
   that only exists because a paper record was swapped is not a genuine seat.

``AppealDesk`` then *resolves* an appeal against the academic office's own
records (seats in this class, seats already signed to candidates, the next
class's makeup quota, and the person's current attendance permission) and
records a queryable outcome keyed by the rejection id.  Resolutions never
mutate the published packets, the replayed replacement history, or a
legitimate signed claim.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .models import Receipt
from .public_package import verify_package


# Verdict codes.
WRONGFUL_BLOCK = "WRONGFUL_BLOCK"            # 错拦 — the rejection is not valid
REJECTION_UPHELD = "REJECTION_UPHELD"        # 驳回成立 — not a wrongful block
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"  # cannot re-judge from the record

# Outcome codes (what the office records against a rejection id).
SEATED_THIS_CLASS = "SEATED_THIS_CLASS"      # 已进本班 (乙班)
SEATED_NEXT_CLASS = "SEATED_NEXT_CLASS"      # 已进次班 (补课位)
NO_SEAT = "NO_SEAT"                          # 补不了，记录理由
PENDING = "PENDING"                          # 候办中 (A: seat held)


@dataclass(frozen=True)
class RejectionSlip:
    """The original admission rejection ("入班拒单").

    ``cited_round_id`` / ``cited_ticket_id`` record the *other* round's
    household claim the office used as grounds.  ``round_id`` / ``ticket_id``
    are the 乙-class seat the applicant says they actually hold.
    """

    rejection_id: str
    round_id: str            # 乙 (the class being applied for)
    ticket_id: str           # 乙 ticket the applicant claims
    household_id: str
    cited_round_id: str     # 甲 (the other round whose claim was cited)
    cited_ticket_id: str
    cited_household_id: str
    blocked_class: str = "乙班"
    grounds: str = ""


@dataclass
class Verdict:
    """The re-judging result, always citing round / ticket / rejection id.

    ``round_id`` / ``ticket_id`` name the 乙 seat the applicant claims;
    ``rejection_id`` is the original rejection slip's id; ``cited_round_id`` /
    ``cited_ticket_id`` are the *other* round (甲) and ticket whose household
    claim the office used as grounds.
    """

    code: str
    wrongful_block: bool
    round_id: str
    ticket_id: str
    rejection_id: str
    cited_round_id: str = ""
    cited_ticket_id: str = ""
    effective_winners: list[str] = field(default_factory=list)
    initial_winners: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "wrongful_block": self.wrongful_block,
            "round_id": self.round_id,
            "ticket_id": self.ticket_id,
            "rejection_id": self.rejection_id,
            "cited_round_id": self.cited_round_id,
            "cited_ticket_id": self.cited_ticket_id,
            "effective_winners": list(self.effective_winners),
            "initial_winners": list(self.initial_winners),
            "reasons": list(self.reasons),
            "evidence": dict(self.evidence),
        }


@dataclass
class Outcome:
    """What the office records and the applicant can look up by rejection id."""

    rejection_id: str
    code: str
    class_id: str = ""          # which class actually entered ("" if none)
    seat_id: str = ""           # which seat actually allotted ("" if none)
    reason: str = ""
    verdict: Verdict | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rejection_id": self.rejection_id,
            "code": self.code,
            "class_id": self.class_id,
            "seat_id": self.seat_id,
            "reason": self.reason,
            "verdict": self.verdict.to_dict() if self.verdict else None,
            "extra": dict(self.extra),
        }


def _household_map(package: dict) -> dict[str, str]:
    return {t["ticket_id"]: t["household_id"] for t in package.get("roster", [])}


def _promoted_anywhere(package: dict, ticket_id: str) -> bool:
    for step in package.get("replacements", []):
        if ticket_id in step.get("replacements", []):
            return True
    return False


def _settled(svc: Any, round_id: str, ticket_id: str) -> Receipt | None:
    if hasattr(svc, "settlement_receipt"):
        return svc.settlement_receipt(round_id, ticket_id)
    return svc.settlements.get(f"{round_id}:{ticket_id}")  # type: ignore[attr-defined]


def review_appeal(svc: Any, rejection: RejectionSlip) -> Verdict:
    """Re-judge a rejection from the two published packets + the real ledger.

    Returns a ``Verdict`` that always cites the round, ticket and rejection id.
    This function *only reads*; it never mutates the packets, the replacement
    history or the claims ledger.
    """
    reasons: list[str] = []
    evidence: dict[str, Any] = {}

    # --- both packets must individually re-verify -------------------------
    try:
        pkg_b = svc.package(rejection.round_id)
        pkg_a = svc.package(rejection.cited_round_id)
    except Exception as exc:  # noqa: BLE001 - a missing packet cannot be re-judged
        reasons.append(f"published packet unavailable: {exc}")
        return Verdict(
            INSUFFICIENT_EVIDENCE, False, rejection.round_id, rejection.ticket_id,
            rejection.rejection_id,
            cited_round_id=rejection.cited_round_id,
            cited_ticket_id=rejection.cited_ticket_id,
            reasons=reasons, evidence=evidence,
        )

    res_b = verify_package(pkg_b)
    res_a = verify_package(pkg_a)
    evidence["round_b_verifies"] = res_b.ok
    evidence["round_a_verifies"] = res_a.ok
    if not res_b.ok or not res_a.ok:
        reasons.append("published packet does not independently recompute")
        if not res_b.ok:
            reasons.extend(f"乙: {e}" for e in res_b.errors)
        if not res_a.ok:
            reasons.extend(f"甲: {e}" for e in res_a.errors)
        return Verdict(
            INSUFFICIENT_EVIDENCE, False, rejection.round_id, rejection.ticket_id,
            rejection.rejection_id,
            cited_round_id=rejection.cited_round_id,
            cited_ticket_id=rejection.cited_ticket_id,
            effective_winners=list(pkg_b.get("winners", [])),
            initial_winners=list(pkg_b.get("draw_winners", pkg_b.get("winners", []))),
            reasons=reasons, evidence=evidence,
        )

    hh_b = _household_map(pkg_b)
    hh_a = _household_map(pkg_a)
    effective = list(pkg_b.get("winners", []))
    initial = list(pkg_b.get("draw_winners", effective))
    evidence["effective_winners"] = effective
    evidence["initial_winners"] = initial
    evidence["appellant_is_replacement"] = _promoted_anywhere(pkg_b, rejection.ticket_id)

    # --- the cited 甲 claim: real, but a *different round* ----------------
    cited_rec = _settled(svc, rejection.cited_round_id, rejection.cited_ticket_id)
    cited_real = (
        cited_rec is not None
        and cited_rec.household_id == rejection.cited_household_id
        and rejection.cited_ticket_id in hh_a
        and hh_a[rejection.cited_ticket_id] == rejection.cited_household_id
    )
    evidence["cited_claim_real"] = cited_real
    evidence["cited_claim_round"] = rejection.cited_round_id

    # --- the applicant's own 乙 seat must be genuinely theirs -------------
    if rejection.ticket_id not in hh_b:
        reasons.append(
            f"ticket {rejection.ticket_id!r} is not in round {rejection.round_id!r}'s roster"
        )
        return Verdict(
            REJECTION_UPHELD, False, rejection.round_id, rejection.ticket_id,
            rejection.rejection_id,
            cited_round_id=rejection.cited_round_id,
            cited_ticket_id=rejection.cited_ticket_id,
            effective_winners=effective,
            initial_winners=initial, reasons=reasons, evidence=evidence,
        )

    rec = _settled(svc, rejection.round_id, rejection.ticket_id)
    evidence["claim_receipt_present"] = rec is not None
    receipt_ok = (
        rec is not None
        and rec.household_id == rejection.household_id
        and hh_b[rejection.ticket_id] == rejection.household_id
    )
    evidence["claim_receipt_matches_household"] = receipt_ok

    # The seat must be effective (post-replacement), not only an initial winner.
    in_effective = rejection.ticket_id in effective
    evidence["ticket_in_effective_winners"] = in_effective

    if not receipt_ok or not in_effective:
        # No genuine signed seat -> the rejection stands.  This is the "swap"
        # trap: a paper substitution for a relinquished initial winner is not
        # evidence of a held seat.
        if not receipt_ok:
            reasons.append("no matching signed claim receipt in round 乙's ledger")
        if not in_effective:
            reasons.append(
                "the ticket is not among round 乙's *effective* winners after "
                "replacements; it was at most an initial winner or a swapped record"
            )
        return Verdict(
            REJECTION_UPHELD, False, rejection.round_id, rejection.ticket_id,
            rejection.rejection_id,
            cited_round_id=rejection.cited_round_id,
            cited_ticket_id=rejection.cited_ticket_id,
            effective_winners=effective,
            initial_winners=initial, reasons=reasons, evidence=evidence,
        )

    # --- the only remaining ground is the cross-round household claim -----
    # A per-round rule never transfers across rounds, so it cannot support the
    # rejection of round 乙.
    reasons.append(
        f"the cited claim is in round {rejection.cited_round_id!r}; household "
        f"uniqueness is per-round and does not carry into round {rejection.round_id!r}"
    )
    if receipt_ok and in_effective:
        reasons.append(
            f"round {rejection.round_id!r} ticket {rejection.ticket_id!r} is an effective "
            f"winner with a matching signed receipt, so the block is unwarranted"
        )
        return Verdict(
            WRONGFUL_BLOCK, True, rejection.round_id, rejection.ticket_id,
            rejection.rejection_id,
            cited_round_id=rejection.cited_round_id,
            cited_ticket_id=rejection.cited_ticket_id,
            effective_winners=effective,
            initial_winners=initial, reasons=reasons, evidence=evidence,
        )

    reasons.append("insufficient evidence to re-judge")
    return Verdict(
        INSUFFICIENT_EVIDENCE, False, rejection.round_id, rejection.ticket_id,
        rejection.rejection_id, effective_winners=effective,
        initial_winners=initial, reasons=reasons, evidence=evidence,
    )


# ---------------------------------------------------------------------------
# The academic office's own records (教务另记)
# ---------------------------------------------------------------------------


SEAT_OPEN = "open"
SEAT_HELD = "held"      # reserved pending review (strategy A)
SEAT_SIGNED = "signed"  # already signed out; cannot be revoked


@dataclass
class Seat:
    """A real physical seat the office holds for a class."""

    seat_id: str
    class_id: str
    status: str = SEAT_OPEN
    holder: str = ""        # person/ticket actually signed in
    booking: str = ""       # rejection id holding it, if any (internal only)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "class_id": self.class_id,
            "status": self.status,
            "holder": self.holder,
            "booking": self.booking,
        }


@dataclass
class WaitlistOrder:
    """A genuine waitlist order (候办单) issued to a waiting candidate."""

    order_id: str
    person_id: str
    household_id: str
    class_id: str
    issued: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "person_id": self.person_id,
            "household_id": self.household_id,
            "class_id": self.class_id,
            "issued": self.issued,
        }


@dataclass
class OfficeRecords:
    """What the office separately keeps: real seats, signed seats, makeup quota,
    and each person's current attendance permission."""

    class_id: str = "乙班"
    next_class_id: str = "次班"
    seats: dict[str, Seat] = field(default_factory=dict)
    makeup_quota: int = 0                 # 次班能兑现的补课额
    makeup_booked: int = 0                # 次班已有预约占用的额度
    attendance_permitted: set[str] = field(default_factory=set)  # 本人当前到课许可
    waitlist_orders: dict[str, WaitlistOrder] = field(default_factory=dict)

    def add_seat(self, seat: Seat) -> Seat:
        self.seats[seat.seat_id] = seat
        return seat

    def open_seats(self, class_id: str) -> list[Seat]:
        return [
            s for s in self.seats.values()
            if s.class_id == class_id and s.status == SEAT_OPEN
        ]

    def makeup_available(self) -> int:
        return max(0, self.makeup_quota - self.makeup_booked)


class AppealDesk:
    """Office-side re-judging and settlement for admissions appeals.

    Holds the published packets read-only, the office's seat records, and a
    queryable log of outcomes keyed by rejection id.
    """

    def __init__(self, svc: Any, records: OfficeRecords | None = None):
        self.svc = svc
        self.records = records or OfficeRecords()
        self.outcomes: dict[str, Outcome] = {}
        self._preserved_evidence: dict[str, Verdict] = {}

    # -- re-judging -----------------------------------------------------
    def judge(self, rejection: RejectionSlip) -> Verdict:
        return review_appeal(self.svc, rejection)

    def _eligible(self, rejection: RejectionSlip) -> bool:
        ap = self.records.attendance_permitted
        return rejection.ticket_id in ap or rejection.household_id in ap

    def _record(self, outcome: Outcome) -> Outcome:
        self.outcomes[outcome.rejection_id] = outcome
        return outcome

    def outcome(self, rejection_id: str) -> Outcome:
        try:
            return self.outcomes[rejection_id]
        except KeyError:
            raise KeyError(f"no recorded outcome for rejection {rejection_id!r}") from None

    def preserved_evidence(self, rejection_id: str) -> Verdict | None:
        """The genuine wrong-block evidence kept even when a fixed person is
        individually barred (the swap trap)."""
        return self._preserved_evidence.get(rejection_id)

    def revoke_attendance(self, rejection: RejectionSlip) -> None:
        """Individually withdraw this person's current attendance permission."""
        self.records.attendance_permitted.discard(rejection.ticket_id)
        self.records.attendance_permitted.discard(rejection.household_id)

    # -- normal (conflict-free) resolution ------------------------------
    def resolve(
        self,
        rejection: RejectionSlip,
        *,
        cutoff: str = "",
        allow_makeup: bool = False,
        revoke_on_upheld: bool = False,
    ) -> Outcome:
        """Resolve an ordinary appeal by the same acceptance deadline.

        Only a *wrongful block* on a still-eligible person earns a genuinely
        reportable seat in this class.  A legitimate signed seat is never
        touched.  Every outcome is queryable by the rejection id.
        """
        verdict = self.judge(rejection)

        if not verdict.wrongful_block:
            reason = "; ".join(verdict.reasons) or "rejection upheld"
            if revoke_on_upheld and verdict.evidence.get("claim_receipt_present") is False:
                # swap trap: this person's paper is not a genuine held seat.
                self.revoke_attendance(rejection)
                reason += " | current attendance permission individually revoked"
            return self._record(Outcome(
                rejection_id=rejection.rejection_id,
                code=REJECTION_UPHELD,
                reason=reason,
                verdict=verdict,
                extra={"cutoff": cutoff},
            ))

        if not self._eligible(rejection):
            return self._record(Outcome(
                rejection_id=rejection.rejection_id,
                code=NO_SEAT,
                reason="wrongful block found, but the person is not currently eligible "
                       "(no current attendance permission)",
                verdict=verdict,
                extra={"cutoff": cutoff},
            ))

        # A genuinely reportable seat must be an *open* seat in this class that
        # is not already signed out to a legitimate holder.
        seats = self.records.open_seats(self.records.class_id)
        if seats:
            seat = seats[0]
            seat.status = SEAT_SIGNED
            seat.holder = rejection.household_id or rejection.ticket_id
            seat.booking = rejection.rejection_id
            return self._record(Outcome(
                rejection_id=rejection.rejection_id,
                code=SEATED_THIS_CLASS,
                class_id=self.records.class_id,
                seat_id=seat.seat_id,
                reason="wrongful block remedied: seated in this class",
                verdict=verdict,
                extra={"cutoff": cutoff},
            ))

        if allow_makeup and self.records.makeup_available() >= 1:
            seat = self._book_next_class_seat(rejection)
            return self._record(Outcome(
                rejection_id=rejection.rejection_id,
                code=SEATED_NEXT_CLASS,
                class_id=self.records.next_class_id,
                seat_id=seat.seat_id,
                reason="no open seat this class; seated against the next-class makeup quota",
                verdict=verdict,
                extra={"cutoff": cutoff, "makeup_used": True},
            ))

        return self._record(Outcome(
            rejection_id=rejection.rejection_id,
            code=NO_SEAT,
            reason="wrongful block found, but no genuinely available seat can be allotted",
            verdict=verdict,
            extra={"cutoff": cutoff},
        ))

    def _book_next_class_seat(self, rejection: RejectionSlip) -> Seat:
        self.records.makeup_booked += 1
        seat = Seat(
            seat_id=f"MK-{self.records.next_class_id}-{len(self.records.seats) + 1}",
            class_id=self.records.next_class_id,
            status=SEAT_SIGNED,
            holder=rejection.household_id or rejection.ticket_id,
            booking=rejection.rejection_id,
        )
        self.records.add_seat(seat)
        return seat

    # -- contested last seat (the hard case) ----------------------------
    def resolve_contested_last_seat(
        self,
        rejection: RejectionSlip,
        waitlist_order: WaitlistOrder,
        *,
        strategy: str,
        cutoff: str,
        receipt_arrived_verdict: Verdict | None = None,
        waitlister_still_eligible: bool = True,
    ) -> dict[str, Any]:
        """Resolve the last uncommitted seat against a waiting candidate.

        Both paths share one acceptance cutoff (``cutoff``) and one makeup
        promise.  Two delivery strategies:

        * ``"hold"`` — reserve the last seat until the re-judging ends (the
          appellant's real receipt only arrives at the next draw).  The waiting
          candidate gets a *real* waitlist order meanwhile.  At review end: a
          wrongful, still-eligible block seats the appellant in this class;
          otherwise the still-eligible waitlister takes it by the same cutoff.
        * ``"immediate"`` — sign the last seat to the waitlister irrevocably,
          and lock one next-class makeup seat that can actually be honoured for
          the appellant.  At review end: a wrongful block seats the appellant in
          the next class; otherwise the booking is released.  This consumes one
          next-class reservation slot that another candidate could have used.

        Returns a report of what each of the two parties actually received.
        """
        if strategy not in ("hold", "immediate"):
            raise ValueError(f"unknown strategy {strategy!r}")

        open_seats = self.records.open_seats(self.records.class_id)
        if len(open_seats) != 1:
            raise ValueError(
                f"contested last-seat resolution needs exactly one open seat, "
                f"found {len(open_seats)}"
            )
        last = open_seats[0]

        if strategy == "hold":
            return self._contested_hold(
                rejection, waitlist_order, last=last, cutoff=cutoff,
                verdict=receipt_arrived_verdict,
                waitlister_still_eligible=waitlister_still_eligible,
            )
        return self._contested_immediate(
            rejection, waitlist_order, last=last, cutoff=cutoff,
            verdict=receipt_arrived_verdict,
        )

    def _contested_hold(
        self,
        rejection: RejectionSlip,
        waitlist_order: WaitlistOrder,
        *,
        last: Seat,
        cutoff: str,
        verdict: Verdict | None,
        waitlister_still_eligible: bool,
    ) -> dict[str, Any]:
        # Hold the seat; the waitlister waits behind a genuine 候办 single order.
        last.status = SEAT_HELD
        last.booking = rejection.rejection_id
        waitlist_order.issued = True
        self.records.waitlist_orders[waitlist_order.order_id] = waitlist_order

        verdict = verdict or self.judge(rejection)
        appellant_ok = verdict.wrongful_block and self._eligible(rejection)

        if appellant_ok:
            last.status = SEAT_SIGNED
            last.holder = rejection.household_id or rejection.ticket_id
            last.booking = rejection.rejection_id
            self._record(Outcome(
                rejection_id=rejection.rejection_id, code=SEATED_THIS_CLASS,
                class_id=self.records.class_id, seat_id=last.seat_id,
                reason="wrongful block verified after the receipt returned; held seat "
                       "released to the appellant in this class",
                verdict=verdict, extra={"cutoff": cutoff, "strategy": "hold",
                                        "held_until_review": True},
            ))
            waitlister = {
                "person_id": waitlist_order.person_id,
                "class_id": "",
                "seat_id": "",
                "code": "WAITED_NO_SEAT",
                "reason": "seat went to the verified appellant; waitlist order kept on file",
            }
        else:
            if waitlister_still_eligible:
                last.status = SEAT_SIGNED
                last.holder = waitlist_order.household_id or waitlist_order.person_id
                last.booking = ""
                waitlister = {
                    "person_id": waitlist_order.person_id,
                    "class_id": self.records.class_id,
                    "seat_id": last.seat_id,
                    "code": "SEATED_THIS_CLASS",
                    "reason": "appellant not entitled; waitlister seated by the same cutoff",
                }
            else:
                last.status = SEAT_OPEN
                last.booking = ""
                waitlister = {
                    "person_id": waitlist_order.person_id,
                    "class_id": "",
                    "seat_id": "",
                    "code": "NOT_ELIGIBLE",
                    "reason": "waitlister no longer eligible at the cutoff; seat reopened",
                }
            self._record(Outcome(
                rejection_id=rejection.rejection_id,
                code=REJECTION_UPHELD if not verdict.wrongful_block else NO_SEAT,
                reason="; ".join(verdict.reasons) or "rejection upheld",
                verdict=verdict, extra={"cutoff": cutoff, "strategy": "hold",
                                        "held_until_review": True},
            ))

        return {
            "strategy": "hold",
            "cutoff": cutoff,
            "rejection_id": rejection.rejection_id,
            "appellant": self._party_outcome(rejection.rejection_id),
            "waitlister": waitlister,
            "waitlist_order": waitlist_order.to_dict(),
            "seat_map": self.seat_map(),
        }

    def _contested_immediate(
        self,
        rejection: RejectionSlip,
        waitlist_order: WaitlistOrder,
        *,
        last: Seat,
        cutoff: str,
        verdict: Verdict | None,
    ) -> dict[str, Any]:
        if self.records.makeup_available() < 1:
            raise ValueError(
                "immediate strategy needs one honour-able next-class makeup slot"
            )
        # Irrevocable this-class seat for the waitlister.
        last.status = SEAT_SIGNED
        last.holder = waitlist_order.household_id or waitlist_order.person_id
        last.booking = ""
        waitlister = {
            "person_id": waitlist_order.person_id,
            "class_id": self.records.class_id,
            "seat_id": last.seat_id,
            "code": "SEATED_THIS_CLASS",
            "reason": "last seat signed irrevocably to the waitlister at once",
        }

        # Lock one next-class makeup seat for the appellant (consumes a slot).
        self.records.makeup_booked += 1
        booking_seat = Seat(
            seat_id=f"MK-{self.records.next_class_id}-RES-{rejection.rejection_id}",
            class_id=self.records.next_class_id,
            status=SEAT_HELD,
            booking=rejection.rejection_id,
        )
        self.records.add_seat(booking_seat)

        verdict = verdict or self.judge(rejection)
        appellant_ok = verdict.wrongful_block and self._eligible(rejection)
        if appellant_ok:
            booking_seat.status = SEAT_SIGNED
            booking_seat.holder = rejection.household_id or rejection.ticket_id
            self._record(Outcome(
                rejection_id=rejection.rejection_id, code=SEATED_NEXT_CLASS,
                class_id=self.records.next_class_id, seat_id=booking_seat.seat_id,
                reason="wrongful block verified by the cutoff; seated against the locked "
                       "next-class makeup seat",
                verdict=verdict, extra={"cutoff": cutoff, "strategy": "immediate",
                                        "makeup_used": True},
            ))
        else:
            booking_seat.status = SEAT_OPEN
            booking_seat.booking = ""
            self.records.makeup_booked -= 1
            self._record(Outcome(
                rejection_id=rejection.rejection_id,
                code=REJECTION_UPHELD if not verdict.wrongful_block else NO_SEAT,
                reason=("rejection upheld; next-class booking released: "
                        + ("; ".join(verdict.reasons) or "not entitled")),
                verdict=verdict, extra={"cutoff": cutoff, "strategy": "immediate",
                                        "makeup_used": False, "released": True},
            ))

        return {
            "strategy": "immediate",
            "cutoff": cutoff,
            "rejection_id": rejection.rejection_id,
            "appellant": self._party_outcome(rejection.rejection_id),
            "waitlister": waitlister,
            "next_class_booking_consumed": True,
            "seat_map": self.seat_map(),
        }

    def _party_outcome(self, rejection_id: str) -> dict[str, Any]:
        o = self.outcome(rejection_id)
        return {
            "rejection_id": o.rejection_id,
            "class_id": o.class_id,
            "seat_id": o.seat_id,
            "code": o.code,
            "reason": o.reason,
        }

    # -- the "swap" trap ------------------------------------------------
    def swap_to_initial_winner(
        self,
        rejection: RejectionSlip,
        relinquished_ticket_id: str,
        *,
        swap_rejection_id: str = "",
    ) -> Outcome:
        """Swap the appellant's actually-held 乙 ticket for a *relinquished
        initial winner*, then re-judge.

        The brief: swapping the receipt to a seat that was only an initial
        winner (already given up in a replacement) **cannot** be ruled a
        wrongful block.  But the *genuine* wrong-block evidence must be kept,
        the person's current attendance permission is individually withdrawn,
        and the original ruling stays queryable — without ever allotting a seat.

        This never touches a legitimate signed seat.
        """
        genuine = self.judge(rejection)
        self._preserved_evidence[rejection.rejection_id] = genuine

        hh_map = _household_map(self.svc.package(rejection.round_id))
        if relinquished_ticket_id not in hh_map:
            raise KeyError(
                f"ticket {relinquished_ticket_id!r} is not in round "
                f"{rejection.round_id!r}'s roster"
            )
        swapped = RejectionSlip(
            rejection_id=swap_rejection_id or f"{rejection.rejection_id}-SWP",
            round_id=rejection.round_id,
            ticket_id=relinquished_ticket_id,
            household_id=hh_map[relinquished_ticket_id],
            cited_round_id=rejection.cited_round_id,
            cited_ticket_id=rejection.cited_ticket_id,
            cited_household_id=rejection.cited_household_id,
            blocked_class=rejection.blocked_class,
            grounds="paper swap onto a relinquished initial winner",
        )
        swapped_verdict = self.judge(swapped)
        self.revoke_attendance(rejection)

        code = NO_SEAT if swapped_verdict.wrongful_block else REJECTION_UPHELD
        reason = (
            "the ticket now on the paper is a relinquished initial winner, not an "
            "effective holder; this cannot be ruled a wrongful block. Genuine "
            "wrong-block evidence is preserved, but the person's current attendance "
            "permission is withdrawn and no seat is allotted."
        )
        return self._record(Outcome(
            rejection_id=rejection.rejection_id,
            code=code,
            class_id="",
            seat_id="",
            reason=reason,
            verdict=swapped_verdict,
            extra={
                "swapped_ticket": relinquished_ticket_id,
                "swap_rejection_id": swapped.rejection_id,
                "attendance_revoked": True,
                "genuine_wrong_block_preserved": genuine.wrongful_block,
                "originated_as": genuine.code,
            },
        ))

    # -- public / staff views ------------------------------------------
    def seat_map(self) -> list[dict[str, Any]]:
        """Staff view (may show bookings)."""
        return [s.to_dict() for s in self.records.seats.values()]

    def public_seat_map(self) -> list[dict[str, Any]]:
        """Public class roster: never reveals who is appealing.

        Appeal-specific notions are neutralised: a held seat reads as simply
        ``reserved`` and no rejection id / verdict / appellant marker is emitted.
        """
        out: list[dict[str, Any]] = []
        for s in self.records.seats.values():
            if s.class_id not in (self.records.class_id, self.records.next_class_id):
                continue
            neutral = {
                SEAT_OPEN: "open",
                SEAT_HELD: "reserved",
                SEAT_SIGNED: "occupied",
            }[s.status]
            out.append({
                "seat_id": s.seat_id,
                "class_id": s.class_id,
                "status": neutral,
            })
        return out
