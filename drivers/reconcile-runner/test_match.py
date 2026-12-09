"""the matcher (run.py, MATCH section) — every check kind, both severities, tolerances, summed receipts, missing sources, determinism.
Run: python3 test_match.py"""
import copy, json, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "_common"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run import reconcile, INVOICE_3_WAY as R  # noqa: E402


def docs(**over):
    """A clean 2-line invoice that matches its order and receipts exactly."""
    d = {
        "invoice": {"header": {"invoice_id": "INV-1", "supplier_id": "SUP-1", "supplier_reference": "SUP-1/0001",
                               "purchase_order_id": "4500000001", "total": 1300.0, "status": "received"},
                    "lines": [{"line_id": "IL1", "purchase_order_line_id": "PL1", "description": "Toner",
                               "quantity": 10, "unit_price": 100.0, "amount": 1000.0},
                              {"line_id": "IL2", "purchase_order_line_id": "PL2", "description": "Chairs",
                               "quantity": 2, "unit_price": 150.0, "amount": 300.0}]},
        "order": {"header": {"purchase_order_id": "4500000001", "status": "received"},
                  "lines": [{"line_id": "PL1", "quantity": 10, "unit_price": 100.0},
                            {"line_id": "PL2", "quantity": 2, "unit_price": 150.0}]},
        "receipt": {"header": {}, "lines": [{"line_id": "PL1", "received_quantity": 6},
                                            {"line_id": "PL1", "received_quantity": 4},     # two receipts, summed
                                            {"line_id": "PL2", "received_quantity": 2}]},
        "supplier": {"header": {"supplier_id": "SUP-1", "status": "active"}, "lines": []},
    }
    for path, val in over.items():
        src, part, *rest = path.split("__")
        tgt = d[src][part]
        if len(rest) == 2:                                    # src__lines__<i>__field
            tgt[int(rest[0])][rest[1]] = val
        elif len(rest) == 1:                                  # src__header__field
            tgt[rest[0]] = val
        else:
            d[src][part] = val
    return d


def checks(res):
    return sorted({f["check"] for f in res["header"]} | {f["check"] for ln in res["lines"] for f in ln["findings"]})


class Match(unittest.TestCase):
    def test_clean_invoice_matches(self):
        r = reconcile(docs(), R)
        self.assertEqual((r["status"], r["exceptions"], r["notes"]), ("matched", 0, 0), json.dumps(r, indent=1))
        self.assertEqual(r["ruleset"], "invoice-3-way@0.1.0")

    def test_receipts_are_summed_per_line(self):
        d = docs(); d["receipt"]["lines"] = [{"line_id": "PL1", "received_quantity": 6}, {"line_id": "PL2", "received_quantity": 2}]
        r = reconcile(d, R)
        self.assertIn("quantity_over_received", checks(r))       # 10 invoiced, only 6 received now

    def test_quantity_over_received_is_exception_under_is_note(self):
        over = reconcile(docs(invoice__lines__1__quantity=3, invoice__lines__1__amount=450.0, invoice__header__total=1450.0), R)
        self.assertEqual(over["status"], "exception"); self.assertIn("quantity_over_received", checks(over))
        under = reconcile(docs(invoice__lines__1__quantity=1, invoice__lines__1__amount=150.0, invoice__header__total=1150.0), R)
        self.assertEqual(under["status"], "matched_with_notes"); self.assertEqual(checks(under), ["quantity_under_received"])

    def test_price_tolerance_pct_or_abs_whichever_larger(self):
        # 100 → tolerance max(1% = 1, 5) = 5: 105 passes, 105.01 does not
        ok = reconcile(docs(invoice__lines__0__unit_price=105.0, invoice__lines__0__amount=1050.0, invoice__header__total=1350.0), R)
        self.assertNotIn("price_above_order", checks(ok))
        bad = reconcile(docs(invoice__lines__0__unit_price=105.01, invoice__lines__0__amount=1050.1, invoice__header__total=1350.1), R)
        self.assertIn("price_above_order", checks(bad))
        f = [f for ln in bad["lines"] for f in ln["findings"] if f["check"] == "price_above_order"][0]
        self.assertEqual((f["left"], f["right"], f["tolerance"]), (105.01, 100, 5))
        # 4500 → tolerance 45 (1%): 4545 passes, 4545.01 does not
        d = docs(order__lines__0__unit_price=4500.0, invoice__lines__0__unit_price=4545.01,
                 invoice__lines__0__amount=45450.1, invoice__header__total=45750.1)
        self.assertIn("price_above_order", checks(reconcile(d, R)))

    def test_price_below_order_is_note(self):
        r = reconcile(docs(invoice__lines__0__unit_price=95.0, invoice__lines__0__amount=950.0, invoice__header__total=1250.0), R)
        self.assertEqual((r["status"], checks(r)), ("matched_with_notes", ["price_below_order"]))

    def test_missing_receipt_and_missing_order_line(self):
        d = docs(); d["receipt"]["lines"] = [{"line_id": "PL2", "received_quantity": 2}]
        r = reconcile(d, R)
        self.assertIn("goods_received", checks(r))
        self.assertNotIn("quantity_over_received", checks(r))     # skipped: the absence is reported once
        d = docs(invoice__lines__0__purchase_order_line_id="PL9")
        self.assertIn("order_line_exists", checks(reconcile(d, R)))

    def test_line_amount_and_total(self):
        self.assertIn("line_amount", checks(reconcile(docs(invoice__lines__0__amount=1001.0, invoice__header__total=1301.0), R)))
        self.assertIn("total_equals_lines", checks(reconcile(docs(invoice__header__total=1299.0), R)))
        self.assertNotIn("total_equals_lines", checks(reconcile(docs(invoice__header__total=1300.004), R)))

    def test_header_checks(self):
        d = docs(); d["order"] = None
        r = reconcile(d, R)
        self.assertIn("order_exists", checks(r)); self.assertIn("order_line_exists", checks(r))
        self.assertIn("order_not_cancelled", checks(reconcile(docs(order__header={"status": "cancelled"}), R)))
        self.assertIn("supplier_active", checks(reconcile(docs(supplier__header={"status": "blocked"}), R)))
        self.assertIn("not_duplicate", checks(reconcile(docs(), R, seen={("SUP-1", "SUP-1/0001")})))
        self.assertNotIn("not_duplicate", checks(reconcile(docs(), R, seen={("SUP-1", "SUP-1/0002")})))

    def test_missing_values_skip_not_fail(self):
        r = reconcile(docs(invoice__lines__0__unit_price=None), R)
        self.assertNotIn("price_above_order", checks(r)); self.assertNotIn("price_below_order", checks(r))

    def test_deterministic_and_inputs_untouched(self):
        d = docs(invoice__lines__1__quantity=3); before = copy.deepcopy(d)
        self.assertEqual(json.dumps(reconcile(d, R), sort_keys=True), json.dumps(reconcile(d, R), sort_keys=True))
        self.assertEqual(d, before)

    def test_bad_ruleset_is_refused(self):
        bad = dict(R, line_checks=[{"id": "x", "kind": "nope"}])
        with self.assertRaises(ValueError):
            reconcile(docs(), bad)
        bad = dict(R, line_checks=[{"id": "x", "kind": "present", "source": "order", "severity": "urgent"}])
        d = docs(invoice__lines__0__purchase_order_line_id="PL9")
        with self.assertRaises(ValueError):
            reconcile(d, bad)

    def test_two_way_ruleset_works_too(self):
        two = {"name": "bank-2-way", "version": "0.1.0", "primary": "bank", "join": {"bank": "ref", "ledger": "ref"},
               "line_checks": [{"id": "in_ledger", "kind": "present", "source": "ledger", "severity": "exception"},
                               {"id": "amount", "kind": "compare", "left": "bank.amount", "op": "==", "right": "ledger.amount",
                                "severity": "exception"}]}
        d = {"bank": {"header": {}, "lines": [{"ref": "A", "amount": 10}, {"ref": "B", "amount": 5}]},
             "ledger": {"header": {}, "lines": [{"ref": "A", "amount": 10}, {"ref": "B", "amount": 6}]}}
        r = reconcile(d, two)
        self.assertEqual((r["status"], checks(r)), ("exception", ["amount"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
