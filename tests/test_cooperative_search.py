import itertools
import unittest

from cooperative_search import Ledger


def plan(upper_bound=None):
    return {
        "version": 1,
        "maximize": True,
        "variables": [[0, 0, 1], [1, 0, 1]],
        "split_variables": [0, 1],
        "upper_bound": upper_bound
    }


def response(task, status, objective=None, upper_bound=None, values=None):
    result = {
        "version": 1,
        "task_id": task["task_id"],
        "status": status,
        "objective": objective,
        "upper_bound": upper_bound
    }
    if values is not None:
        result["values"] = values
    return result


class CooperativeSearchTests(unittest.TestCase):
    def test_initial_regions_cover_every_assignment_exactly_once(self):
        ledger = Ledger(plan(), initial_partitions=4)
        tasks = [ledger.claim(f"worker-{index}") for index in range(4)]
        self.assertIsNone(ledger.claim("extra"))
        for values in itertools.product(range(2), repeat=2):
            matches = sum(all(lower <= values[index] <= upper for index, lower, upper in task["bounds"]) for task in tasks)
            self.assertEqual(matches, 1)
        self.assertFalse(ledger.finished)

    def test_partition_upper_bounds_use_maximum_and_unknown_is_unbounded(self):
        ledger = Ledger(plan(), max_depth=1, initial_partitions=2)
        first, second = ledger.claim("first"), ledger.claim("second")
        ledger.complete(first["task_id"], response(first, "unknown", upper_bound=6))
        self.assertIsNone(ledger.upper_bound)
        ledger.complete(second["task_id"], response(second, "unknown", upper_bound=9))
        self.assertEqual(ledger.upper_bound, 9)
        self.assertFalse(ledger.finished)

    def test_shared_incumbent_prunes_regions_and_supplies_exact_cutoff(self):
        ledger = Ledger(plan(20), max_depth=1, initial_partitions=2)
        first, second = ledger.claim("first"), ledger.claim("second")
        ledger.complete(first["task_id"], response(first, "optimal", 10, 10, [0, 1]))
        ledger.complete(second["task_id"], response(second, "unknown", upper_bound=15))
        next_task = ledger.claim("second")
        self.assertEqual(next_task["cutoff"], 10)
        self.assertNotIn("hint_values", next_task)
        ledger.complete(next_task["task_id"], response(next_task, "infeasible"))
        self.assertTrue(ledger.finished)
        self.assertEqual(ledger.outcome, "optimal")
        self.assertEqual(ledger.upper_bound, 10)
        self.assertEqual(ledger.snapshot()["gap"], 0)

    def test_cutoff_infeasibility_is_not_global_infeasibility(self):
        ledger = Ledger(plan(), max_depth=1, initial_partitions=2)
        first = ledger.claim("one")
        ledger.complete(first["task_id"], response(first, "optimal", -4, -4, [0, 0]))
        second = ledger.claim("two")
        self.assertEqual(second["cutoff"], -4)
        ledger.complete(second["task_id"], response(second, "infeasible"))
        self.assertEqual(ledger.outcome, "optimal")
        self.assertEqual(ledger.objective, -4)

    def test_all_infeasible_regions_establish_infeasibility(self):
        ledger = Ledger(plan(), initial_partitions=4)
        while not ledger.finished:
            task = ledger.claim("one")
            ledger.complete(task["task_id"], response(task, "infeasible"))
        self.assertEqual(ledger.outcome, "infeasible")
        self.assertIsNone(ledger.objective)

    def test_timeout_splits_or_retries_without_losing_coverage(self):
        ledger = Ledger(plan(), initial_partitions=1, max_depth=1)
        task = ledger.claim("first")
        ledger.complete(task["task_id"], response(task, "unknown"))
        self.assertEqual(ledger.snapshot()["pending"], 2)
        child = ledger.claim("first")
        ledger.complete(child["task_id"], response(child, "unknown"))
        self.assertEqual(ledger.snapshot()["pending"], 2)
        self.assertFalse(ledger.finished)

    def test_released_task_cannot_close_reassigned_region(self):
        ledger = Ledger(plan(), initial_partitions=1)
        old = ledger.claim("lost")
        self.assertTrue(ledger.release(old["task_id"]))
        fresh = ledger.claim("replacement")
        self.assertNotEqual(old["task_id"], fresh["task_id"])
        self.assertFalse(ledger.complete(old["task_id"], response(old, "infeasible")))
        self.assertFalse(ledger.finished)
        ledger.complete(fresh["task_id"], response(fresh, "optimal", 2, 2, [1, 1]))
        self.assertFalse(ledger.complete(fresh["task_id"], response(fresh, "infeasible")))
        self.assertEqual(ledger.outcome, "optimal")

    def test_malformed_candidate_never_updates_proof_or_incumbent(self):
        ledger = Ledger(plan(), initial_partitions=2)
        task = ledger.claim("one")
        invalid = [
            response(task, "optimal", 2.5, 3, [0, 1]),
            response(task, "optimal", 3, 2, [0, 1]),
            response(task, "optimal", 2, 2, [1, 1]),
            response(task, "optimal", 2, float("nan"), [0, 1]),
            response(task, "unknown", 2, 2, [0, 1]),
            response(task, "error")
        ]
        for result in invalid:
            with self.subTest(result=result), self.assertRaises(ValueError):
                ledger.complete(task["task_id"], result)
            self.assertIsNone(ledger.incumbent)
            self.assertEqual(ledger.snapshot()["running"], 1)
        self.assertTrue(ledger.release(task["task_id"]))

    def test_fractional_bound_is_not_rounded_into_false_proof(self):
        ledger = Ledger(plan(), initial_partitions=1, max_depth=0)
        task = ledger.claim("one")
        ledger.complete(task["task_id"], response(task, "feasible", 1, 1.000001, [0, 1]))
        self.assertFalse(ledger.finished)
        self.assertGreater(ledger.upper_bound, 1)

    def test_completed_result_and_settings_are_owned_copies(self):
        ledger = Ledger(plan(), initial_partitions=1)
        settings = {"threads": 8}
        task = ledger.claim("one", settings)
        settings["threads"] = 1
        self.assertEqual(task["settings"]["threads"], 8)
        result = response(task, "optimal", 2, 2, [1, 1])
        result["problem_json"] = "checked model"
        ledger.complete(task["task_id"], result)
        result["values"][0] = 0
        candidate = ledger.incumbent
        self.assertEqual(candidate["values"], [1, 1])
        self.assertEqual(candidate["problem_json"], "checked model")
        candidate["objective"] = 0
        self.assertEqual(ledger.objective, 2)

    def test_bruteforce_partitioned_search_matches_integer_optimum(self):
        cases = [
            (lambda x, y: True, lambda x, y: 3 * x - 2 * y),
            (lambda x, y: x + y == 1, lambda x, y: -x - y),
            (lambda x, y: x + y > 2, lambda x, y: x + y)
        ]
        for feasible, score in cases:
            ledger = Ledger(plan(), initial_partitions=4)
            expected = [score(*values) for values in itertools.product(range(2), repeat=2) if feasible(*values)]
            while not ledger.finished:
                task = ledger.claim("worker")
                candidates = [values for values in itertools.product(range(2), repeat=2)
                              if feasible(*values)
                              and all(lower <= values[index] <= upper for index, lower, upper in task["bounds"])
                              and (task["cutoff"] is None or score(*values) > task["cutoff"])]
                if candidates:
                    best = max(candidates, key=lambda values: score(*values))
                    objective = score(*best)
                    result = response(task, "optimal", objective, objective, list(best))
                else:
                    result = response(task, "infeasible")
                ledger.complete(task["task_id"], result)
            self.assertEqual(ledger.objective, max(expected) if expected else None)
            self.assertEqual(ledger.outcome, "optimal" if expected else "infeasible")

    def test_neighborhood_waits_for_incumbent_and_keeps_one_proof_region(self):
        ledger = Ledger(plan(), strategy="neighborhood")
        first = ledger.claim("proof", {"time_limit": 30})
        self.assertEqual(first["bounds"], [])
        self.assertIsNone(ledger.claim("helper"))
        ledger.complete(first["task_id"], response(first, "feasible", 0, 2, [0, 0]))
        proof = ledger.claim("proof", {"time_limit": 30})
        helper = ledger.claim("helper", {"time_limit": 30})
        self.assertEqual(proof["bounds"], [])
        self.assertEqual(proof["settings"]["time_limit"], 60)
        self.assertEqual(helper["settings"]["time_limit"], 30)
        self.assertEqual(helper["cutoff"], 0)
        self.assertEqual(len(helper["bounds"]), 1)
        self.assertEqual(ledger.snapshot()["running"], 1)
        self.assertEqual(ledger.snapshot()["helpers"], 1)
        self.assertFalse(ledger.finished)

    def test_neighborhood_local_optimum_is_not_global_proof(self):
        ledger = Ledger(plan(), strategy="neighborhood")
        first = ledger.claim("proof")
        ledger.complete(first["task_id"], response(first, "feasible", 0, 2, [0, 0]))
        proof = ledger.claim("proof")
        helper = ledger.claim("helper")
        fixed = helper["bounds"][0][0]
        values = [0, 0]
        values[1 - fixed] = 1
        ledger.complete(helper["task_id"], response(helper, "optimal", 1, 1, values))
        self.assertEqual(ledger.objective, 1)
        self.assertEqual(ledger.upper_bound, 2)
        self.assertFalse(ledger.finished)
        self.assertEqual(ledger.snapshot()["pending"], 0)
        ledger.complete(proof["task_id"], response(proof, "unknown", upper_bound=2))
        retry = ledger.claim("proof")
        self.assertEqual(retry["cutoff"], 1)
        ledger.complete(retry["task_id"], response(retry, "optimal", 2, 2, [1, 1]))
        self.assertEqual(ledger.outcome, "optimal")
        self.assertEqual(ledger.upper_bound, 2)
        self.assertIsNone(ledger.claim("helper"))

    def test_neighborhood_infeasibility_and_lost_helper_never_close_root(self):
        ledger = Ledger(plan(), strategy="neighborhood")
        first = ledger.claim("proof")
        ledger.complete(first["task_id"], response(first, "feasible", 0, 2, [0, 0]))
        proof = ledger.claim("proof")
        helper = ledger.claim("helper")
        ledger.complete(helper["task_id"], response(helper, "infeasible"))
        self.assertFalse(ledger.finished)
        self.assertEqual(ledger.upper_bound, 2)
        other = ledger.claim("helper")
        self.assertTrue(ledger.release(other["task_id"]))
        self.assertFalse(ledger.complete(other["task_id"], response(other, "infeasible")))
        self.assertEqual(ledger.snapshot()["helpers"], 0)
        self.assertEqual(ledger.snapshot()["running"], 1)
        self.assertEqual(ledger.snapshot()["pending"], 0)
        self.assertTrue(ledger.release(proof["task_id"]))
        self.assertEqual(ledger.snapshot()["pending"], 1)

    def test_retry_quantum_grows_per_region_and_is_capped(self):
        ledger = Ledger(plan(), initial_partitions=1, max_depth=0)
        seen = []
        for _ in range(7):
            task = ledger.claim("proof", {"time_limit": 30})
            seen.append(task["settings"]["time_limit"])
            ledger.complete(task["task_id"], response(task, "unknown"))
        self.assertEqual(seen, [30, 60, 120, 240, 480, 600, 600])

    def test_invalid_strategy_is_rejected(self):
        with self.assertRaises(ValueError):
            Ledger(plan(), strategy="race")

    def test_native_validated_seed_is_retained_before_any_child_completes(self):
        initial = plan()
        initial["incumbent"] = response({"task_id": "seed"}, "feasible", 1)
        initial["incumbent"]["problem_json"] = "checked saved answer"
        ledger = Ledger(initial, initial_partitions=1)
        self.assertEqual(ledger.objective, 1)
        self.assertEqual(ledger.incumbent["problem_json"], "checked saved answer")
        task = ledger.claim("worker")
        self.assertEqual(task["cutoff"], 1)
        ledger.complete(task["task_id"], response(task, "infeasible"))
        self.assertEqual(ledger.outcome, "optimal")
        self.assertEqual(ledger.objective, 1)

    def test_neighborhood_can_start_with_full_validated_seed_assignment(self):
        initial = plan()
        initial["incumbent"] = response({"task_id": "seed"}, "feasible", 0, values=[0, 0])
        ledger = Ledger(initial, strategy="neighborhood")
        proof = ledger.claim("proof")
        helper = ledger.claim("helper")
        self.assertEqual(proof["bounds"], [])
        self.assertEqual(len(helper["bounds"]), 1)
        self.assertEqual(helper["cutoff"], 0)

    def test_neighborhood_seed_uses_public_starts_without_fabricating_auxiliaries(self):
        initial = plan()
        initial["incumbent"] = response({"task_id": "seed"}, "feasible", 0)
        initial["incumbent_start_values"] = [[0, 0], [1, 0]]
        ledger = Ledger(initial, strategy="neighborhood")
        ledger.claim("proof")
        helper = ledger.claim("helper")
        self.assertEqual(len(helper["bounds"]), 1)
        self.assertNotIn("hint_values", helper)
        self.assertEqual(helper["cutoff"], 0)



class FullModelSearchTests(unittest.TestCase):
    def ledger(self, bound=20, strategy="shared"):
        from cooperative_search import FullModelLedger
        return FullModelLedger(plan(bound), ["first", "second"], strategy=strategy)

    def test_every_worker_starts_without_waiting_for_an_incumbent(self):
        ledger = self.ledger()
        first = ledger.claim("first", {"time_limit": 120, "threads": 8})
        second = ledger.claim("second", {"time_limit": 120, "threads": 8})
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        for task in (first, second):
            self.assertEqual(task["settings"]["time_limit"], 0)
            self.assertEqual(task["bounds"], [])
            self.assertIsNone(task["cutoff"])
            self.assertEqual(task["strategy"], "shared")
        self.assertEqual(ledger.snapshot()["running"], 2)
        self.assertIsNone(ledger.claim("first"))

    def test_live_updates_share_before_completion_and_keep_lease(self):
        ledger = self.ledger()
        first, second = ledger.claim("first"), ledger.claim("second")
        ledger.update(first["task_id"], response(first, "feasible", 5, 15, [1, 0]))
        self.assertEqual(ledger.snapshot()["running"], 2)
        exchange = ledger.exchange()
        self.assertEqual(exchange["objective"], 5)
        self.assertEqual(exchange["values"], [1, 0])
        self.assertEqual(exchange["upper_bound"], 15)
        self.assertFalse(ledger.finished)
        # Full-model proof from another solver combines with the first
        # solver's feasible schedule without waiting for either to finish.
        ledger.update(second["task_id"], response(second, "unknown", upper_bound=5))
        self.assertTrue(ledger.finished)
        self.assertEqual(ledger.outcome, "optimal")
        self.assertEqual(ledger.upper_bound, 5)

    def test_exchange_deltas_do_not_retransmit_known_candidate(self):
        ledger = self.ledger()
        task = ledger.claim("first")
        ledger.update(task["task_id"], response(task, "feasible", 5, 15, [1, 0]))
        self.assertIsNone(ledger.exchange(5, 15))
        ledger.update(task["task_id"], response(task, "unknown", upper_bound=12))
        delta = ledger.exchange(5, 15)
        self.assertIsNone(delta["objective"])
        self.assertIsNone(delta["values"])
        self.assertEqual(delta["upper_bound"], 12)

    def test_portfolio_collects_results_without_sharing_them(self):
        ledger = self.ledger(strategy="portfolio")
        task = ledger.claim("first")
        ledger.update(task["task_id"], response(task, "feasible", 5, 15, [1, 0]))
        self.assertEqual(ledger.objective, 5)
        self.assertIsNone(ledger.exchange())
        self.assertEqual(task["strategy"], "portfolio")

    def test_controlled_strategies_filter_the_actual_exchange_payload(self):
        for strategy in ("shared", "solutions", "bounds", "portfolio"):
            with self.subTest(strategy=strategy):
                ledger = self.ledger(strategy=strategy)
                task = ledger.claim("first")
                ledger.update(task["task_id"], response(task, "feasible", 5, 15, [1, 0]))
                delta = ledger.exchange()
                if strategy == "portfolio":
                    self.assertIsNone(delta)
                else:
                    shares_solution = strategy in {"shared", "solutions"}
                    self.assertEqual(delta["objective"], 5 if shares_solution else None)
                    self.assertEqual(delta["values"], [1, 0] if shares_solution else None)
                    self.assertEqual(delta["upper_bound"], 15 if strategy in {"shared", "bounds"} else None)
                # A new proof bound must not sneak into solutions-only traffic.
                ledger.update(task["task_id"], response(task, "unknown", upper_bound=12))
                delta = ledger.exchange(5, 15)
                if strategy in {"shared", "bounds"}:
                    self.assertEqual(delta["upper_bound"], 12)
                    self.assertIsNone(delta["objective"])
                    self.assertIsNone(delta["values"])
                else:
                    self.assertIsNone(delta)

    def test_late_and_replacement_tasks_do_not_inherit_learned_hints_or_cutoffs(self):
        for strategy in ("shared", "solutions", "bounds", "portfolio"):
            with self.subTest(strategy=strategy):
                ledger = self.ledger(strategy=strategy)
                first = ledger.claim("first")
                ledger.update(first["task_id"], response(first, "feasible", 5, 15, [1, 0]))
                task = ledger.claim("second", {"time_limit": 900, "seed": 17, "threads": 8})
                self.assertTrue(ledger.release(task["task_id"]))
                replacement = ledger.claim("second", {"time_limit": 900, "seed": 17, "threads": 8})
                for current in (task, replacement):
                    self.assertEqual(current["bounds"], [])
                    self.assertIsNone(current["cutoff"])
                    self.assertNotIn("hint_values", current)
                    self.assertEqual(current["settings"], {"time_limit": 0, "seed": 17, "threads": 8})
                    self.assertEqual(current["strategy"], "portfolio" if strategy == "portfolio" else "shared")

    def test_every_exchange_mode_combines_full_model_proofs_correctly(self):
        for strategy in ("shared", "solutions", "bounds", "portfolio"):
            with self.subTest(strategy=strategy):
                ledger = self.ledger(strategy=strategy)
                first, second = ledger.claim("first"), ledger.claim("second")
                ledger.update(first["task_id"], response(first, "feasible", 5, 15, [1, 0]))
                ledger.update(second["task_id"], response(second, "unknown", upper_bound=5))
                self.assertTrue(ledger.finished)
                self.assertEqual(ledger.outcome, "optimal")
                self.assertEqual(ledger.objective, 5)
                self.assertEqual(ledger.upper_bound, 5)
                self.assertEqual(ledger.snapshot()["strategy"], strategy)

    def test_unknown_completion_does_not_prove_or_restart_a_search(self):
        ledger = self.ledger()
        task = ledger.claim("first")
        ledger.complete(task["task_id"], response(task, "unknown", upper_bound=15))
        self.assertFalse(ledger.finished)
        self.assertIsNone(ledger.claim("first"))
        self.assertIsNotNone(ledger.claim("second"))
        self.assertEqual(ledger.upper_bound, 15)

    def test_lost_process_can_restart_but_stale_discoveries_are_ignored(self):
        ledger = self.ledger()
        old = ledger.claim("first")
        ledger.update(old["task_id"], response(old, "unknown", upper_bound=10))
        self.assertTrue(ledger.release(old["task_id"]))
        replacement = ledger.claim("first")
        self.assertNotEqual(replacement["task_id"], old["task_id"])
        self.assertFalse(ledger.update(old["task_id"], response(old, "infeasible")))
        self.assertFalse(ledger.finished)
        self.assertEqual(ledger.upper_bound, 10)

    def test_conflicting_full_model_proof_is_rejected_atomically(self):
        ledger = self.ledger()
        first, second = ledger.claim("first"), ledger.claim("second")
        ledger.update(first["task_id"], response(first, "feasible", 5, 15, [1, 0]))
        for result in (response(second, "unknown", upper_bound=4),
                       response(second, "infeasible"),
                       response(second, "optimal", 4, 4, [0, 1])):
            with self.subTest(result=result), self.assertRaises(ValueError):
                ledger.update(second["task_id"], result)
            self.assertEqual(ledger.objective, 5)
            self.assertEqual(ledger.upper_bound, 15)
            self.assertEqual(ledger.snapshot()["running"], 2)

    def test_full_model_infeasibility_proves_the_original_problem(self):
        ledger = self.ledger()
        task = ledger.claim("first")
        ledger.update(task["task_id"], response(task, "infeasible"))
        self.assertTrue(ledger.finished)
        self.assertEqual(ledger.outcome, "infeasible")
        with self.assertRaises(ValueError):
            ledger.update(task["task_id"], response(task, "feasible", 5, 10, [1, 0]))
        self.assertIsNone(ledger.objective)


if __name__ == "__main__":
    unittest.main()
