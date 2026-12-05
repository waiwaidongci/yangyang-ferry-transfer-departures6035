"""Contract tests for whole-batch accessible allocation, tickets and changes.

Every business clause from the counter brief is exercised through the same
action dispatch the CLI and HTTP API expose:

* maximise served passengers, then minimise the existing duration+risk cost;
* wheelchair slots on a segment are shared by all itineraries and reserved at
  issue time;
* late boarding records are honoured against reserved slots;
* original tickets stay queryable; affected passengers re-plan from the dock
  they reached and only switch tickets after consent; untouched holds remain;
* concurrent counters reserve against current free slots and retries never
  double-place.
"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import itertools
import json
import random
import unittest

from service.application import Application
from service.domain import batch, wheelchair, tickets as tickets_mod, booking, allocation
from service.domain import workflow
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests.ferry_fixture import FerryCase, PersistedCase, sailing


DAY_SAILINGS = [
    sailing("W01", "West", "Pier", 430, 460, "Coastal"),
    sailing("P21", "Pier", "Reef", 490, 520, "Harbor"),
    sailing("P22", "Pier", "Reef", 540, 570, "Harbor"),
    sailing("W19", "West", "Reef", 465, 600, "Coastal"),
]
CAPS = {"W01": 2, "P21": 1, "P22": 2, "W19": 1}
BATCH4 = {
    "now": 420, "horizon": 240,
    "passengers": [
        {"passenger_id": "P1", "origin": "West", "destination": "Reef"},
        {"passenger_id": "P2", "origin": "West", "destination": "Reef"},
        {"passenger_id": "P3", "origin": "West", "destination": "Reef"},
        {"passenger_id": "P4", "origin": "West", "destination": "Reef"},
    ],
}


class BatchDayCase(FerryCase):
    def load_day(self, caps=None, accessible_extra=0, rule=None, sailings=None):
        self.dispatch("create-schedule", {"label": "batch-day"})
        rows = list(DAY_SAILINGS if sailings is None else sailings)
        self.dispatch("upload-schedule", {"release": 1, "sailings": rows})
        rule_payload = {"port": "Pier", "minimum": 15, "carrier_extra": 5,
                        "accessible_extra": accessible_extra, "dispersion": 8}
        if rule:
            rule_payload.update(rule)
        self.dispatch("set-transfer-rule", rule_payload)
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("set-wheelchair-capacity",
                      {"capacities": CAPS if caps is None else caps})
        return self

    def plan(self, payload=None):
        return self.dispatch("plan-batch", dict(BATCH4 if payload is None else payload))

    def issue(self, payload=None):
        return self.dispatch("issue-tickets", dict(BATCH4 if payload is None else payload))

    def tickets_for(self, passenger_id):
        return self.dispatch("ticket-history", {"passenger_id": passenger_id})["tickets"]


class OptimisationTests(BatchDayCase):
    def test_max_served_then_min_total_cost_matches_brute_force(self):
        self.load_day()
        plan = self.plan()
        # The tight shared caps make only 3 of 4 passengers placeable.
        self.assertEqual(plan["status"], "partial")
        self.assertEqual(plan["served"], 3)
        self.assertEqual(plan["unserved_count"], 1)

        # Independent brute force over every passenger x candidate combination.
        common = batch.common_params(BATCH4)
        index = batch.boat_index(self.db, 1)
        options_by_pax = []
        for passenger in batch.parse_passengers(BATCH4):
            options, _ = batch.build_options(self.db, 1, passenger, common, index)
            options_by_pax.append(options)
        caps, default = batch.resolve_capacities(self.db, 1, BATCH4)
        best = None
        for choices in itertools.product(*[opts + [None] for opts in options_by_pax]):
            usage = {}
            cost = 0.0
            served = 0
            for option in choices:
                if option is None:
                    continue
                served += 1
                cost = round(cost + option["cost"], 5)
                for boat, units in option["usage"].items():
                    usage[boat] = usage.get(boat, 0) + units
            feasible = all(
                (cap_for := batch.cap_for(caps, default, boat)) is None
                or used <= cap_for for boat, used in usage.items())
            if not feasible:
                continue
            key = (len(options_by_pax) - served, cost)
            if best is None or key < best[0]:
                best = (key, choices)
        self.assertEqual((len(BATCH4["passengers"]) - plan["served"],
                         plan["total_cost"]), best[0])
        # The deterministic DFS assignment is itself capacity-feasible.
        for segment in plan["segments"]:
            if segment["wheelchair_capacity"] is not None:
                self.assertLessEqual(segment["occupied_after"],
                                     segment["wheelchair_capacity"])

    def test_cheapest_chain_wins_for_the_first_passenger(self):
        self.load_day()
        plan = self.plan()
        by_id = {entry["passenger_id"]: entry for entry in plan["passengers"]}
        # P1 takes the cheapest legal accessible itinerary W01/P21.
        self.assertEqual(by_id["P1"]["key"], "W01/P21")
        self.assertEqual(by_id["P1"]["itinerary"]["cost"], by_id["P1"]["cost"])
        self.assertAlmostEqual(
            plan["total_cost"],
            round(sum(e["cost"] for e in plan["passengers"] if e["served"]), 5))

    def test_shared_segment_capacity_couples_itineraries(self):
        self.load_day(caps={"W01": 1, "P21": 1, "P22": 2, "W19": 1})
        plan = self.plan()
        w01 = next(s for s in plan["segments"] if s["boat"] == "W01")
        self.assertLessEqual(w01["allocated"], 1)
        self.assertEqual(w01["wheelchair_capacity"], 1)
        # With a single W01 slot the two W01 chains plus the W19 direct can
        # still serve at most two passengers (W19 does not use W01).
        self.assertEqual(plan["served"], 2)
        self.assertTrue(any(e["reason"] == "wheelchair_capacity"
                            for e in plan["passengers"] if not e["served"]))

    def test_capacity_unbounded_when_not_configured(self):
        self.load_day(caps={})
        # No caps and no default: every passenger gets a legal journey.
        plan = self.plan()
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(plan["served"], 4)

    def test_accessible_buffer_can_remove_a_chain(self):
        self.load_day(accessible_extra=12, caps=CAPS)
        accessible = self.plan(BATCH4)
        keys = [e["key"] for e in accessible["passengers"] if e["served"]]
        # W01 arrives Pier 460; accessible cross-carrier minimum is
        # 15 + 12 + 5 = 32; P21 departs 490 -> layover 30 -> ineligible.
        self.assertNotIn("W01/P21", keys)
        self.assertIn("W19", keys)
        ordinary_payload = {
            "now": 420, "passengers": [
                {"passenger_id": "O1", "origin": "West", "destination": "Reef",
                 "accessible": False}]}
        ordinary = self.dispatch("plan-batch", ordinary_payload)
        self.assertEqual(ordinary["passengers"][0]["key"], "W01/P21")

    def test_capacity_can_come_from_upload_rows_and_request(self):
        rows = [dict(DAY_SAILINGS[0], wheelchair_capacity=3),
                dict(DAY_SAILINGS[1], wheelchair_capacity=1),
                DAY_SAILINGS[2], DAY_SAILINGS[3]]
        self.load_day(caps={}, sailings=rows)
        report = self.dispatch("capacity-report", {})
        caps = {s["boat"]: s["wheelchair_capacity"] for s in report["segments"]}
        self.assertEqual(caps["W01"], 3)
        self.assertEqual(caps["P21"], 1)
        # A request map overrides stored configuration for the call.  W19 is
        # closed (cap 0), so the passenger must take a W01 chain instead.
        plan = self.dispatch("plan-batch", {
            "now": 420,
            "capacities": {"W19": 0},
            "passengers": [{"passenger_id": "X1", "origin": "West",
                            "destination": "Reef"}]})
        w19 = next(s for s in plan["segments"] if s["boat"] == "W19")
        self.assertEqual(w19["wheelchair_capacity"], 0)
        self.assertTrue(plan["passengers"][0]["served"])
        self.assertNotEqual(plan["passengers"][0]["key"], "W19")
        self.assertEqual(w19["occupied_after"], 0)

    def test_find_journeys_accepts_the_whole_batch(self):
        self.load_day()
        result = self.dispatch("find-journeys", BATCH4)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["served"], 3)
        self.assertTrue(result["plan"]["passengers"])

    def test_solver_is_exact_on_random_small_instances(self):
        rng = random.Random(2611)
        for _ in range(40):
            n = rng.randint(1, 5)
            boats = [f"S{j}" for j in range(rng.randint(1, 3))]
            caps = {boat: rng.randint(1, 3) for boat in boats}
            baseline = {boat: rng.randint(0, caps[boat]) for boat in boats}
            pax_options = []
            for _ in range(n):
                opts = []
                for _ in range(rng.randint(0, 3)):
                    usage = {boat: rng.randint(1, 2)
                             for boat in rng.sample(boats, rng.randint(1, len(boats)))}
                    opts.append({"key": f"k{len(opts)}", "cost": rng.randint(1, 50),
                                 "usage": usage})
                opts.sort(key=lambda o: o["cost"])
                pax_options.append(opts)
            got = batch.optimize_batch(pax_options, caps, None, baseline)
            best_key = None
            for choices in itertools.product(*[opts + [None] for opts in pax_options]):
                usage = dict(baseline)
                cost, served = 0.0, 0
                for option in choices:
                    if option is None:
                        continue
                    served += 1
                    cost += option["cost"]
                    for boat, units in option["usage"].items():
                        usage[boat] = usage.get(boat, 0) + units
                if all(usage.get(b, 0) <= caps[b] for b in boats):
                    key = (n - served, round(cost, 5))
                    best_key = key if best_key is None or key < best_key else best_key
            self.assertEqual((n - got["served"], got["total_cost"]), best_key)


class TicketingTests(BatchDayCase):
    def test_issue_reserves_every_shared_segment_slot(self):
        self.load_day()
        outcome = self.issue()
        self.assertEqual(outcome["created_count"], 3)
        self.assertEqual(outcome["reused_count"], 0)
        refs = outcome["ticket_refs"]
        self.assertEqual(refs, ["T1", "T2", "T3"])
        with self.db:
            tickets = self.db.execute("SELECT passenger_id,status FROM ticket ORDER BY id").fetchall()
            self.assertEqual([tuple(r) for r in tickets],
                             [("P1", "issued"), ("P2", "issued"), ("P3", "issued")])
            occupied = dict(self.db.execute(
                """SELECT boat, SUM(wheelchair_units) FROM ticket_leg
                   WHERE status IN ('reserved','boarded') GROUP BY boat"""))
        self.assertEqual(occupied, {"W01": 2, "P21": 1, "P22": 1, "W19": 1})
        report = self.dispatch("capacity-report", {})
        remaining = {s["boat"]: s["remaining"] for s in report["segments"]}
        self.assertEqual(remaining, {"W01": 0, "P21": 0, "P22": 1, "W19": 0})

    def test_repeat_issue_reuses_tickets_and_never_double_places(self):
        self.load_day()
        first = self.issue()
        second = self.issue()
        self.assertEqual(first["created_count"], 3)
        self.assertEqual(second["created_count"], 0)
        self.assertEqual(second["reused_count"], 3)
        self.assertEqual(second["ticket_refs"], first["ticket_refs"])
        with self.db:
            self.assertEqual(self.db.execute("SELECT count(*) FROM ticket").fetchone()[0], 3)
            # W01/P21 (2 legs) + W19 direct (1) + W01/P22 (2) = 5 legs.
            self.assertEqual(self.db.execute("SELECT count(*) FROM ticket_leg").fetchone()[0], 5)

    def test_issue_from_persisted_batch_id(self):
        self.load_day()
        plan = self.plan()
        outcome = self.dispatch("issue-tickets", {"batch_id": plan["batch_id"]})
        self.assertEqual(outcome["created_count"], 3)
        self.assertEqual(len(outcome["tickets"]), 3)

    def test_explicit_plan_object_is_issued(self):
        self.load_day()
        plan = self.plan()
        outcome = self.dispatch("issue-tickets", {"plan": plan})
        self.assertEqual(outcome["created_count"], 3)

    def test_overflowing_explicit_assignment_is_rejected_without_partial_tickets(self):
        self.load_day(caps={"W01": 1, "P21": 1, "P22": 1, "W19": 1})
        plan = self.plan()
        # Force two assignments onto P21 despite its single slot by handing an
        # explicit plan whose P1 and P3 both carry W01/P21 itineraries.
        p1 = next(e for e in plan["passengers"] if e["passenger_id"] == "P1")
        p3 = next(e for e in plan["passengers"] if e["passenger_id"] == "P3")
        p3["itinerary"] = p1["itinerary"]
        p3["key"] = p1["key"]
        p3["served"] = True
        with self.assertRaises(batch.CapacityConflict):
            self.dispatch("issue-tickets", {"plan": plan})
        with self.db:
            self.assertEqual(self.db.execute("SELECT count(*) FROM ticket").fetchone()[0], 0)

    def test_bad_passenger_payload_is_rejected(self):
        self.load_day()
        with self.assertRaises(ValueError):
            self.dispatch("plan-batch", {"now": 420, "passengers": []})
        with self.assertRaises(ValueError):
            self.dispatch("plan-batch", {"now": "420", "passengers": BATCH4["passengers"]})


class BoardingTests(BatchDayCase):
    def setUp(self):
        super().setUp()
        self.load_day()
        self.issue()

    def test_late_boarding_record_is_honoured_against_reserved_slot(self):
        outcome = self.dispatch("record-boarding", {
            "now": 500,
            "boardings": [{"record_id": "BR1", "passenger_id": "P1",
                           "boat": "W01", "received": 480}]})
        self.assertEqual(outcome["accepted"], 1)
        receipt = outcome["receipts"][0]
        self.assertTrue(receipt["late"])
        self.assertEqual(receipt["status"], "boarded")
        ticket = self.tickets_for("P1")[0]
        self.assertEqual(ticket["status"], "boarded")
        w01_leg = next(leg for leg in ticket["legs"] if leg["boat"] == "W01")
        self.assertEqual(w01_leg["status"], "boarded")
        # The reserved slot stays counted as occupied (boarding consumes it).
        report = self.dispatch("capacity-report", {})
        w01 = next(s for s in report["segments"] if s["boat"] == "W01")
        self.assertEqual(w01["occupied"], 2)

    def test_duplicate_boarding_record_is_idempotent(self):
        record = {"record_id": "BR-DUP", "passenger_id": "P1", "boat": "W01"}
        first = self.dispatch("record-boarding", record)
        second = self.dispatch("record-boarding", record)
        self.assertEqual(first["accepted"], 1)
        self.assertEqual(second["receipts"][0]["reason"], "duplicate")
        with self.db:
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM boarding_record").fetchone()[0], 1)

    def test_unknown_segment_record_is_reported_per_row_but_valid_row_accepted(self):
        outcome = self.dispatch("record-boarding", {"boardings": [
            {"record_id": "BR-OK", "passenger_id": "P2", "boat": "W19"},
            {"record_id": "BR-BAD", "passenger_id": "P1", "boat": "GHOST"},
        ]})
        self.assertEqual(outcome["accepted"], 1)
        self.assertEqual(len(outcome["rejected"]), 1)
        self.assertEqual(outcome["rejected"][0]["row"], 1)


class ReplanConsentTests(BatchDayCase):
    def _disrupt_p21_and_board_p1(self, now=500):
        self.load_day()
        self.issue()
        self.dispatch("record-boarding", {
            "now": now,
            "boardings": [{"record_id": "BR-P1-W01", "passenger_id": "P1",
                           "boat": "W01", "received": 480}]})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "P21", "sequence": 1, "state": "cancelled", "received": now}]})
        return self.dispatch("replan-affected", {"now": now, "horizon": 240})

    def test_affected_boarded_passenger_is_replanned_from_reached_dock(self):
        replan = self._disrupt_p21_and_board_p1()
        self.assertEqual(replan["affected"], 1)
        self.assertEqual(replan["proposal_count"], 1)
        proposal = replan["proposals"][0]
        self.assertEqual(proposal["passenger_id"], "P1")
        self.assertEqual(proposal["current_dock"], "Pier")
        self.assertEqual(proposal["key"], "P22")
        # Consent has not happened: no new ticket and the original stays live.
        self.assertEqual(self.dispatch("ticket-history", {"passenger_id": "P1"})["count"], 1)
        original = self.tickets_for("P1")[0]
        self.assertEqual(original["ticket_ref"], "T1")
        self.assertEqual(original["status"], "boarded")
        self.assertEqual(original["key"], "W01/P21")

        consent = self.dispatch("consent-change", {
            "proposal_id": proposal["proposal_ref"], "approved": True,
            "consent_by": "passenger-P1"})
        self.assertTrue(consent["applied"])
        self.assertTrue(consent["created"])
        self.assertEqual(consent["ticket"]["key"], "P22")
        self.assertEqual(consent["old_ticket"]["status"], "changed")

        # The original ticket is still queryable with its original itinerary.
        history = self.dispatch("ticket-history", {"passenger_id": "P1"})
        self.assertEqual([(t["ticket_ref"], t["status"], t["key"]) for t in history["tickets"]],
                         [("T4", "issued", "P22"), ("T1", "changed", "W01/P21")])
        original_query = self.dispatch("ticket-history", {"ticket_id": "T1"})["tickets"][0]
        self.assertEqual(original_query["key"], "W01/P21")
        self.assertEqual(original_query["status"], "changed")

        # Unaffected passengers keep their reservations exactly as issued.
        p2 = self.tickets_for("P2")[0]
        p3 = self.tickets_for("P3")[0]
        self.assertEqual((p2["ticket_ref"], p2["status"], p2["key"]), ("T2", "issued", "W19"))
        self.assertEqual((p3["ticket_ref"], p3["status"], p3["key"]), ("T3", "issued", "W01/P22"))

        # The swap released P21 and added P22 demand; capacity stays bounded.
        report = self.dispatch("capacity-report", {})
        by_boat = {s["boat"]: s for s in report["segments"]}
        self.assertEqual(by_boat["P21"]["occupied"], 0)
        self.assertEqual(by_boat["P22"]["occupied"], 2)  # P3 + rebooked P1
        self.assertLessEqual(by_boat["P22"]["occupied"], by_boat["P22"]["wheelchair_capacity"])

    def test_consent_rejection_keeps_the_original_ticket_and_slots(self):
        replan = self._disrupt_p21_and_board_p1()
        proposal_ref = replan["proposals"][0]["proposal_ref"]
        decision = self.dispatch("consent-change", {
            "proposal_id": proposal_ref, "approved": False, "consent_by": "passenger-P1"})
        self.assertFalse(decision["applied"])
        self.assertEqual(decision["proposal"]["status"], "rejected")
        history = self.dispatch("ticket-history", {"passenger_id": "P1"})
        self.assertEqual(len(history["tickets"]), 1)
        self.assertEqual(history["tickets"][0]["status"], "boarded")
        report = self.dispatch("capacity-report", {})
        p21 = next(s for s in report["segments"] if s["boat"] == "P21")
        self.assertEqual(p21["occupied"], 1)

    def test_replan_reuses_the_pending_proposal(self):
        replan1 = self._disrupt_p21_and_board_p1()
        replan2 = self.dispatch("replan-affected", {"now": 500, "horizon": 240})
        self.assertEqual(replan2["created_count"], 0)
        self.assertEqual(replan2["proposal_count"], 1)
        self.assertEqual(replan2["proposals"][0]["proposal_ref"],
                         replan1["proposals"][0]["proposal_ref"])

    def test_consent_is_idempotent(self):
        replan = self._disrupt_p21_and_board_p1()
        ref = replan["proposals"][0]["proposal_ref"]
        first = self.dispatch("consent-change", {"proposal_id": ref, "approved": True})
        second = self.dispatch("consent-change", {"proposal_id": ref, "approved": True})
        self.assertTrue(first["created"])
        self.assertTrue(second["already_applied"])
        self.assertEqual(first["ticket"]["ticket_ref"], second["ticket"]["ticket_ref"])
        with self.db:
            self.assertEqual(self.db.execute("SELECT count(*) FROM ticket").fetchone()[0], 4)

    def test_delay_breaking_the_connection_also_triggers_replan_from_origin(self):
        # No boarding yet: a severe W01 delay breaks W01/P21; the passenger
        # is still at West and is re-planned from the origin dock.
        self.load_day(accessible_extra=0, caps=CAPS)
        issued = self.issue({"now": 420, "passengers": [
            {"passenger_id": "D1", "origin": "West", "destination": "Reef"}]})
        self.assertEqual(issued["tickets"][0]["key"], "W01/P21")
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "departure_delay": 60, "arrival_delay": 60, "received": 420}]})
        replan = self.dispatch("replan-affected", {"now": 420, "horizon": 300})
        self.assertEqual(replan["affected"], 1)
        proposal = replan["proposals"][0]
        self.assertEqual(proposal["passenger_id"], "D1")
        self.assertEqual(proposal["current_dock"], "West")
        self.assertIn(proposal["key"], {"W01/P22", "W19"})


class ConcurrencyTests(PersistedCase):
    def build_app(self, replay_actions=None):
        app = Application(self.path, workflow.configure, workflow.ACTIONS,
                           replay_actions=replay_actions)
        app.dispatch("create-schedule", {"label": "race-day"})
        app.dispatch("upload-schedule", {"release": 1, "sailings": [
            sailing("W01", "West", "Pier", 430, 460, "Coastal"),
            sailing("P21", "Pier", "Reef", 490, 520, "Harbor"),
        ]})
        app.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                           "carrier_extra": 5, "accessible_extra": 0,
                                           "dispersion": 8})
        app.dispatch("publish-schedule", {"release": 1})
        app.dispatch("set-wheelchair-capacity",
                     {"capacities": {"W01": 4, "P21": 1}})
        return app

    def test_parallel_identical_issue_reserves_once(self):
        app = self.build_app()
        payload = {"now": 420, "passengers": [
            {"passenger_id": "P1", "origin": "West", "destination": "Reef"}]}
        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(
                lambda _: app.dispatch("issue-tickets", payload)[0], range(16)))
        self.assertEqual(sum(o["created_count"] for o in outcomes), 1)
        self.assertEqual({tuple(t["ticket_ref"] for t in o["tickets"]) for o in outcomes},
                         {("T1",)})
        with app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ticket").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM ticket_leg").fetchone()[0], 2)

    def test_two_counters_respect_current_free_slots(self):
        app = self.build_app()

        def issue(index):
            payload = {"now": 420, "passengers": [
                {"passenger_id": f"Q{index}", "origin": "West", "destination": "Reef"}]}
            outcome, _ = app.dispatch("issue-tickets", payload)
            return outcome["created_count"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            created = list(pool.map(issue, range(8)))
        self.assertEqual(sum(created), 1)  # P21 has a single wheelchair slot
        with app.storage.connection() as db:
            occupied = dict(db.execute(
                """SELECT boat, SUM(wheelchair_units) FROM ticket_leg
                   WHERE status IN ('reserved','boarded') GROUP BY boat"""))
            self.assertLessEqual(occupied["P21"], 1)
            self.assertLessEqual(occupied["W01"], 4)

    def test_idempotency_key_replays_one_issuance(self):
        app = self.build_app(replay_actions={"issue-tickets"})
        payload = {"now": 420, "passengers": [
            {"passenger_id": "R1", "origin": "West", "destination": "Reef"}]}
        first, replayed_first = app.dispatch("issue-tickets", payload, "issue-key-1")
        second, replayed_second = app.dispatch("issue-tickets", payload, "issue-key-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["ticket_refs"], second["ticket_refs"])
        with app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ticket").fetchone()[0], 1)

    def test_parallel_duplicate_boarding_records_land_once(self):
        app = self.build_app()
        app.dispatch("issue-tickets", {"now": 420, "passengers": [
            {"passenger_id": "S1", "origin": "West", "destination": "Reef"}]})
        record = {"now": 470, "boardings": [
            {"record_id": "DUP-BR", "passenger_id": "S1", "boat": "W01"}]}
        with ThreadPoolExecutor(max_workers=8) as pool:
            accepted = list(pool.map(
                lambda _: app.dispatch("record-boarding", record)[0]["accepted"], range(8)))
        self.assertEqual(sum(accepted), 1)
        with app.storage.connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM boarding_record").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT status FROM ticket_leg WHERE boat='W01'").fetchone()[0],
                "boarded")


class AliasAndModuleTests(BatchDayCase):
    def test_action_aliases_all_reach_the_canonical_handlers(self):
        self.load_day()
        self.assertIs(workflow.ACTIONS["plan-batch"], batch.plan_batch)
        self.assertIs(workflow.ACTIONS["arrange-batch"], batch.plan_batch)
        self.assertIs(workflow.ACTIONS["allocate"], batch.plan_batch)
        self.assertIs(workflow.ACTIONS["issue"], batch.issue_tickets)
        self.assertIs(workflow.ACTIONS["book-tickets"], batch.issue_tickets)
        self.assertIs(workflow.ACTIONS["boarding"], batch.record_boarding)
        self.assertIs(workflow.ACTIONS["tickets"], batch.ticket_history)
        self.assertIs(workflow.ACTIONS["replan"], batch.replan_affected)
        self.assertIs(workflow.ACTIONS["change-ticket"], batch.consent_change)
        self.assertIs(workflow.ACTIONS["set-capacity"], batch.set_capacity)
        self.assertIs(workflow.ACTIONS["capacity-report"], batch.capacity_report)

    def test_domain_alias_modules_expose_the_batch_api(self):
        self.assertIs(wheelchair.plan_batch, batch.plan_batch)
        self.assertIs(wheelchair.ingest_boardings, batch.record_boarding)
        self.assertIs(tickets_mod.issue_tickets, batch.issue_tickets)
        self.assertIs(booking.arrange_batch, batch.plan_batch)
        self.assertIs(allocation.allocate, batch.plan_batch)
        self.assertTrue(callable(batch.consent_change))
        self.assertTrue(callable(batch.replan_affected))

    def test_alias_action_drives_the_full_flow(self):
        self.load_day()
        plan = self.dispatch("arrange-batch", BATCH4)
        self.assertEqual(plan["served"], 3)
        issued = self.dispatch("book-batch", BATCH4)
        self.assertEqual(issued["created_count"], 3)
        self.dispatch("ingest-boardings", {"boardings": [
            {"record_id": "A1", "passenger_id": "P2", "boat": "W19"}]})
        history = self.dispatch("ticket-list", {"passenger_id": "P2"})
        self.assertEqual(history["tickets"][0]["status"], "boarded")


class HttpBatchApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "batch-api.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS)
        self.app.dispatch("create-schedule", {"label": "http-day"})
        self.app.dispatch("upload-schedule", {"release": 1, "sailings": DAY_SAILINGS})
        self.app.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                                "carrier_extra": 5, "accessible_extra": 0,
                                                "dispersion": 8})
        self.app.dispatch("publish-schedule", {"release": 1})
        self.app.dispatch("set-wheelchair-capacity", {"capacities": CAPS})
        self.api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.api.server_close)
        worker = __import__("threading").Thread(target=self.api.serve_forever,
                                               kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.api.shutdown)

    def post(self, action, body, headers=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode("utf-8")
        hdrs = {"Content-Type": "application/json"}
        hdrs.update(headers or {})
        conn.request("POST", f"/v1/actions/{action}", raw, hdrs)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_http_batch_plan_and_idempotent_issue(self):
        status, body = self.post("plan-batch", BATCH4)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["served"], 3)
        self.assertFalse(body["replayed"])

        headers = {"Idempotency-Key": "http-batch--1"}
        first, first_body = self.post("issue-tickets", BATCH4, headers)
        second, second_body = self.post("issue-tickets", BATCH4, headers)
        self.assertEqual(first, 200)
        self.assertEqual(first_body["result"]["created_count"], 3)
        self.assertFalse(first_body["replayed"])
        self.assertEqual(second, 200)
        self.assertTrue(second_body["replayed"])
        self.assertEqual(second_body["result"]["ticket_refs"],
                         first_body["result"]["ticket_refs"])

        conn = HTTPConnection(*self.api.server_address, timeout=5)
        conn.request("GET", "/v1/actions")
        payload = json.loads(conn.getresponse().read())
        self.assertIn("plan-batch", payload["actions"])
        self.assertIn("consent-change", payload["actions"])


class BatchScenarioFixture(unittest.TestCase):
    def test_batch_demo_fixture_plays_through_every_clause(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "batch-demo.sqlite3"
        app = Application(path, workflow.configure, workflow.ACTIONS)
        steps = load_steps("fixtures/batch-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        with app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ticket").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT count(*) FROM boarding_record").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM change_proposal").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
