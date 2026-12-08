import unittest
from corrections import plan, order_id_for, ReviewRequired, current_rows

INV = {"uuid":"example","number":"1/12/2026","invoice_date":"2026-12-01","client_id":1}
ROW = {"key":"product:1","name":"Szelki","tax_symbol":"23","quantity":2,"unit_net_price":10000,"flat_rate_tax_symbol":"5.5"}

class CorrectionsTests(unittest.TestCase):
    def test_partial(self):
        rows=plan(INV,[ROW],[dict(ROW,quantity=1)])["corrective_invoice"]["services"]
        self.assertEqual([x["quantity"] for x in rows],[2,1])
    def test_full(self):
        rows=plan(INV,[ROW],[])["corrective_invoice"]["services"]
        self.assertEqual([x["quantity"] for x in rows],[2,0])
    def test_no_change(self):
        self.assertIsNone(plan(INV,[ROW],[ROW]))
    def test_refund_id(self):
        self.assertEqual(order_id_for("refunds/create",{"id":22,"order_id":11}),"11")
    def test_edit_id(self):
        self.assertEqual(order_id_for("orders/edited",{"order_edit":{"order_id":11}}),"11")
    def test_missing_id(self):
        with self.assertRaises(ReviewRequired):
            order_id_for("refunds/create",{"id":22})
    def test_cancel_nonzero(self):
        with self.assertRaises(ReviewRequired):
            current_rows({"cancelledAt":"2026-12-08","currentTotalPriceSet":{"shopMoney":{"amount":"246","currencyCode":"PLN"}}},[ROW],"5.5")
    def test_missing_client(self):
        with self.assertRaises(ReviewRequired):
            plan(dict(INV,client_id=None),[ROW],[])
