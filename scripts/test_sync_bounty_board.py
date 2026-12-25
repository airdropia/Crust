"""Unit tests for the duplicate-acceptance guard in sync_bounty_board.

Run from the repository root:  python3 -m unittest scripts.test_sync_bounty_board

Calibration cases come from real history:
- PR #400 accepted PQ-01 (active -> accepted): must pass.
- PR #423 refined PQ-01's credit after acceptance (note + pr_url only,
  contributor and accepted_at untouched): must pass.
- PR #424 re-recorded CC-03's acceptance after PR #423 had already
  recorded it (fresh accepted_at against an already-accepted base):
  must fail, naming CC-03.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_bounty_board import duplicate_acceptance_errors  # noqa: E402


def slot(**kw):
    base = {
        "slot_id": "XX-01",
        "status": "active",
        "stage": "activated_pr_pending",
        "contributor": "alice",
        "contributor_id": 111,
        "accepted_at": None,
        "pr_url": None,
        "acceptance_comment_url": None,
        "note": "activated",
    }
    base.update(kw)
    return base


def ledger(*slots):
    return {"slots": list(slots)}


ACCEPTED = dict(status="accepted", stage="accepted_awaiting_address",
                accepted_at="2026-12-24T21:17:13Z",
                pr_url="https://github.com/Solizardking/Crust/pull/376",
                note="Accepted.")


class DuplicateAcceptanceTests(unittest.TestCase):
    def test_first_acceptance_passes(self):
        base = ledger(slot())
        new = ledger(slot(**ACCEPTED))
        self.assertEqual(duplicate_acceptance_errors(base, new), [])

    def test_credit_refinement_passes(self):
        # PR #423 on PQ-01: pr_url re-pointed and note rewritten, identity kept.
        base = ledger(slot(**ACCEPTED))
        refined = dict(ACCEPTED,
                       pr_url="https://github.com/Solizardking/Crust/pull/399",
                       note="Accepted native Crust model (#399, merged).",
                       acceptance_comment_url="https://github.com/Solizardking/Crust/issues/339#issuecomment-1")
        self.assertEqual(duplicate_acceptance_errors(base, ledger(slot(**refined))), [])

    def test_duplicate_acceptance_fails(self):
        # PR #424 on CC-03: a fresh accepted_at against an accepted base.
        base = ledger(slot(slot_id="CC-03", contributor="Rahulboss7788",
                           contributor_id=355886118, **ACCEPTED))
        dup = dict(ACCEPTED, accepted_at="2026-12-25T00:20:00Z")
        errors = duplicate_acceptance_errors(
            base, ledger(slot(slot_id="CC-03", contributor="Rahulboss7788",
                              contributor_id=355886118, **dup)))
        self.assertEqual(len(errors), 1)
        self.assertIn("CC-03", errors[0])
        self.assertIn("accepted_at", errors[0])

    def test_contributor_rewrite_fails(self):
        base = ledger(slot(**ACCEPTED))
        stolen = dict(ACCEPTED, contributor="mallory", contributor_id=999)
        errors = duplicate_acceptance_errors(base, ledger(slot(**stolen)))
        self.assertEqual(len(errors), 1)
        self.assertIn("contributor", errors[0])

    def test_accepted_to_paid_passes(self):
        base = ledger(slot(**ACCEPTED))
        paid = dict(ACCEPTED, status="paid", stage="paid",
                    tx_signature="sig", paid_at="2026-12-26T00:00:00Z",
                    paid_asset="SOL", paid_amount=0.25)
        self.assertEqual(duplicate_acceptance_errors(base, ledger(slot(**paid))), [])

    def test_edits_to_unaccepted_slots_pass(self):
        base = ledger(slot(), slot(slot_id="XX-02", status="open",
                                   stage="open_for_activation", contributor=None,
                                   contributor_id=None))
        new = ledger(slot(contributor="bob", contributor_id=222),
                     slot(slot_id="XX-02", status="open",
                          stage="open_for_activation", contributor=None,
                          contributor_id=None, note="scope edited"))
        self.assertEqual(duplicate_acceptance_errors(base, new), [])

    def test_new_slot_passes(self):
        base = ledger(slot())
        new = ledger(slot(), slot(slot_id="XX-99", **ACCEPTED))
        self.assertEqual(duplicate_acceptance_errors(base, new), [])

    def test_paid_slot_identity_rewrite_fails(self):
        paid = dict(ACCEPTED, status="paid", stage="paid", tx_signature="sig")
        base = ledger(slot(**paid))
        rewritten = dict(paid, accepted_at="2027-01-01T00:00:00Z")
        self.assertEqual(len(duplicate_acceptance_errors(base, ledger(slot(**rewritten)))), 1)


if __name__ == "__main__":
    unittest.main()
