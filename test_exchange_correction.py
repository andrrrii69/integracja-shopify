"""Offline regression for an exchange with courier surcharge; no customer data."""
import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
import historical_baselines as baselines
import unified_documents as documents
import unified_worker as worker

def bag(value):
    return {"shopMoney":{"amount":value,"currencyCode":"PLN"}}

def product(i, line, action, gross, tax, name, rate=.23):
    return {"id":f"sale{i}","actionType":action,"lineType":"PRODUCT",
            "quantity":1 if action=="ORDER" else -1,"totalAmount":bag(gross),
            "totalTaxAmount":bag(tax),"taxes":[{"taxLine":{"rate":rate},"amount":bag(tax)}],
            "lineItem":{"id":f"gid://shopify/LineItem/{line}","title":name}}

def agreement(i, reason, date, sales):
    return {"id":f"agreement{i}","reason":reason,"happenedAt":date,
            "sales":{"pageInfo":{"hasNextPage":False},"nodes":sales}}

def fixture():
    initial=[product(1,1,"ORDER","59.99","11.22","Obroża A"),
             product(2,2,"ORDER","59.99","11.22","Obroża B"),
             {"id":"sale3","actionType":"ORDER","lineType":"SHIPPING","quantity":None,
              "totalAmount":bag("14.99"),"totalTaxAmount":bag("2.80"),
              "taxes":[{"taxLine":{"rate":.23},"amount":bag("2.80")}],
              "shippingLine":{"id":"gid://shopify/ShippingLine/1","title":"InPost"}}]
    o={"id":"gid://shopify/Order/123","cancelledAt":None,"displayFinancialStatus":"PAID",
       "updatedAt":"2026-12-10T21:36:37Z","currentTotalPriceSet":bag("134.97"),
       "currentTotalTaxSet":bag("25.24"),"netPaymentSet":bag("134.97"),
       "agreements":{"pageInfo":{"hasNextPage":False},
                     "nodes":[agreement(1,"ORDER","2026-12-10T21:36:35Z",initial)]}}
    client={k:o[k] for k in ("id","updatedAt","cancelledAt","displayFinancialStatus")}
    client.update(test=False,createdAt=o["updatedAt"],paymentGatewayNames=["PayU"],email="test@example.invalid",
                  customAttributes=[],billingAddress={"firstName":"Test","lastName":"Test",
                  "address1":"Test 1","zip":"00-001","city":"Warszawa","countryCodeV2":"PL"})
    _,record=documents.original_plan(o,client,preserve_totals=True)
    original={"uuid":str(uuid4()),"number":"1/TEST","invoice_date":"2026-12-10","sale_date":"2026-12-10",
              "client_id":42,"status":"paid","paid_date":"2026-12-10","gross_price":13497,
              "paid_price":13497,"left_to_pay":0,"currency":"PLN","client_email":client["email"]}
    record.update(invoice_uuid=original["uuid"],invoice_number=original["number"])
    o=copy.deepcopy(o)
    fee={"id":"gid://shopify/Sale/6","actionType":"ORDER","lineType":"FEE","quantity":None,
         "totalAmount":bag("12.99"),"totalTaxAmount":bag("0.00"),"taxes":[],
         "fee":{"__typename":"ReturnShippingFee","id":"gid://shopify/Fee/1",
                "amountSet":bag("12.99"),"finalizedTaxAmountSet":bag("0.00")}}
    o["agreements"]["nodes"].append(agreement(2,"RETURN","2026-12-16T19:38:40Z",
            [product(4,1,"RETURN","-59.99","-11.22","Obroża A"),
             product(5,3,"ORDER","63.99","11.97","Obroża A"),fee]))
    o.update(updatedAt="2026-12-16T19:55:07Z",currentTotalPriceSet=bag("151.96"),
             netPaymentSet=bag("151.96"),currentTotalTaxSet=bag("25.99"))
    client["updatedAt"]=o["updatedAt"]
    return o,client,record,original

def tx(amount, when):
    return {"kind":"SALE","status":"SUCCESS","gateway":"PayU GPO — BLIK",
            "processedAt":when,"amountSet":bag(amount)}

class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.o,self.c,self.record,self.original=fixture()
        self.transactions=[tx("134.97","2026-12-10T21:35:59Z"),tx("16.99","2026-12-16T19:40:44Z")]
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.j=documents.Journal(str(Path(self.tmp.name)/"j.sqlite"))
        self.e=worker.Effects(self.j)
        self.uid=str(uuid4())

    def test_exact_correction(self):
        body,target=documents.correction_plan(self.record,self.original,self.o,preserve_totals=True)
        self.assertEqual(documents.total(self.record["invoice_rows"]),(13497,10973,2524))
        self.assertEqual(documents.total(target["invoice_rows"]),(15196,12354,2842))
        fee=[r for r in target["invoice_rows"] if r["key"]=="shipping:exchange:sale:6"][0]
        self.assertEqual((fee["gross_price"],fee["net_price"],fee["tax_price"],fee["tax_symbol"]),(1299,1056,243,"23"))
        self.assertEqual(tuple(a-b for a,b in zip(documents.total(target["invoice_rows"]),documents.total(self.record["invoice_rows"]))),(1699,1381,318))
        self.assertEqual(len(body["corrective_invoice"]["services"]),6)
        self.assertIsNone(documents.correction_plan(target,self.original,self.o,preserve_totals=True)[0])

    def test_restocking_and_untyped_fees_blocked(self):
        for kind in ("RestockingFee",None):
            o=copy.deepcopy(self.o); fee=o["agreements"]["nodes"][1]["sales"]["nodes"][2]
            fee["fee"]["__typename"]=kind
            with self.assertRaisesRegex(baselines.NeedsReview,"unsupported_sale_type"):
                baselines.shop_state(o)

    def test_mixed_tax_rates_blocked(self):
        o=copy.deepcopy(self.o); o["agreements"]["nodes"][1]["sales"]["nodes"][1]["taxes"][0]["taxLine"]["rate"]=.08
        with self.assertRaisesRegex(baselines.NeedsReview,"exchange_shipping_tax_rate"):
            baselines.shop_state(o)

    def test_raw_vat_mismatch_blocks(self):
        self.o["currentTotalTaxSet"]=bag("26.00")
        with self.assertRaisesRegex(baselines.NeedsReview,"shop_total_mismatch"):
            baselines.shop_state(self.o)

    def test_fee_mismatch_blocks(self):
        self.o["agreements"]["nodes"][1]["sales"]["nodes"][2]["fee"]["amountSet"]=bag("12.98")
        with self.assertRaisesRegex(baselines.NeedsReview,"exchange_shipping_fee_mismatch"):
            baselines.shop_state(self.o)

    def test_owner_policy_without_read_returns(self):
        o=copy.deepcopy(self.o); fee=o["agreements"]["nodes"][1]["sales"]["nodes"][2]
        del fee["fee"]; fee["confirmed_exchange_shipping_policy"]=True
        self.assertEqual(baselines.shop_state(self.o),baselines.shop_state(o))
        body,target=documents.correction_plan(self.record,self.original,o,preserve_totals=True)
        self.assertEqual(documents.total(target["invoice_rows"]),(15196,12354,2842))
        # Switching to the detailed route must not create another correction.
        self.assertIsNone(documents.correction_plan(target,self.original,self.o,preserve_totals=True)[0])

    def test_policy_requires_actual_exchange_and_one_fee(self):
        o=copy.deepcopy(self.o); fee=o["agreements"]["nodes"][1]["sales"]["nodes"][2]
        del fee["fee"]; fee["confirmed_exchange_shipping_policy"]=True
        duplicate=copy.deepcopy(fee); duplicate["id"]="gid://shopify/Sale/7"
        o["agreements"]["nodes"][1]["sales"]["nodes"].append(duplicate)
        with self.assertRaisesRegex(baselines.NeedsReview,"exchange_shipping_policy_review"):
            baselines.shop_state(o)
        o["agreements"]["nodes"][1]["sales"]["nodes"].pop()
        o["agreements"]["nodes"][1]["sales"]["nodes"].pop(1)
        with self.assertRaisesRegex(baselines.NeedsReview,"unsupported_sale_type"):
            baselines.shop_state(o)

    def test_missing_scope_does_not_query_restricted_details(self):
        raw=copy.deepcopy(self.o); del raw["agreements"]["nodes"][1]["sales"]["nodes"][2]["fee"]
        replies=[{"order":raw},{"order":self.c},{"currentAppInstallation":{"accessScopes":[{"handle":"read_orders"}]}}]
        with patch.object(documents.shopify_auth,"graphql",side_effect=replies) as api:
            o,_=documents.read_order("123")
            self.assertTrue(o["agreements"]["nodes"][1]["sales"]["nodes"][2]["confirmed_exchange_shipping_policy"])
            self.assertEqual(api.call_count,3)
            self.assertEqual(api.call_args.args[0],documents.FEE_SCOPE_QUERY)

    def test_present_scope_query_failure_is_not_policy_fallback(self):
        raw=copy.deepcopy(self.o); del raw["agreements"]["nodes"][1]["sales"]["nodes"][2]["fee"]
        replies=[{"order":raw},{"order":self.c},{"currentAppInstallation":{"accessScopes":[{"handle":"read_returns"}]}},RuntimeError("test")]
        with patch.object(documents.shopify_auth,"graphql",side_effect=replies):
            with self.assertRaises(documents.FeeDetailsReadFailed):
                documents.read_order("123")

    def test_legacy_fee_id_key_does_not_create_new_correction(self):
        _,record=documents.correction_plan(self.record,self.original,self.o,preserve_totals=True)
        for group in ("shopify_rows","invoice_rows"):
            for row in record[group]:
                if row["key"]=="shipping:exchange:sale:6":
                    row["key"]="shipping:exchange:1"
        self.assertIsNone(documents.correction_plan(record,self.original,self.o,preserve_totals=True)[0])

    def test_confirmed_dopłata(self):
        with patch.object(worker.shopify_auth,"graphql",return_value={"order":{"updatedAt":self.o["updatedAt"],"transactions":self.transactions}}):
            self.assertEqual(worker.confirmed_exchange_payment_date("123",self.o,self.original,self.record,1699),"2026-12-16")
            self.assertIsNone(worker.confirmed_exchange_payment_date("123",self.o,self.original,self.record,1700))

    def test_unconfirmed_dopłata(self):
        self.transactions[1]["status"]="PENDING"
        with patch.object(worker.shopify_auth,"graphql",return_value={"order":{"updatedAt":self.o["updatedAt"],"transactions":self.transactions}}):
            self.assertIsNone(worker.confirmed_exchange_payment_date("123",self.o,self.original,self.record,1699))

    def test_no_duplicate_paid_write(self):
        api=Mock(); day="2026-12-16"
        draft={"status":"draft","gross_price":1699,"paid_price":1699,"left_to_pay":0,"paid_date":None}
        paid=dict(draft,status="paid",paid_date=day)
        api.get.return_value=paid
        verify=Mock()
        self.assertEqual(worker.settle_exchange_payment(api,self.e,self.uid,draft,day,verify),paid)
        self.assertEqual(worker.settle_exchange_payment(api,self.e,self.uid,paid,day,verify),paid)
        api.post.assert_called_once_with("/corrective_invoices/"+self.uid+"/paid.json",{"paid_date":day})
        verify.assert_called_once_with(paid)

    def test_no_paid_write_when_balance_wrong(self):
        api=Mock()
        with self.assertRaisesRegex(worker.Hold,"exchange_prepaid_amount_unverified"):
            worker.settle_exchange_payment(api,self.e,self.uid,{"gross_price":1699,"paid_price":0,"left_to_pay":1699},"2026-12-16",Mock())
        api.post.assert_not_called()

    def test_ambiguous_paid_write_not_retried(self):
        api=Mock(); draft={"status":"draft","gross_price":1699,"paid_price":1699,"left_to_pay":0,"paid_date":None}; day="2026-12-16"
        api.post.side_effect=requests.Timeout()
        with self.assertRaises(requests.Timeout):
            worker.settle_exchange_payment(api,self.e,self.uid,draft,day,Mock())
        api.get.return_value=draft
        with self.assertRaisesRegex(worker.Hold,"exchange_payment_readback_unverified"):
            worker.settle_exchange_payment(api,self.e,self.uid,draft,day,Mock())
        api.post.assert_called_once()

    def test_already_delivered_original_not_repaid(self):
        self.j.seed("123",self.record)
        with self.j.tx() as db:
            db.execute("INSERT INTO operations VALUES(?,?,?,'original','verified',?,?)",
                       (str(uuid4()),"123",-1,'{}',self.original["uuid"]))
        self.e.mark(self.original["uuid"],"email","accepted")
        api=Mock(); api.get.return_value=self.original
        with patch.object(worker,"consumer_release",return_value=True),patch.object(worker,"correction_index",return_value=({},{})),patch.object(worker,"verify_effective",return_value=self.original),patch.object(worker,"fresh_order"),patch.object(worker,"pending_refund_matches_balance",return_value=False),patch.object(worker,"post_correction",return_value=None) as post,patch.object(worker,"deliver") as deliver:
            self.assertEqual(worker.process_order(api,self.j,self.e,"123",self.o,self.c,{}, {},None,"business"),"complete")
            post.assert_called_once()
            deliver.assert_not_called()
        api.post.assert_not_called()

    def test_end_to_end_paid_then_email_and_no_duplicate(self):
        day="2026-12-16"
        self.j.seed("123",self.record)
        api=Mock(); state={}
        def get(path):
            self.assertTrue(path.endswith(self.uid+".json"))
            return dict(state)
        def post(path,body):
            if path=="/corrective_invoices.json":
                row=body["corrective_invoice"]
                self.assertEqual(row["paid_price"],1699)
                self.assertFalse(body["send_to_ksef"])
                state.update(uuid=self.uid,number="1/KOR/TEST",corrected_invoice_number=self.original["number"],
                             corrected_invoice_date=self.original["invoice_date"],client_id=42,currency="PLN",
                             client_email=self.c["email"],status="draft",paid_date=None,paid_price=1699,left_to_pay=0,
                             gross_price=1699,net_price=1381,tax_price=318,services=row["services"],notes=row["notes"])
                return {"uuid":self.uid}
            if path.endswith("/paid.json"):
                self.assertEqual(body,{"paid_date":day})
                state.update(status="paid",paid_date=day)
                return {}
            self.assertTrue(path.endswith("/deliver_via_email.json"))
            self.assertTrue(worker.payment_confirmed(state,day))
            return {}
        api.get.side_effect=get; api.post.side_effect=post
        idx=({self.original["number"]:[(self.uid,"1/KOR/TEST",self.original["number"])]},{"1/KOR/TEST":[self.uid]})
        with patch.object(worker,"consumer_release",return_value=True),patch.object(worker,"fresh_order"),patch.object(worker,"invoice_identity",return_value={("same",)}),patch.object(worker,"order_identity",return_value={("same",)}),patch.object(worker,"correction_index",return_value=idx),patch.object(worker,"verify_effective",return_value=self.original),patch.object(worker.shopify_auth,"graphql",return_value={"order":{"updatedAt":self.o["updatedAt"],"transactions":self.transactions}}):
            worker.post_correction(api,self.j,"123",0,self.record,self.original,self.o,self.c)
            self.assertEqual(worker.resume_correction(api,self.j,self.e,"123",self.o,self.c,"business",worker.pending_correction(self.j,"123")),"waiting_reconcile")
        self.assertEqual(self.j.state("123")[0],1)
        self.assertIsNone(worker.pending_correction(self.j,"123"))
        self.assertEqual([x.args[0].rsplit("/",1)[-1] for x in api.post.call_args_list],
                         ["corrective_invoices.json","paid.json","deliver_via_email.json"])
        self.assertIsNone(documents.correction_plan(self.j.state("123")[1],self.original,self.o,preserve_totals=True)[0])

    def test_retry_only_named_order_before_write(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE unified_queue_migrations(name TEXT PRIMARY KEY, applied_at REAL)")
            db.execute("CREATE TABLE unified_event_results(order_id TEXT,status TEXT,reason TEXT,checked_at REAL)")
            db.executemany("INSERT INTO unified_event_results VALUES(?,?,?,?)",[
                (worker.EXCHANGE_RETRY_OID,"review","Hold:paid_amount_differs",1),
                (worker.EXCHANGE_RETRY_OID,"review","Hold:email_uncertain",1),
                ("123","review","Hold:paid_amount_differs",1)])
            worker.retry_exchange_review(db)
            self.assertEqual(db.execute("SELECT status FROM unified_event_results ORDER BY rowid").fetchall(),
                             [("waiting",),("review",),("review",)])
            db.execute("UPDATE unified_event_results SET status='review' WHERE rowid=1")
            worker.retry_exchange_review(db)
            self.assertEqual(db.execute("SELECT status FROM unified_event_results WHERE rowid=1").fetchone(),("review",))

if __name__=="__main__":
    with patch("requests.sessions.Session.request",side_effect=AssertionError("network forbidden")):
        unittest.main(verbosity=2)
