"""Unified invoice/correction planning for the replacement integration.

No network writes. Original invoices use actual Shopify sale agreements, not
estimated discounts. Both original and corrective documents share the same
durable operation journal; an ambiguous outcome is never retried automatically.
"""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
from collections import Counter
import shopify_auth
from corrections import exact_service_rows, plan, money, rounded_net_vat, shop_amount
from historical_baselines import QUERY, shop_state, service, signature, NeedsReview
from historical_preview import proposal
from historical_balances_check import amounts
from invoice_ledger import canonical, verified_uuid, LedgerConflict

CLIENT_QUERY="""query InvoiceClient($id:ID!) {
 order(id:$id) {
  id createdAt updatedAt test email paymentGatewayNames
  displayFinancialStatus cancelledAt customAttributes { key value }
  billingAddress { firstName lastName company address1 address2 city zip countryCodeV2 }
 }
}"""
# Separate query: ordinary order processing must not depend on access to fee
# details. A fee with missing/ambiguous type or tax evidence stays on review.
FEE_SCOPE_QUERY="""query ExchangeFeeScope {
 currentAppInstallation { accessScopes { handle } }
}"""
FEE_QUERY="""query ExchangeShippingFee($id:ID!) {
 order(id:$id) { id updatedAt agreements(first:30) {
   pageInfo { hasNextPage }
   nodes { id sales(first:50) {
     pageInfo { hasNextPage }
     nodes { id lineType ... on FeeSale { fee { __typename id
       ... on ReturnShippingFee {
         amountSet { shopMoney { amount currencyCode } }
         finalizedTaxAmountSet { shopMoney { amount currencyCode } }
       }
     } } }
   } }
 } }
}"""
ZONE=ZoneInfo("Europe/Warsaw")

class FeeScopeReadFailed(RuntimeError):
    pass

class FeeDetailsReadFailed(RuntimeError):
    pass

def require(ok,reason):
    if not ok:
        raise NeedsReview(reason)

def dt(value):
    return datetime.fromisoformat(value.replace("Z","+00:00"))

def total(rows):
    return tuple(sum(r[k] for r in rows) for k in ("gross_price","net_price","tax_price"))

def exact_invoice_lines(shop_rows, grouped_address_keys=(), *, preserve_totals=False):
    """Split only when every individual unit has ordinary exact VAT arithmetic.
    Give units stable, distinct fiscal names and keys so correction replay can
    identify them unambiguously, even when their prices are identical.
    """
    rows=[]
    expanded=[]
    for r in shop_rows:
        rate=Decimal(r["tax_symbol"])/100
        pieces=exact_service_rows(r["key"],r["name"],r["quantity"],r["gross_price"],
                                  r["tax_price"],rate,"5.5",preserve_totals=preserve_totals)
        # Sandbox verified this exact grouped row and the return of one unit.
        if (r["key"] in grouped_address_keys and
                (r["quantity"],r["gross_price"],r["tax_price"],r["tax_symbol"])==(2,7998,1496,"23")):
            pieces=[dict(pieces[0],key=r["key"],quantity=2,net_price=6502,
                         tax_price=1496,gross_price=7998)]
        if len(pieces)>1:
            for i,piece in enumerate(pieces,1):
                require(piece["quantity"]==1 and
                        (preserve_totals or rounded_net_vat(piece["net_price"],rate)==piece["tax_price"]),
                        "split_unit_vat_requires_review")
                piece["name"]=r["name"]+" (szt. "+str(i)+")"
                require(len(piece["name"])<=255,"split_line_name_requires_review")
        for piece in pieces:
            rows.append(piece)
            expanded.append({k:piece[k] for k in ("key","name","quantity","gross_price","tax_price","tax_symbol")})
    canonical(rows)
    require(len({signature(r) for r in rows})==len(rows),"indistinguishable_invoice_lines")
    require(sum(r["gross_price"] for r in shop_rows)==sum(r["gross_price"] for r in rows) and
            sum(r["tax_price"] for r in shop_rows)==sum(r["tax_price"] for r in rows) and
            sum(r["quantity"] for r in shop_rows)==sum(r["quantity"] for r in rows),"split_totals_mismatch")
    return sorted(rows,key=lambda r:r["key"]),sorted(expanded,key=lambda r:r["key"])

def set_explicit_totals(services):
    for row in services:
        rate=Decimal(row["tax_symbol"])/100
        if row["quantity"] and rounded_net_vat(row["net_price"],rate)!=row["tax_price"]:
            row["user_calculated"]=True

def original_plan(order,client,series="A",*,preserve_totals=False):
    require(order["id"]==client["id"] and order["updatedAt"]==client["updatedAt"],"order_changed_during_read")
    require(not client["test"] and not order["cancelledAt"] and not client["cancelledAt"],"test_or_cancelled")
    require(len(order["agreements"]["nodes"])==1 and order["agreements"]["nodes"][0]["reason"]=="ORDER","original_already_edited")
    require(order["displayFinancialStatus"]==client["displayFinancialStatus"],"payment_changed_during_read")
    shop_rows,sales=shop_state(order)
    candidates={r["key"] for r in shop_rows if
                r["key"].startswith("product:") and r["name"].strip().casefold()=="adresówka dla psa"}
    rows,expanded=exact_invoice_lines(shop_rows,candidates,preserve_totals=preserve_totals)
    grouped_address_keys=sorted(r["key"] for r in rows if r["key"] in candidates and
                                (r["quantity"],r["gross_price"],r["tax_price"],r["tax_symbol"])==(2,7998,1496,"23"))
    require(bool(rows) and total(rows)[0]>0,"empty_original")
    paid=money(shop_amount(order["netPaymentSet"]))
    status=order["displayFinancialStatus"]
    require(status in ("PAID","PENDING","AUTHORIZED","PARTIALLY_PAID"),"unsupported_payment_status")
    require(0<=paid<=total(rows)[0],"payment_amount")
    require((status!="PAID" or paid==total(rows)[0]) and
            (status not in ("PENDING","AUTHORIZED") or paid==0) and
            (status!="PARTIALLY_PAID" or 0<paid<total(rows)[0]),"payment_status_amount")
    require(bool(client["paymentGatewayNames"]) and all("payu" in x.casefold() for x in client["paymentGatewayNames"]),"unsupported_payment_gateway")
    a=client.get("billingAddress") or {}
    require(a.get("countryCodeV2")=="PL" and all(a.get(k) for k in ("address1","city","zip")),"incomplete_or_foreign_address")
    name=" ".join(filter(None,[a.get("firstName"),a.get("lastName")]))
    company=(a.get("company") or "").strip()
    require(bool(name or company),"missing_client_name")
    attrs=client.get("customAttributes") or []
    nipkeys={"nip","tax_id","taxid","vat_id","vatid","vat_number"}
    def digits(s):
        return "".join(c for c in s if c.isdigit())
    values={digits(str(x["value"])) for x in attrs if x["key"].strip().casefold() in nipkeys and str(x.get("value") or "").strip()}
    if company and len(digits(company))==10:
        values.add(digits(company))
    require(len(values)<=1,"conflicting_tax_ids")
    nip=next(iter(values),"")
    if nip:
        require(len(nip)==10 and sum(int(x)*int(w) for x,w in zip(nip,"657234567"))%11==int(nip[-1]),"invalid_nip")
    require(not company or bool(nip),"company_without_verified_nip")
    day=dt(client["createdAt"]).astimezone(ZONE).date().isoformat()
    issue=datetime.now(ZONE).date().isoformat()
    require(day<=issue,"future_sale_date")
    payload={"invoice":{
        "kind":"vat","sale_type":"merchandise","series":series,"status":"issued",
        "sale_date":day,"invoice_date":issue,"payment_date":day,
        "payment_method":"payu","currency":"PLN","external_id":order["id"].rsplit("/",1)[-1],
        "client_first_name":a.get("firstName") or "","client_last_name":a.get("lastName") or "",
        "client_company_name":company or name,"client_street":" ".join(filter(None,[a.get("address1"),a.get("address2")])),
        "client_city":a["city"],"client_post_code":a["zip"],"client_country":"PL",
        "client_business_activity_kind":"other_business" if nip else "private_person",
        "services":[dict({k:v for k,v in r.items() if k!="key"},
                         **({"unit_gross_price":3999} if r["key"] in grouped_address_keys else {}))
                    for r in rows]},"send_to_ksef":False}
    if preserve_totals:
        set_explicit_totals(payload["invoice"]["services"])
    if nip:
        payload["invoice"]["client_tax_code"]=nip
    if paid:
        payload["invoice"]["paid_price"]=paid
    if client.get("email"):
        payload["invoice"]["client_email"]=client["email"]
    return payload,{"invoice_rows":rows,"shopify_rows":expanded,"split_mode":True,"grouped_address_keys":grouped_address_keys,
                    "original_preserve_totals":preserve_totals,"sale_ids":sales,
                    "shopify_updated_at":order["updatedAt"],"indexed_correction_uuids":[]}

def read_order(oid):
    require(str(oid).isdecimal(),"invalid_order_id")
    gid="gid://shopify/Order/"+str(oid)
    order=shopify_auth.graphql(QUERY,{"id":gid})["order"]
    client=shopify_auth.graphql(CLIENT_QUERY,{"id":gid})["order"]
    require(bool(order and client) and order["id"]==client["id"]==gid,"order_unavailable")
    fees=[sale for a in order["agreements"]["nodes"] for sale in a["sales"]["nodes"]
          if sale["lineType"]=="FEE"]
    if fees:
        # Owner confirmed on 2026-12-16: an additional fee on an actual
        # product exchange is solely the courier charge for re-shipment.
        # Avoid access expansion: use existing Sale data if read_returns is
        # not granted; do not infer missing permissions from transient errors.
        try:
            installation=shopify_auth.graphql(FEE_SCOPE_QUERY)["currentAppInstallation"]
        except (RuntimeError,KeyError) as exc:
            raise FeeScopeReadFailed("shopify_fee_scope_read_failed") from exc
        scopes={x["handle"] for x in installation["accessScopes"]}
        if "read_returns" not in scopes:
            for sale in fees:
                sale["confirmed_exchange_shipping_policy"]=True
        else:
            try:
                detail=shopify_auth.graphql(FEE_QUERY,{"id":gid})["order"]
            except (RuntimeError,KeyError) as exc:
                raise FeeDetailsReadFailed("shopify_fee_details_read_failed") from exc
            require(bool(detail) and detail["id"]==gid and detail["updatedAt"]==order["updatedAt"]==client["updatedAt"],
                    "order_changed_during_read")
            conn=detail["agreements"]
            require(not conn["pageInfo"]["hasNextPage"] and
                    all(not a["sales"]["pageInfo"]["hasNextPage"] for a in conn["nodes"]),"fee_pagination")
            raw=[sale for a in conn["nodes"] for sale in a["sales"]["nodes"] if sale["lineType"]=="FEE"]
            by_id={s["id"]:s.get("fee") for s in raw}
            require(len(raw)==len(by_id)==len(fees) and set(by_id)=={s["id"] for s in fees},"fee_sales_changed")
            for sale in fees:
                sale["fee"]=by_id[sale["id"]]
    return order,client

def correction_plan(record,original,order,*,round_shipping_gross=False,preserve_totals=False):
    target,sales=shop_state(order)
    legacy_keys={r["key"] for r in record["shopify_rows"] if
                 r["key"].startswith("shipping:exchange:") and not r["key"].startswith("shipping:exchange:sale:")}
    if legacy_keys:
        aliases={}
        for agreement in order["agreements"]["nodes"]:
            for sale in agreement["sales"]["nodes"]:
                fee=sale.get("fee") or {}
                if sale["lineType"]=="FEE" and fee.get("id"):
                    aliases["shipping:exchange:sale:"+sale["id"].rsplit("/",1)[-1]]="shipping:exchange:"+fee["id"].rsplit("/",1)[-1]
        require(legacy_keys.issubset(aliases.values()),"legacy_exchange_fee_mapping_review")
        for r in target:
            if aliases.get(r["key"]) in legacy_keys:
                r["key"]=aliases[r["key"]]
    if record.get("split_mode"):
        # Old records carry no grouped keys. Once a grouped line has changed,
        # later additions use the ordinary split representation.
        grouped=set(record.get("grouped_address_keys",()))
        active_grouped={r["key"] for r in record["invoice_rows"] if
                        r["key"] in grouped and r["quantity"]==2}
        _,target=exact_invoice_lines(target,active_grouped,preserve_totals=record.get("original_preserve_totals",False))
    require(not order["cancelledAt"] or not target,"cancelled_nonzero_balance")
    result=proposal(record,target,sales,round_shipping_gross=round_shipping_gross,preserve_totals=preserve_totals)
    if result["category"]=="no_change":
        return None,record
    merged={r["key"]:r for r in record["invoice_rows"]}
    for r in result["before"]:
        merged.pop(r["key"])
    for r in result["after"]:
        merged[r["key"]]=r
    after=sorted(merged.values(),key=lambda x:x["key"])
    canonical(after)
    require(len({signature(r) for r in after})==len(after),"indistinguishable_invoice_lines")
    require(all(r.get("flat_rate_tax_symbol")=="5.5" for r in after),"flat_rate")
    payload=plan(original,record["invoice_rows"],after)
    if not payload:
        require((round_shipping_gross or preserve_totals) and after==record["invoice_rows"],"empty_correction")
        return None,record
    payload["send_to_ksef"]=False
    expected=dict(record,invoice_rows=after,shopify_rows=target,sale_ids=sales,
                  shopify_updated_at=order["updatedAt"],shipping_vat_roundings=result["shipping_vat_roundings"])
    expected.pop("correction_payment_date",None)
    expected.pop("refund_paid_date",None)
    if round_shipping_gross or preserve_totals:
        original_date=original["invoice_date"]
        document=payload["corrective_invoice"]
        document.update(corrected_invoice_uuid=verified_uuid(original["uuid"]),
                        corrected_invoice_date=original_date)
        if original.get("sale_date"):
            document["sale_date_before_correction"]=original["sale_date"]
        for row in document["services"]:
            row["group"]=int(row["group"])
        if preserve_totals:
            set_explicit_totals(document["services"])
        expected.update(corrected_invoice_date=original_date,round_shipping_gross=round_shipping_gross,
                        correction_preserve_totals=preserve_totals)
    return payload,expected

def verify_original(doc,expected,marker,require_flat_rate=True):
    require(doc.get("notes")==marker and doc.get("currency")=="PLN" and bool(doc.get("client_id")) and bool(doc.get("number")),"original_identity")
    actual=[service(s) for s in doc["services"]]
    rows=expected["invoice_rows"]
    if not require_flat_rate:
        rows=[{k:v for k,v in r.items() if k!="flat_rate_tax_symbol"} for r in rows]
    try:
        declared=amounts(doc)
    except (RuntimeError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
        raise NeedsReview("original_readback_invalid_totals") from exc
    require(Counter(map(signature,actual))==Counter(map(signature,rows)) and total(actual)==declared,"original_readback_mismatch")
    return dict(expected,invoice_uuid=verified_uuid(doc["uuid"]),invoice_number=doc["number"])

class Journal:
    """One local journal for originals and corrections. Reserve before POST.
    A reserved operation remains blocked after process failure/restart.
    Payloads with personal data are not stored; only fiscal line state.
    """
    def __init__(self,path):
        self.path=Path(path)
        require(self.path.is_absolute() and self.path.parent.is_dir() and not self.path.is_symlink(),"unsafe_journal_path")
        with self.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS documents(
             order_id TEXT PRIMARY KEY,invoice_uuid TEXT UNIQUE NOT NULL,revision INTEGER NOT NULL,record TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS operations(
             id TEXT PRIMARY KEY,order_id TEXT NOT NULL,revision INTEGER NOT NULL,
             kind TEXT NOT NULL CHECK(kind IN ('original','correction')),
             status TEXT NOT NULL CHECK(status IN ('reserved','verified')),
             target TEXT NOT NULL,remote_uuid TEXT UNIQUE,UNIQUE(order_id,revision))""")
    @contextmanager
    def tx(self):
        db=sqlite3.connect(self.path,timeout=10,isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
    def state(self,oid):
        with self.tx() as db:
            r=db.execute("SELECT revision,record FROM documents WHERE order_id=?",(str(oid),)).fetchone()
            return (r[0],json.loads(r[1])) if r else None
    def seed(self,oid,record):
        """Use only for an externally verified staged original/effective state."""
        oid=str(oid)
        canonical(record["invoice_rows"])
        uid=verified_uuid(record["invoice_uuid"])
        with self.tx() as db:
            if db.execute("SELECT 1 FROM operations WHERE order_id=? AND status='reserved'",(oid,)).fetchone():
                raise LedgerConflict("Unresolved operation")
            old=db.execute("SELECT invoice_uuid,record FROM documents WHERE order_id=?",(oid,)).fetchone()
            if old:
                if old[0]!=uid:
                    raise LedgerConflict("Different original")
                return False
            db.execute("INSERT INTO documents VALUES(?,?,0,?)",(oid,uid,json.dumps(record,sort_keys=True)))
        return True
    def reserve(self,oid,revision,kind,target):
        oid=str(oid)
        require(oid.isdecimal(),"invalid_order_id")
        canonical(target["invoice_rows"])
        with self.tx() as db:
            old=db.execute("SELECT revision FROM documents WHERE order_id=?",(oid,)).fetchone()
            if db.execute("SELECT 1 FROM operations WHERE order_id=? AND status='reserved'",(oid,)).fetchone():
                raise LedgerConflict("Unresolved operation")
            if (kind=="original" and (old or revision!=-1)) or (kind=="correction" and (not old or old[0]!=revision)):
                raise LedgerConflict("Original exists or stale revision")
            op=str(uuid.uuid4())
            db.execute("INSERT INTO operations VALUES(?,?,?,?,'reserved',?,NULL)",
                       (op,oid,revision,kind,json.dumps(target,sort_keys=True)))
            return op
    def confirm(self,op,remote_uuid,verified):
        """Caller must verify remote document and complete effective state first."""
        remote_uuid=verified_uuid(remote_uuid)
        canonical(verified["invoice_rows"])
        with self.tx() as db:
            r=db.execute("SELECT order_id,revision,kind,status,target,remote_uuid FROM operations WHERE id=?",(op,)).fetchone()
            if not r:
                raise LedgerConflict("Unknown operation")
            oid,rev,kind,status,target,prior=r
            if status=="verified":
                if prior==remote_uuid:
                    return False
                raise LedgerConflict("Different remote UUID")
            target=json.loads(target)
            for k in ("invoice_rows","shopify_rows","sale_ids","shopify_updated_at"):
                if target[k]!=verified[k]:
                    raise LedgerConflict("Verified state differs from target")
            old=db.execute("SELECT invoice_uuid,revision,record FROM documents WHERE order_id=?",(oid,)).fetchone()
            if kind=="original":
                if old or verified["invoice_uuid"]!=remote_uuid or verified["indexed_correction_uuids"]:
                    raise LedgerConflict("Original verification mismatch")
                db.execute("INSERT INTO documents VALUES(?,?,0,?)",(oid,remote_uuid,json.dumps(verified,sort_keys=True)))
            else:
                if not old or old[0]!=verified["invoice_uuid"] or old[1]!=rev or remote_uuid==old[0]:
                    raise LedgerConflict("Correction revision mismatch")
                history=set(json.loads(old[2])["indexed_correction_uuids"])
                if remote_uuid in history or set(verified["indexed_correction_uuids"])!=history|{remote_uuid}:
                    raise LedgerConflict("Correction history mismatch")
                db.execute("UPDATE documents SET revision=revision+1,record=? WHERE order_id=?",
                           (json.dumps(verified,sort_keys=True),oid))
            db.execute("UPDATE operations SET status='verified',remote_uuid=? WHERE id=?",(remote_uuid,op))
        return True

def self_test():
    import tempfile
    import unittest
    def bag(value):
        return {"shopMoney":{"amount":value,"currencyCode":"PLN"}}
    def fixture():
        sale={"id":"sale1","actionType":"ORDER","lineType":"PRODUCT","quantity":1,
              "totalAmount":bag("123.00"),"totalTaxAmount":bag("23.00"),
              "taxes":[{"taxLine":{"rate":.23},"amount":bag("23.00")}],
              "lineItem":{"id":"gid://shopify/LineItem/1","title":"TEST"}}
        order={"id":"gid://shopify/Order/123","updatedAt":"2026-12-08T10:00:00Z",
               "cancelledAt":None,"displayFinancialStatus":"PAID","currentTotalPriceSet":bag("123.00"),
               "currentTotalTaxSet":bag("23.00"),"netPaymentSet":bag("123.00"),
               "agreements":{"pageInfo":{"hasNextPage":False},"nodes":[{"reason":"ORDER","sales":{"pageInfo":{"hasNextPage":False},"nodes":[sale]}}]}}
        client={k:order[k] for k in ("id","updatedAt","cancelledAt","displayFinancialStatus")}
        client.update(test=False,createdAt=order["updatedAt"],paymentGatewayNames=["PayU"],email=None,customAttributes=[],
                      billingAddress={"firstName":"Test","lastName":"Testowy","address1":"Testowa 1","zip":"00-001","city":"Warszawa","countryCodeV2":"PL"})
        return order,client
    class Tests(unittest.TestCase):
        def setUp(self):
            self.o,self.c=fixture()
            self.p,self.r=original_plan(self.o,self.c)
        def test_amount(self):
            self.assertEqual(total(self.r["invoice_rows"]),(12300,10000,2300))
            self.assertEqual(self.p["invoice"]["paid_price"],12300)
            self.assertEqual(self.p["invoice"]["sale_date"],"2026-12-08")
            self.assertEqual(self.p["invoice"]["payment_date"],"2026-12-08")
            self.assertFalse(self.p["send_to_ksef"])
        def test_exact_split_two_units(self):
            sale=self.o["agreements"]["nodes"][0]["sales"]["nodes"][0]
            sale.update(quantity=2,totalAmount=bag("79.98"),totalTaxAmount=bag("14.96"),
                        taxes=[{"taxLine":{"rate":.23},"amount":bag("14.96")}])
            self.o.update(currentTotalPriceSet=bag("79.98"),currentTotalTaxSet=bag("14.96"),netPaymentSet=bag("79.98"))
            sale["lineItem"]["title"]="Adresówka dla psa"
            grouped_payload,grouped_record=original_plan(self.o,self.c)
            self.assertEqual(total(grouped_record["invoice_rows"]),(7998,6502,1496))
            self.assertEqual(len(grouped_payload["invoice"]["services"]),1)
            self.assertEqual(grouped_payload["invoice"]["services"][0]["unit_gross_price"],3999)
            self.assertIsNone(correction_plan(grouped_record,{},self.o)[0])
            split_rows,split_shop=exact_invoice_lines(shop_state(self.o)[0])
            r=dict(grouped_record,invoice_rows=split_rows,shopify_rows=split_shop)
            del r["grouped_address_keys"]
            self.assertEqual(total(r["invoice_rows"]),(7998,6502,1496))
            self.assertEqual([x["gross_price"] for x in r["invoice_rows"]],[3999,3999])
            self.assertEqual([x["tax_price"] for x in r["invoice_rows"]],[748,748])
            self.assertEqual(len({signature(x) for x in r["invoice_rows"]}),2)
            self.assertIsNone(correction_plan(r,{},self.o)[0])
            # Return one of the two items; the resulting invoice state is one exact unit.
            import copy
            returned=copy.deepcopy(sale)
            returned.update(id="sale2",actionType="RETURN",quantity=-1,totalAmount=bag("-39.99"),
                            totalTaxAmount=bag("-7.48"),taxes=[{"taxLine":{"rate":.23},"amount":bag("-7.48")}])
            self.o["agreements"]["nodes"].append({"reason":"RETURN","sales":{"pageInfo":{"hasNextPage":False},"nodes":[returned]}})
            self.o.update(currentTotalPriceSet=bag("39.99"),currentTotalTaxSet=bag("7.48"),netPaymentSet=bag("39.99"))
            original={"uuid":str(uuid.uuid4()),"number":"1/TEST","invoice_date":"2026-12-08","client_id":42}
            grouped_body,grouped_target=correction_plan(grouped_record,original,self.o)
            self.assertEqual(total(grouped_target["invoice_rows"]),(3999,3251,748))
            self.assertEqual([row["quantity"] for row in grouped_body["corrective_invoice"]["services"]],[2,1])
            body,target=correction_plan(r,original,self.o)
            self.assertTrue(body)
            self.assertEqual(total(target["invoice_rows"]),(3999,3251,748))
            self.assertEqual(target["invoice_rows"][0]["quantity"],1)
            from historical_baselines import replay_one
            services=body["corrective_invoice"]["services"]
            replayed=replay_one(r["invoice_rows"],{"services":services,"gross_price":-3999,"net_price":-3251,"tax_price":-748})
            self.assertEqual(Counter(map(signature,replayed)),Counter(map(signature,target["invoice_rows"])))
        def test_exact_vat_can_keep_two_harnesses_in_one_line(self):
            sale=self.o["agreements"]["nodes"][0]["sales"]["nodes"][0]
            sale.update(quantity=2,totalAmount=bag("199.98"),totalTaxAmount=bag("37.40"),
                        taxes=[{"taxLine":{"rate":.23},"amount":bag("37.40")}])
            self.o.update(currentTotalPriceSet=bag("199.98"),currentTotalTaxSet=bag("37.40"),netPaymentSet=bag("199.98"))
            body,record=original_plan(self.o,self.c,preserve_totals=True)
            self.assertEqual(total(record["invoice_rows"]),(19998,16258,3740))
            [row]=body["invoice"]["services"]
            self.assertTrue(row["user_calculated"])
            self.assertEqual((row["quantity"],row["unit_net_price"]),(2,8129))
            self.assertIsNone(correction_plan(record,{},self.o,preserve_totals=True)[0])
        def test_unsafe_split_vat_blocked(self):
            row={"key":"product:1","name":"TEST","quantity":2,"gross_price":7998,"tax_price":1494,"tax_symbol":"23"}
            with self.assertRaisesRegex(NeedsReview,"split_unit_vat_requires_review"):
                exact_invoice_lines([row])
        def test_changed_order(self):
            self.c["updatedAt"]="2026-12-08T10:01:00Z"
            with self.assertRaises(NeedsReview):
                original_plan(self.o,self.c)
        def test_valid_nip(self):
            self.c["billingAddress"]["company"]="TEST FIRMA"
            self.c["customAttributes"]=[{"key":"NIP","value":"1234563218"}]
            p,_=original_plan(self.o,self.c)
            self.assertEqual(p["invoice"]["client_tax_code"],"1234563218")
        def test_invalid_payment(self):
            self.o["netPaymentSet"]=bag("100.00")
            with self.assertRaises(NeedsReview):
                original_plan(self.o,self.c)
        def test_test_order(self):
            self.c["test"]=True
            with self.assertRaises(NeedsReview):
                original_plan(self.o,self.c)
        def test_original_reservation_restart_and_correction(self):
            with tempfile.TemporaryDirectory() as d:
                path=str(Path(d)/"test.sqlite")
                j=Journal(path)
                op=j.reserve("123",-1,"original",self.r)
                with self.assertRaises(LedgerConflict):
                    Journal(path).reserve("123",-1,"original",self.r)
                uid=str(uuid.uuid4())
                record=dict(self.r,invoice_uuid=uid,invoice_number="1/TEST")
                j.confirm(op,uid,record)
                self.assertEqual(j.state("123")[0],0)
                with self.assertRaises(LedgerConflict):
                    j.reserve("123",-1,"original",self.r)
                target=dict(record,invoice_rows=[],shopify_rows=[],sale_ids=["sale1","sale2"])
                op2=j.reserve("123",0,"correction",target)
                cid=str(uuid.uuid4())
                j.confirm(op2,cid,dict(target,indexed_correction_uuids=[cid]))
                self.assertEqual(j.state("123")[0],1)
        def test_readback_success(self):
            doc={"uuid":str(uuid.uuid4()),"number":"1/TEST","client_id":42,"currency":"PLN",
                 "notes":"marker","services":self.r["invoice_rows"],"gross_price":12300,"net_price":10000,"tax_price":2300}
            self.assertEqual(verify_original(doc,self.r,"marker")["invoice_uuid"],doc["uuid"])
        def test_readback_consistent_but_wrong_total(self):
            doc={"uuid":str(uuid.uuid4()),"number":"1/TEST","client_id":42,"currency":"PLN",
                 "notes":"marker","services":self.r["invoice_rows"],"gross_price":12301,"net_price":10001,"tax_price":2300}
            with self.assertRaisesRegex(NeedsReview,"original_readback_mismatch"):
                verify_original(doc,self.r,"marker")
        def test_readback_mismatch(self):
            doc={"uuid":str(uuid.uuid4()),"number":"1/TEST","client_id":42,"currency":"PLN",
                 "notes":"marker","services":self.r["invoice_rows"],"gross_price":12301,"net_price":10000,"tax_price":2300}
            with self.assertRaises(NeedsReview):
                verify_original(doc,self.r,"marker")
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests))
    if not result.wasSuccessful():
        raise SystemExit(1)

if __name__=="__main__":
    import sys
    if sys.argv[1:]!=["--self-test"]:
        raise SystemExit("Use --self-test. This module cannot issue documents.")
    self_test()

