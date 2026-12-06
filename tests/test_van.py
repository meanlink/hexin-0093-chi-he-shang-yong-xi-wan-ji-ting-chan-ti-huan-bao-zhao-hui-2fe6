from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from domain.seed import ASK, CERT, MACHINE, PACK
from runtime.errors import BusinessError
from tests import DepotCase

SECOND = {"serial": "DW-BLUE-22", "family": "BLUEFIN", "site": "CAMPUS-W",
          "asset_tag": "BAY-WASH-07"}
SECOND_GAUGE = {"serial": SECOND["serial"], "previous": 0, "gauge_ticket": "G-221",
                "mount": "flange", "voltage": 230, "bore_mm": 34}


class VanTests(DepotCase):
    def setUp(self):
        super().setUp()
        self.call("register-machine", SECOND)
        self.call("gauge-interface", SECOND_GAUGE)

    def van_body(self, van="VAN-61", serials=("DW-BLUE-17", "DW-BLUE-22"), **changes):
        body = {"van": van, "depot": "NORTH", "fit_time": ASK["fit_time"],
                "route": [{"serial": serial, "symptom": "circulation pressure leak",
                           "old_sku": "DISCO-033"} for serial in serials]}
        return {**body, **changes}

    def plan(self, **changes):
        return self.call("plan-van", self.van_body(**changes), "operator")

    def load_van(self, van="VAN-61"):
        return self.call("load-van", {"van": van}, "operator")

    def test_plan_loads_two_preferred_packs_when_stock_allows(self):
        result = self.plan()
        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["preferred_count"], 2)
        self.assertEqual(result["worst_case_after_recall"], 0)
        self.assertEqual([(row["serial"], row["sku"], row["unit"]) for row in result["load"]], [
            ("DW-BLUE-17", "FX34-A", "UNIT-A-0001"),
            ("DW-BLUE-22", "FX34-A", "UNIT-A-0002"),
        ])
        self.assertTrue(all(row["preferred"] for row in result["load"]))
        self.assertEqual(result["stops"][0]["preferred_sku"], "FX34-A")

    def test_diverse_skus_win_when_preferred_count_ties(self):
        self.suggest()
        self.hold()
        result = self.plan()
        self.assertEqual(result["preferred_count"], 1)
        self.assertEqual(result["worst_case_after_recall"], 1)
        self.assertEqual([(row["serial"], row["sku"], row["unit"]) for row in result["load"]], [
            ("DW-BLUE-17", "FX34-A", "UNIT-A-0002"),
            ("DW-BLUE-22", "FX34-R", "UNIT-LOT-R"),
        ])

    def test_same_sku_pair_needs_two_physical_units(self):
        self.suggest()
        self.hold()
        result = self.plan(serials=("DW-BLUE-17",))
        self.assertEqual([(row["sku"], row["unit"]) for row in result["load"]],
                         [("FX34-A", "UNIT-A-0002")])

    def test_load_reserves_the_planned_serials(self):
        planned = self.plan()
        loaded = self.load_van()
        self.assertEqual(loaded["state"], "loaded")
        self.assertEqual(loaded["preferred_count"], 2)
        self.assertEqual(loaded["worst_case_after_recall"], 0)
        tickets = {row["ticket"]: row for row in loaded["tickets"]}
        self.assertEqual(set(tickets), {"VAN-61-P1", "VAN-61-P2"})
        for row in planned["load"]:
            ticket = tickets[row["ticket"]]
            self.assertEqual((ticket["unit"], ticket["sku"], ticket["serial"], ticket["state"]),
                             (row["unit"], row["sku"], row["serial"], "held"))
        shelf = self.call("shelf-card", {"lot": "LOT-A"})
        held = {row["unit"] for row in shelf["units"] if row["stock_state"] == "held"}
        self.assertEqual(held, {"UNIT-A-0001", "UNIT-A-0002"})

    def test_occupied_unit_cancels_the_whole_van(self):
        self.suggest()
        self.hold()
        self.plan()
        self.suggest(shortlist="FIND-82")
        self.hold(ticket="PICK-05", shortlist="FIND-82", sku="FX34-R")
        self.blocks("load-van", {"van": "VAN-61"}, "unit_occupied", "operator")
        self.blocks("ticket-card", {"ticket": "VAN-61-P1"}, "unknown_ticket", "operator")
        shelf = self.call("shelf-card", {"lot": "LOT-A"})
        free = {row["unit"] for row in shelf["units"] if row["stock_state"] == "open"}
        self.assertIn("UNIT-A-0002", free)

    def test_recall_after_planning_cancels_the_whole_van(self):
        self.plan()
        self.call("recall-pack", {"sku": PACK["sku"], "bulletin": "BAR-91", "reason": "seal split"})
        self.blocks("load-van", {"van": "VAN-61"}, "terminal_recall", "operator")
        shelf = self.call("shelf-card", {"lot": "LOT-A"})
        self.assertTrue(all(row["stock_state"] == "open" for row in shelf["units"]))

    def test_quarantine_of_planned_lot_cancels_the_whole_van(self):
        self.suggest()
        self.hold()
        self.plan()
        self.call("dispose-lot", {"lot": "LOT-R", "previous": 2, "decision": "quarantined",
                                  "inspection": "RECHECK-77"})
        self.blocks("load-van", {"van": "VAN-61"}, "unit_unavailable", "operator")

    def test_load_retry_by_van_manifest_does_not_hold_twice(self):
        self.plan()
        first = self.load_van()
        self.assertEqual(first, self.load_van())
        shelf = self.call("shelf-card", {"lot": "LOT-A"})
        held = [row["unit"] for row in shelf["units"] if row["stock_state"] == "held"]
        self.assertEqual(held, ["UNIT-A-0001", "UNIT-A-0002"])
        rejected = self.suggest(shortlist="FIND-82")
        blocked = {row["sku"]: row["reasons"] for row in rejected["excluded"]}
        self.assertIn("no_approved_stock", blocked["FX34-A"])

    def test_plan_retry_is_idempotent_but_reuse_with_other_route_conflicts(self):
        self.assertEqual(self.plan(), self.plan())
        self.blocks("plan-van", self.van_body(serials=("DW-BLUE-17",)), "van_reuse", "operator")

    def test_stale_machine_reading_cancels_load(self):
        self.plan()
        self.call("gauge-interface", {**SECOND_GAUGE, "previous": 1, "gauge_ticket": "G-222"})
        self.blocks("load-van", {"van": "VAN-61"}, "stale_measurement", "operator")

    def test_catalogue_change_cancels_load(self):
        self.plan()
        self.call("ingest-bulletin", {"bulletin": "FEB-99", "rows": [
            {"kind": "name", "phrase": "pump core", "sku": PACK["sku"]},
        ]})
        self.blocks("load-van", {"van": "VAN-61"}, "stale_catalogue", "operator")

    def test_certificate_rotation_cancels_load(self):
        self.plan()
        self.call("certify-pack", {**CERT, "sku": PACK["sku"], "certificate": "CERT-88",
                                   "previous": 1})
        self.blocks("load-van", {"van": "VAN-61"}, "stale_certificate", "operator")

    def test_route_without_candidates_reports_review(self):
        result = self.plan(route=[{"serial": "DW-BLUE-17", "symptom": "shattered door hinge"}])
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["load"], [])
        self.blocks("load-van", {"van": "VAN-61"}, "unknown_van", "operator")

    def test_duplicate_stop_and_unknown_van_are_rejected(self):
        self.blocks("plan-van", self.van_body(serials=("DW-BLUE-17", "DW-BLUE-17")),
                    "duplicate_stop", "operator")
        self.blocks("load-van", {"van": "VAN-99"}, "unknown_van", "operator")

    def test_van_reference_leaves_room_for_ticket_suffixes(self):
        self.blocks("plan-van", self.van_body(van="V" * 30), "invalid_input", "operator")

    def test_viewer_cannot_prepare_a_van(self):
        self.blocks("plan-van", self.van_body(), "forbidden", "viewer")
        self.plan()
        self.blocks("load-van", {"van": "VAN-61"}, "forbidden", "viewer")

    def test_concurrent_van_loads_leave_one_van_empty_handed(self):
        self.plan()
        self.plan(van="VAN-62")

        def load(van):
            try:
                return self.call("load-van", {"van": van}, "operator")
            except BusinessError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(load, ["VAN-61", "VAN-62"]))
        codes = sorted("loaded" if isinstance(row, dict) else row for row in results)
        self.assertEqual(codes, ["loaded", "unit_occupied"])
        loser = "VAN-62" if isinstance(results[0], dict) else "VAN-61"
        self.blocks("ticket-card", {"ticket": f"{loser}-P1"}, "unknown_ticket", "operator")

    def test_van_ticket_collects_like_a_normal_pick(self):
        self.plan()
        self.load_van()
        with patch("domain.picking.time.time", return_value=ASK["fit_time"]):
            note = self.call("collect-pack", {"ticket": "VAN-61-P1",
                                              "scanned_unit": "UNIT-A-0001",
                                              "signed_slip": "COLLECT-61"}, "operator")
        self.assertEqual(note["state"], "collected")
