"""Proof coverage and isolation for the experimental two-machine searches."""

import itertools
import unittest

from cooperative_regions import RegionTrialLedger
from cooperative_search import FullModelLedger

HOSTS = ("A", "B")
PLAN = {"version": 1, "maximize": True,
        "variables": [[0, 0, 1], [1, 0, 1], [2, 0, 2], [3, 0, 2]],
        "split_variables": [0, 1], "upper_bound": 10}
IDENTITY = "original-v1-1234567890abcdef"


def reply(task, status="unknown", upper=None, score=None, values=None, **extra):
    return {"version": 1, "task_id": task["task_id"], "status": status, "upper_bound": upper,
            "objective": score, "values": values, **extra}


def belongs(task, assignment):
    return all(lo <= assignment[i] <= hi for i, lo, hi in task["bounds"])


class TrialRegions(unittest.TestCase):
    def test_split_exhaustive_and_lost_lease_cannot_claim_proof(self):
        ledger = RegionTrialLedger(PLAN, HOSTS, "split")
        first, second = [ledger.claim(w) for w in HOSTS]
        for assignment in itertools.product(range(2), range(2), range(3), range(3)):
            self.assertEqual(sum(belongs(t, assignment) for t in (first, second)), 1)
        ledger.update(first["task_id"], reply(first, upper=4))
        self.assertEqual(ledger.upper_bound, 10)
        ledger.release(second["task_id"])
        self.assertFalse(ledger.complete(second["task_id"], reply(second, "infeasible")))
        self.assertFalse(ledger.finished)
        self.assertEqual(ledger.claim("B")["bounds"], second["bounds"])

    def test_transfers_parent_bounds_and_binary_clauses_only_to_descendants(self):
        ledger = RegionTrialLedger(PLAN, HOSTS, "split_all")
        donor, sibling = [ledger.claim(w) for w in HOSTS]
        facts = {"identity": IDENTITY, "bounds": [[2, 1, 2]], "clauses": [[1, 2]]}
        ledger.update(donor["task_id"], reply(donor, upper=8, facts=facts))
        # A sibling may re-prove a reported hypothesis internally but cannot
        # acquire the donor bounds as hard, unchecked constraints.
        self.assertEqual(ledger.exchange(task_id=sibling["task_id"])["facts"], facts)
        self.assertNotIn([2, 1, 2], sibling["bounds"])
        self.assertEqual(ledger.snapshot()["sharing"]["sibling_recertification_batches"], 1)
        ledger.complete(sibling["task_id"], reply(sibling, "infeasible"))
        self.assertIsNone(ledger.claim("B"))
        self.assertTrue(ledger.wants_handoff(donor["task_id"], 8))
        ledger.complete(donor["task_id"], reply(donor, upper=8, trail_bounds=[[3, 0, 1]]))
        child1, child2 = [ledger.claim(w) for w in HOSTS]
        for child in (child1, child2):
            self.assertIn([2, 1, 2], child["bounds"])
            self.assertIn([3, 0, 1], child["bounds"])
            self.assertEqual(ledger.exchange(task_id=child["task_id"])["facts"], facts)
        self.assertEqual(ledger.snapshot()["sharing"]["native_trail_bounds_cross_worker"], 1)
        self.assertEqual(ledger.snapshot()["sharing"]["linear_trail_bounds_cross_worker"], 1)

    def test_probe_refutation_tightens_global_bound_without_discarding_coverage(self):
        ledger = RegionTrialLedger(PLAN, HOSTS, "probe")
        main, scout = [ledger.claim(w) for w in HOSTS]
        ledger.update(main["task_id"], reply(main, "feasible", 9, 3, [1, 0, 0, 1]))
        self.assertTrue(ledger.wants_handoff(scout["task_id"], 3))
        ledger.complete(scout["task_id"], reply(scout, upper=9))
        probe = ledger.claim("B")
        self.assertEqual(probe["cutoff"], 8)
        self.assertEqual(probe["settings"]["time_limit"], 45)
        ledger.complete(probe["task_id"], reply(probe, "infeasible", 0))
        self.assertEqual(ledger.upper_bound, 8)
        self.assertEqual(ledger.objective, 3)
        self.assertFalse(ledger.finished)
        self.assertEqual(ledger.snapshot()["sharing"]["probes_refuted"], 1)
        ledger.complete(main["task_id"], reply(main, "optimal", 6, 6, [0, 0, 1, 1]))
        self.assertEqual(ledger.outcome, "optimal")

    def test_probe_timeout_does_not_refute_target_and_loss_allows_retry(self):
        ledger = RegionTrialLedger(PLAN, HOSTS, "probe")
        main = ledger.claim("A")
        ledger.update(main["task_id"], reply(main, "feasible", 9, 3, [1, 0, 0, 1]))
        probe = ledger.claim("B")
        ledger.release(probe["task_id"])
        retried = ledger.claim("B")
        self.assertEqual(retried["cutoff"], probe["cutoff"])
        ledger.complete(retried["task_id"], reply(retried))
        self.assertEqual(ledger.upper_bound, 9)
        self.assertFalse(ledger.finished)

    def test_only_scalar_incumbent_used_in_incompatible_sibling(self):
        ledger = RegionTrialLedger(PLAN, HOSTS, "split_all")
        a, b = [ledger.claim(w) for w in HOSTS]
        ledger.update(a["task_id"], reply(a, "feasible", 9, 7, [0, 0, 0, 1]))
        self.assertIsNone((ledger.exchange(task_id=b["task_id"]) or {}).get("values"))
        self.assertFalse(ledger.wants_handoff(b["task_id"], 5))
        self.assertTrue(ledger.wants_handoff(b["task_id"], 21))
        ledger.complete(b["task_id"], reply(b, upper=10))
        replacement = ledger.claim("B")
        self.assertEqual(replacement["cutoff"], 7)
        self.assertNotIn("hint_values", replacement)
        self.assertIsNone((ledger.exchange(task_id=replacement["task_id"]) or {}).get("values"))
        ledger.complete(replacement["task_id"], reply(replacement, "infeasible", 0))
        self.assertFalse(ledger.finished)
        self.assertEqual(ledger.upper_bound, 9)
        ledger.complete(a["task_id"], reply(a, "optimal", 7, 7, [0, 0, 0, 1]))
        self.assertEqual((ledger.outcome, ledger.upper_bound), ("optimal", 7))

    def test_minimal_split_uses_no_cross_region_incumbent_or_cutoff(self):
        for mode in ("split","split_trail"):
            ledger = RegionTrialLedger(PLAN, HOSTS, mode)
            a = ledger.claim("A")
            ledger.update(a["task_id"], reply(a, "feasible", 9, 7, [0, 0, 0, 1]))
            b = ledger.claim("B")
            self.assertIsNone(b["cutoff"])
            self.assertIsNone(ledger.exchange(task_id=b["task_id"]))

    def test_unproved_suggestions_are_offered_only_to_recertifying_receiver(self):
        facts = {"identity": IDENTITY, "bounds": [], "clauses": [], "suggestions": [[2, 1, 2]]}
        ledger = FullModelLedger(PLAN, HOSTS, "domains")
        donor, peer = [ledger.claim(w) for w in HOSTS]
        ledger.update(donor["task_id"], reply(donor, facts=facts))
        self.assertEqual(ledger.exchange(task_id=peer["task_id"])["facts"], facts)
        ledger = RegionTrialLedger(PLAN, HOSTS, "split_trail")
        donor, sibling = [ledger.claim(w) for w in HOSTS]
        ledger.update(donor["task_id"], reply(donor, facts=facts))
        ledger.complete(sibling["task_id"], reply(sibling, "infeasible"))
        self.assertIsNone(ledger.claim("B"))
        self.assertTrue(ledger.wants_handoff(donor["task_id"], 8))
        ledger.complete(donor["task_id"], reply(donor))
        child = ledger.claim("B")
        self.assertNotIn([2, 1, 2], child["bounds"])
        self.assertEqual(ledger.exchange(task_id=child["task_id"])["facts"], facts)

    def test_native_representation_upgrade_for_same_original_assignment(self):
        ledger = FullModelLedger(PLAN, HOSTS, "all_info")
        a, b = [ledger.claim(w) for w in HOSTS]
        item = reply(a, "feasible", 9, 7, [0, 0, 0, 1])
        ledger.update(a["task_id"], item)
        ledger.update(a["task_id"], {**item, "presolved_id":"layout", "presolved_values":[7, 4]})
        upgraded = ledger.exchange(7, 9, b["task_id"])
        self.assertEqual(upgraded["presolved_values"], [7, 4])
        self.assertIsNone(ledger.exchange(7, 9, b["task_id"], "layout"))
        self.assertEqual(ledger.snapshot()["sharing"]["incumbent_updates"], 1)

    def test_flat_channels_are_independent_and_cutoff_has_no_pool_payload(self):
        for strategy in ("portfolio", "cutoff", "solutions", "bounds", "domains", "clauses", "all_info"):
            ledger = FullModelLedger(PLAN, HOSTS, strategy)
            a, b = [ledger.claim(w) for w in HOSTS]
            facts = {"identity": IDENTITY, "bounds": [[2, 0, 1]] if a.get("share_variable_bounds") else [],
                     "clauses": [[0, 1]] if a.get("share_clauses") else []}
            ledger.update(a["task_id"], reply(a, "feasible", 9, 3, [0, 1, 0, 1],
                          presolved_id="layout", presolved_values=[4],
                          facts=facts if (facts["bounds"] or facts["clauses"]) else None))
            update = ledger.exchange(task_id=b["task_id"]) or {}
            self.assertEqual(update.get("objective") is not None, strategy in ("cutoff", "solutions", "all_info"))
            self.assertEqual(update.get("upper_bound") is not None, strategy in ("bounds", "all_info"))
            self.assertEqual("presolved_id" in update, strategy in ("solutions", "all_info"))
            self.assertEqual(bool(update.get("facts")), strategy in ("domains", "clauses", "all_info"))
