"""Appeal re-judging (复判) tests: cross-round blocks, delivery strategies, swap."""

import tempfile
import unittest

from lottery import DrawService, verify_package
from lottery.appeal import (
    AppealDesk,
    NO_SEAT,
    OfficeRecords,
    REJECTION_UPHELD,
    RejectionSlip,
    SEATED_NEXT_CLASS,
    SEATED_THIS_CLASS,
    Seat,
    WRONGFUL_BLOCK,
    WaitlistOrder,
    review_appeal,
)
from lottery.scenarios import (
    _open_escrow,
    build_cross_round_claim_case,
    build_round_with_relinquished_initial_winner,
)


def fresh_service():
    return DrawService(package_dir=tempfile.mkdtemp())


def cross_round_svc():
    svc = fresh_service()
    case = build_cross_round_claim_case(svc)
    return svc, case


def appeal_for(case, rejection_id="REJ-1", ticket=None):
    return RejectionSlip(
        rejection_id,
        "乙",
        ticket or case["b_shared_winner"],
        case["shared_hh"],
        "甲",
        case["a_shared_ticket"],
        case["shared_hh"],
    )


class TestCrossRoundRejudging(unittest.TestCase):
    """A 甲 claim is not grounds to block a genuine 乙 seat."""

    def test_甲_claim_does_not_block_乙_seat(self):
        svc, case = cross_round_svc()
        verdict = review_appeal(svc, appeal_for(case))
        self.assertEqual(verdict.code, WRONGFUL_BLOCK)
        self.assertTrue(verdict.wrongful_block)
        # the ruling cites the 乙 ticket, the 乙 round, the rejection id and 甲 grounds
        self.assertEqual(verdict.round_id, "乙")
        self.assertEqual(verdict.ticket_id, case["b_shared_winner"])
        self.assertEqual(verdict.rejection_id, "REJ-1")
        self.assertEqual(verdict.cited_round_id, "甲")
        self.assertEqual(verdict.cited_ticket_id, case["a_shared_ticket"])
        self.assertEqual(verdict.effective_winners, case["b_winners"])

    def test_甲_claim_with_no_乙_seat_is_upheld(self):
        # same household claimed 甲 but only holds a *losing* sibling ticket in 乙
        svc, case = cross_round_svc()
        verdict = review_appeal(svc, appeal_for(case, "REJ-LOSE", case["b_shared_loser"]))
        self.assertEqual(verdict.code, REJECTION_UPHELD)
        self.assertFalse(verdict.wrongful_block)

    def test_packet_not_recomputing_is_insufficient(self):
        svc, case = cross_round_svc()
        # corrupt 乙's published packet so it no longer independently recomputes
        bad = dict(svc.packages["乙"])
        bad["draw_winners"] = list(reversed(bad["draw_winners"]))
        svc.packages["乙"] = bad
        verdict = review_appeal(svc, appeal_for(case))
        self.assertEqual(verdict.code, "INSUFFICIENT_EVIDENCE")
        self.assertFalse(verdict.wrongful_block)

    def test_rejudging_mutates_no_published_material(self):
        svc, case = cross_round_svc()
        before_b = svc.package("乙")
        before_a = svc.package("甲")
        review_appeal(svc, appeal_for(case))
        self.assertEqual(svc.package("乙"), before_b)
        self.assertEqual(svc.package("甲"), before_a)
        self.assertTrue(verify_package(svc.package("乙")).ok)


class TestOfficeResolution(unittest.TestCase):
    """Settling against the office's own records; outcomes queryable by id."""

    def _desk(self, svc, case, *, open_seats=1, makeup=0, permitted=True):
        rec = OfficeRecords(
            class_id="乙班", next_class_id="次班", makeup_quota=makeup,
        )
        if permitted:
            rec.attendance_permitted = {case["b_shared_winner"], case["shared_hh"]}
        for i in range(open_seats):
            rec.add_seat(Seat(f"S-{i+1}", "乙班"))
        return AppealDesk(svc, rec)

    def test_wrongful_block_seated_in_this_class(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case)
        out = desk.resolve(appeal_for(case), cutoff="2026-12-05")
        self.assertEqual(out.code, SEATED_THIS_CLASS)
        self.assertEqual(out.class_id, "乙班")
        self.assertTrue(out.seat_id)
        # queryable by the rejection id
        self.assertEqual(desk.outcome("REJ-1").seat_id, out.seat_id)

    def test_upheld_appeal_gets_no_seat(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case)
        out = desk.resolve(appeal_for(case, "REJ-LOSE", case["b_shared_loser"]))
        self.assertEqual(out.code, REJECTION_UPHELD)
        self.assertEqual(out.seat_id, "")

    def test_wrongful_but_ineligible_records_reason(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case, permitted=False)
        out = desk.resolve(appeal_for(case))
        self.assertEqual(out.code, NO_SEAT)
        self.assertIn("not currently eligible", out.reason)

    def test_legitimate_signed_seat_is_never_revoked(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case, open_seats=2)
        # a seat already signed to an unrelated holder
        desk.records.add_seat(
            Seat("LEGIT", "乙班", status="signed", holder="OTHER")
        )
        desk.resolve(appeal_for(case))
        self.assertEqual(desk.records.seats["LEGIT"].status, "signed")
        self.assertEqual(desk.records.seats["LEGIT"].holder, "OTHER")

    def test_public_roster_hides_appellant(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case)
        desk.resolve(appeal_for(case))
        pub = desk.public_seat_map()
        for row in pub:
            self.assertNotIn("booking", row)
            self.assertNotIn("holder", row)
            self.assertNotIn("rejection", str(row).lower())
        self.assertTrue(all(row["status"] in {"open", "occupied", "reserved"} for row in pub))

    def test_wrongful_no_open_seat_falls_to_next_class_makeup(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case, open_seats=0, makeup=1)
        out = desk.resolve(appeal_for(case), allow_makeup=True)
        self.assertEqual(out.code, SEATED_NEXT_CLASS)
        self.assertEqual(out.class_id, "次班")

    def test_wrongful_no_seat_no_makeup(self):
        svc, case = cross_round_svc()
        desk = self._desk(svc, case, open_seats=0, makeup=0)
        out = desk.resolve(appeal_for(case), allow_makeup=True)
        self.assertEqual(out.code, NO_SEAT)
        self.assertIn("no genuinely available seat", out.reason)


class TestContestedLastSeat(unittest.TestCase):
    """Both delivery strategies share one cutoff and one makeup promise."""

    def _setup(self, strategy, *, verified=True, makeup=1):
        svc, case = cross_round_svc()
        rec = OfficeRecords(
            class_id="乙班", next_class_id="次班", makeup_quota=makeup,
            attendance_permitted={case["b_shared_winner"], case["shared_hh"]},
        )
        rec.add_seat(Seat("LAST", "乙班"))
        desk = AppealDesk(svc, rec)
        rej = appeal_for(case, "REJ-L")
        wl = WaitlistOrder("WL-1", "WAITER", "HW", "乙班")
        if verified:
            report = desk.resolve_contested_last_seat(
                rej, wl, strategy=strategy, cutoff="2026-12-05"
            )
        else:
            deny = desk.judge(appeal_for(case, "REJ-X", case["b_shared_loser"]))
            report = desk.resolve_contested_last_seat(
                rej, wl, strategy=strategy, cutoff="2026-12-05",
                receipt_arrived_verdict=deny,
            )
        return desk, report

    def test_hold_strategy_verified_seats_appellant_this_class(self):
        desk, report = self._setup("hold", verified=True)
        self.assertEqual(report["appellant"]["code"], SEATED_THIS_CLASS)
        self.assertEqual(report["appellant"]["class_id"], "乙班")
        self.assertEqual(report["waitlister"]["code"], "WAITED_NO_SEAT")
        self.assertTrue(report["waitlist_order"]["issued"])

    def test_hold_strategy_not_verified_seats_waitlister(self):
        desk, report = self._setup("hold", verified=False)
        self.assertEqual(report["waitlister"]["code"], SEATED_THIS_CLASS)
        self.assertEqual(report["waitlister"]["class_id"], "乙班")

    def test_immediate_strategy_verified_seats_appellant_next_class(self):
        desk, report = self._setup("immediate", verified=True)
        self.assertEqual(report["waitlister"]["code"], SEATED_THIS_CLASS)
        self.assertEqual(report["appellant"]["code"], SEATED_NEXT_CLASS)
        self.assertEqual(report["appellant"]["class_id"], "次班")
        self.assertTrue(desk.outcome("REJ-L").extra.get("makeup_used"))

    def test_immediate_strategy_not_verified_releases_booking(self):
        desk, report = self._setup("immediate", verified=False)
        self.assertEqual(report["waitlister"]["code"], SEATED_THIS_CLASS)
        self.assertEqual(report["appellant"]["code"], REJECTION_UPHELD)
        self.assertTrue(desk.outcome("REJ-L").extra.get("released"))
        self.assertEqual(desk.records.makeup_booked, 0)

    def test_immediate_strategy_requires_makeup_capacity(self):
        svc, case = cross_round_svc()
        rec = OfficeRecords(
            class_id="乙班", next_class_id="次班", makeup_quota=0,
            attendance_permitted={case["b_shared_winner"]},
        )
        rec.add_seat(Seat("LAST", "乙班"))
        desk = AppealDesk(svc, rec)
        with self.assertRaises(ValueError):
            desk.resolve_contested_last_seat(
                appeal_for(case, "REJ-L"),
                WaitlistOrder("WL", "W", "HW", "乙班"),
                strategy="immediate", cutoff="2026-12-05",
            )

    def test_contested_needs_exactly_one_open_seat(self):
        svc, case = cross_round_svc()
        rec = OfficeRecords(
            class_id="乙班", next_class_id="次班", makeup_quota=1,
            attendance_permitted={case["b_shared_winner"]},
        )
        rec.add_seat(Seat("A", "乙班"))
        rec.add_seat(Seat("B", "乙班"))
        desk = AppealDesk(svc, rec)
        with self.assertRaises(ValueError):
            desk.resolve_contested_last_seat(
                appeal_for(case, "REJ-L"),
                WaitlistOrder("WL", "W", "HW", "乙班"),
                strategy="hold", cutoff="2026-12-05",
            )


class TestSwapTrap(unittest.TestCase):
    """Swapping to a relinquished initial winner cannot be a wrongful block."""

    def _setup(self):
        svc = fresh_service()
        r = build_round_with_relinquished_initial_winner(svc, rid="乙T")
        relinq = r["relinquished_initial_winner"]
        eff = r["effective_winners"][0]
        eff_hh = svc.rounds["乙T"].household_of(eff)
        svc.claim("乙T", eff)
        _open_escrow(svc, "甲T", [("X1", "GHH"), ("X2", "GT")], quota=2)
        svc.claim("甲T", "X1")
        rec = OfficeRecords(class_id="乙T", attendance_permitted={eff, eff_hh})
        rec.add_seat(Seat("S-OPEN", "乙T"))
        return svc, AppealDesk(svc, rec), eff, eff_hh, relinq

    def test_initial_winner_is_not_effective(self):
        svc, desk, eff, eff_hh, relinq = self._setup()
        relinq_hh = svc.rounds["乙T"].household_of(relinq)
        verdict = review_appeal(
            svc,
            RejectionSlip("R", "乙T", relinq, relinq_hh, "甲T", "X1", "GHH"),
        )
        # no receipt and not an effective winner -> upheld
        self.assertEqual(verdict.code, REJECTION_UPHELD)
        self.assertNotIn(relinq, verdict.effective_winners)

    def test_swap_cannot_be_ruled_wrongful_and_gets_no_seat(self):
        svc, desk, eff, eff_hh, relinq = self._setup()
        genuine = RejectionSlip("REJ-ORIG", "乙T", eff, eff_hh, "甲T", "X1", "GHH")
        self.assertEqual(desk.judge(genuine).code, WRONGFUL_BLOCK)
        out = desk.swap_to_initial_winner(genuine, relinq)
        self.assertNotEqual(out.code, SEATED_THIS_CLASS)
        self.assertEqual(out.seat_id, "")
        # genuine wrong-block evidence kept, original ruling queryable
        self.assertEqual(desk.preserved_evidence("REJ-ORIG").code, WRONGFUL_BLOCK)
        self.assertEqual(desk.outcome("REJ-ORIG").code, REJECTION_UPHELD)
        self.assertTrue(out.extra.get("attendance_revoked"))
        # current attendance permission individually withdrawn
        self.assertFalse(desk.records.attendance_permitted)
        # no seat consumed; legitimate claim and packet untouched
        self.assertEqual(desk.records.seats["S-OPEN"].status, "open")
        self.assertIsNotNone(svc.settlement_receipt("乙T", eff))
        self.assertTrue(verify_package(svc.package("乙T")).ok)


if __name__ == "__main__":
    unittest.main()
