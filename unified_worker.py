"""Unified worker. Production transport is locked behind explicit cutover configuration.
Preview never writes remotely. All non-idempotent operations reserve durable state first.
"""
import os
import json
import sqlite3
import time
import sys
import argparse
import hashlib
import re
from decimal import Decimal, InvalidOperation
from historical_invoice_check import identities
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter
import requests
import shopify_auth
from corrections import ReviewRequired, money, plan, shop_amount
from historical_baselines import NeedsReview, signature, replay_one
from historical_preview import shipping_vat_from_gross
from historical_balances_check import amounts
from invoice_ledger import LedgerConflict, verified_uuid
from unified_documents import Journal, read_order as fetch_order_snapshot, original_plan, correction_plan, verify_original, total, dt, ZONE
from fiscal_guard import ReadAPI, correction_index, verify_effective, FiscalReview, history_for, STATUSES
from historical_corrections_check import number
from staged_registry import load

ROOT=Path("/var/data")
QUEUE=ROOT/"corrections.sqlite3"
BASE="https://api.infakt.pl/api/v3"
class Hold(RuntimeError):
    pass
def require(ok,reason):
    if not ok:
        raise Hold(reason)

def release_scope():
    pilot=os.getenv("UNIFIED_PILOT_ORDER_ID","").strip()
    full=os.getenv("UNIFIED_FULL_RELEASE","")=="confirmed"
    require(not (pilot and full),"conflicting_release_scope")
    require(full or (pilot.isascii() and pilot.isdecimal() and len(pilot)<=25 and int(pilot)>0),"explicit_pilot_or_full_release_required")
    return None if full else pilot

def consumer_release():
    return os.getenv("UNIFIED_RELEASE_PROFILE")=="paid-consumer" and os.getenv("UNIFIED_FULL_RELEASE")=="confirmed"

NIP_KEYS={"nip","tax_id","taxid","vat_id","vatid","vat_number"}

def has_order_tax_id(client):
    attrs=client.get("customAttributes") or []
    company=(client.get("billingAddress") or {}).get("company") or ""
    return (any(str(a.get("key") or "").strip().casefold() in NIP_KEYS and
                str(a.get("value") or "").strip() for a in attrs)
            or len(re.sub(r"\D","",company))==10
            or bool(re.search(r"\b(?:NIP|VAT(?:[ _-]?ID)?)\b\s*[:=]?\s*(?:PL\s*)?\d",company,re.IGNORECASE)))

def read_order(oid):
    order,client=fetch_order_snapshot(oid)
    address=client.get("billingAddress") or {}
    if consumer_release() and address.get("company") and not has_order_tax_id(client):
        client=dict(client,billingAddress=dict(address,company=""))
    return order,client

def consumer_guard(client,doc=None):
    if not consumer_release():
        return
    require(not (client.get("billingAddress") or {}).get("company") and
            not has_order_tax_id(client) and not (doc or {}).get("client_tax_code"),
            "business_document_manual_review")

def production_key():
    # The separate production credential was verified during the pilot.
    # Do not copy it into other settings or expose it in logs.
    keyname="INFAKT_PRODUCTION_API_KEY" if consumer_release() else "INFAKT_API_KEY"
    key=os.getenv(keyname,"").strip()
    require(bool(key),"production_key_required")
    return key

def live_config():
    require(os.getenv("UNIFIED_MODE")=="live","live_not_enabled")
    require(os.getenv("CORRECTIONS_MODE")=="preview","receiver_mode")
    require(os.getenv("INFAKT_HOST")=="api.infakt.pl","production_host_required")
    require(ROOT.is_mount() and os.getenv("CORRECTIONS_DB_PATH")==str(QUEUE),"persistent_disk_required")
    require(os.getenv("UNIFIED_LEGACY_DISABLED")=="confirmed","legacy_cutover_not_confirmed")
    require(os.getenv("UNIFIED_KSEF_POLICY")=="business","ksef_policy_required")
    pilot=release_scope()
    if pilot is None:
        require(os.getenv("UNIFIED_API_VALIDATED")=="yes" or consumer_release(),"api_contract_not_validated")
    else:
        require(os.getenv("UNIFIED_PILOT_APPROVED")=="yes","pilot_not_approved")
    cut=dt(os.environ["UNIFIED_CUTOVER_AT"])
    require(cut.tzinfo is not None and cut<=datetime.now(timezone.utc),"cutover_timestamp")
    production_key()
    return cut

KSEF_NOT_REQUESTED="Dla wybranego dokumentu nie zlecono wysyłki do KSeF."
def explicit_ksef_not_requested(value):
    # Recognize the precise inFakt message, never arbitrary HTTP 422.
    if isinstance(value,str):
        return value.strip()==KSEF_NOT_REQUESTED
    if isinstance(value,list):
        return len(value)==1 and explicit_ksef_not_requested(value[0])
    if isinstance(value,dict):
        fields=[v for k,v in value.items() if k in ("error","errors","message","messages","base","detail","status_description")]
        return len(fields)==1 and explicit_ksef_not_requested(fields[0])
    return False

def decode_ksef_response(response):
    if response.status_code==200:
        return response.json()
    if response.status_code==422:
        try:
            body=response.json()
        except ValueError:
            body=response.text
        require(explicit_ksef_not_requested(body),"ksef_422_unrecognized")
        return {"status":"not_sent"}
    raise RuntimeError("KSeF GET HTTP "+str(response.status_code))

class API(ReadAPI):
    def __init__(self):
        live_config()
        super().__init__(production_key())
    def get(self,path,params=None):
        if path.startswith("/ksef2/documents/") and path.endswith("/status.json"):
            return decode_ksef_response(self.session.get(BASE+path,params=params,timeout=25,allow_redirects=False))
        return super().get(path,params)
    def post(self,path,body):
        live_config()
        # Explicit allowlist. No retries on any write, even on timeouts.
        require(path in ("/invoices.json","/corrective_invoices.json") or
            any(path.startswith(prefix) and path.endswith(suffix) for prefix,suffix in (
              ("/async/invoices/","/paid.json"),("/invoices/","/deliver_via_email.json"),
              ("/corrective_invoices/","/deliver_via_email.json"),("/corrective_invoices/","/paid.json"),("/ksef2/documents/","/send.json"))),"write_path")
        response=self.session.post(BASE+path,json=body,timeout=25,allow_redirects=False)
        require(response.status_code in (200,201,202,204),"POST_HTTP_"+str(response.status_code))
        return response.json() if response.content.strip() else {}

    def update_correction_draft_services(self,uid,services):
        live_config()
        require(uid==SHIPPING_ROUNDING_UUID,"correction_draft_write_scope")
        path="/corrective_invoices/"+verified_uuid(uid)+".json"
        # inFakt rejected explicit PIT rates on this existing draft's PUT.
        # Let the account default apply, then verify every 5.5% rate on GET
        # before this correction can settle or reach the customer.
        rows=[dict(row,group=int(row["group"])) for row in services]
        for row in rows:
            row.pop("flat_rate_tax_symbol",None)
        response=self.session.put(BASE+path,json={"corrective_invoice":{"services":rows}},
                                  timeout=25,allow_redirects=False)
        if response.status_code==422:
            raise Hold(correction_draft_rejection(response))
        require(response.status_code in (200,204),"CORRECTION_DRAFT_PUT_HTTP_"+str(response.status_code))

    def set_correction_refund_amount(self,uid,amount):
        live_config()
        require(type(amount) is int and amount<0,"invalid_correction_refund_amount")
        path="/corrective_invoices/"+verified_uuid(uid)+".json"
        response=self.session.put(BASE+path,json={"corrective_invoice":{"paid_price":amount}},
                                  timeout=25,allow_redirects=False)
        require(response.status_code in (200,204),"CORRECTION_REFUND_PUT_HTTP_"+str(response.status_code))

def correction_draft_rejection(response):
    """Report only a fixed validation code, never the API response or buyer data."""
    try:
        body=response.json()
    except ValueError:
        return "correction_draft_unreadable_validation"
    errors=body.get("errors",{}) if isinstance(body,dict) else {}
    summary=json.dumps(errors,ensure_ascii=False).casefold()
    for code,terms in (
        ("backward_correction",("backward_correction","złożonej deklaracji")),
        ("flat_rate",("flat_rate","ryczałt")),
        ("group",("group","grup")),
        ("unit_net_price",("unit_net_price","cenę jednostkową","cena jednostkowa")),
        ("status",("status","zatwierdzon","opłacon","wystawion")),
        ("date",("invoice_date","sale_date","data","daty","datę")),
        ("tax",("tax_symbol","tax_price","stawka vat")),
        ("services",("services","pozycj")),
    ):
        if any(term in summary for term in terms):
            return "correction_draft_validation_"+code
    return "correction_draft_validation_unknown"

class Effects:
    """Independent operation journal: accepted is NOT confirmed delivery.
    A reserved operation is never resubmitted. Poll only read-only status.
    """
    def __init__(self,journal):
        self.journal=journal
        with journal.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS document_effects(
                document_uuid TEXT NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL,
                PRIMARY KEY(document_uuid,kind))""")
    def status(self,uid,kind):
        with self.journal.tx() as db:
            r=db.execute("SELECT status FROM document_effects WHERE document_uuid=? AND kind=?",(uid,kind)).fetchone()
            return r[0] if r else None
    def mark(self,uid,kind,status):
        with self.journal.tx() as db:
            db.execute("INSERT INTO document_effects VALUES(?,?,?) ON CONFLICT(document_uuid,kind) DO UPDATE SET status=excluded.status",(uid,kind,status))
    def once(self,uid,kind,call):
        with self.journal.tx() as db:
            r=db.execute("SELECT status FROM document_effects WHERE document_uuid=? AND kind=?",(uid,kind)).fetchone()
            if r:
                return r[0]
            db.execute("INSERT INTO document_effects VALUES(?,?,'reserved')",(uid,kind))
        call()
        self.mark(uid,kind,"accepted")
        return "accepted"

PAY_QUERY="""query InvoicePayment($id:ID!) {
 order(id:$id) { id updatedAt transactions(first:100) {
   id kind status gateway processedAt amountSet { shopMoney { amount currencyCode } }
 } }
}"""
def payment_date(oid,order):
    p=shopify_auth.graphql(PAY_QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
    require(p and p["updatedAt"]==order["updatedAt"],"payment_changed")
    tx=p["transactions"]
    require(len(tx)<100,"transaction_limit")
    captures=[x for x in tx if x["status"]=="SUCCESS" and x["kind"] in ("SALE","CAPTURE")]
    require(bool(captures) and all(x.get("processedAt") for x in captures),"payment_date_missing")
    require(not any(x["kind"]=="REFUND" and x["status"]=="SUCCESS" for x in tx),"refund_payment_review")
    require(sum(money(shop_amount(x["amountSet"])) for x in captures)==money(shop_amount(order["netPaymentSet"])),"payment_transaction_total")
    return max(dt(x["processedAt"]) for x in captures).astimezone(ZONE).date().isoformat()

def invoice_identity(doc):
    return identities(" ".join(filter(None,[doc.get("client_first_name"),doc.get("client_last_name")])),
        doc.get("client_company_name"),doc.get("client_street"),doc.get("client_post_code"),doc.get("client_city"))

def order_identity(client):
    a=client.get("billingAddress") or {}
    return identities(" ".join(filter(None,[a.get("firstName"),a.get("lastName")])),
        a.get("company")," ".join(filter(None,[a.get("address1"),a.get("address2")])),a.get("zip"),a.get("city"))

def recipient_digest(client):
    address=(client.get("email") or "").strip()
    require(bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",address)),"missing_or_invalid_recipient")
    return hashlib.sha256(address.casefold().encode("utf-8")).hexdigest()

def verified_recipient(doc,client,bound_digest=None):
    digest=recipient_digest(client)
    stored=doc.get("client_email")
    if stored:
        require(isinstance(stored,str) and stored.strip().casefold()==client["email"].strip().casefold(),"recipient_not_verified")
    else:
        require(bound_digest is not None and digest==bound_digest,"recipient_binding_missing_or_changed")
    if bound_digest is not None:
        require(digest==bound_digest,"recipient_changed")
    return client["email"].strip()

def payment_confirmed(doc,day):
    if doc.get("status")!="paid" or doc.get("paid_date")!=day:
        return False
    try:
        g,p,left=(Decimal(str(doc.get(k))) for k in ("gross_price","paid_price","left_to_pay"))
        return all(x.is_finite() for x in (g,p,left)) and g>=0 and p==g and left==0
    except (InvalidOperation,ValueError,TypeError):
        return False

def possible_duplicate(api,row,oid,gross,client):
    marker="PSIELAPKI Shopify "+oid+" "
    if str(row.get("external_id") or "")==oid or str(row.get("notes") or "").startswith(marker):
        return True
    if row.get("gross_price")!=gross:
        return False
    detail=api.get("/invoices/"+verified_uuid(row["uuid"])+".json")
    require(detail.get("uuid")==row["uuid"] and detail.get("gross_price")==gross,"duplicate_scan_document_changed")
    if str(detail.get("external_id") or "")==oid or str(detail.get("notes") or "").startswith(marker):
        return True
    a,b=invoice_identity(detail),order_identity(client)
    # Missing identity or a matching buyer remains ambiguous. Different names
    # at the exact same address are also ambiguous (family/company aliases).
    return not a or not b or bool({x[1:] for x in a}&{x[1:] for x in b})

def deliver(api,effects,uid,kind,doc,client,order,policy,owned,oid,bound_digest=None):
    """Only newly created documents are emailed; never bulk-send history."""
    resource="invoices" if kind=="original" else "corrective_invoices"
    path="/"+resource+"/"+uid+".json"
    require(doc.get("uuid")==uid,"delivery_document_identity")
    buyer_tax=str(doc.get("client_tax_code") or "").strip()
    require(bool(buyer_tax)==bool(client.get("billingAddress",{}).get("company") or buyer_tax) or bool(buyer_tax),"delivery_buyer_type")
    # For a fully paid original, verify payment before any delivery or KSeF
    # submission. Otherwise a draft or inconsistent balance could be emailed.
    if kind=="original" and order["displayFinancialStatus"]=="PAID":
        require(money(shop_amount(order["netPaymentSet"]))==doc["gross_price"],"paid_amount_differs")
        day=payment_date(oid,order)
        require(day>=(doc.get("invoice_date") or doc.get("issue_date") or "9999"),"payment_before_issue_review")
        if doc.get("paid_date")==day:
            require(payment_confirmed(doc,day),"payment_balance_inconsistent")
            effects.mark(uid,"paid","confirmed")
        elif doc.get("paid_date"):
            raise Hold("different_existing_paid_date")
        else:
            require(doc.get("paid_price")==doc["gross_price"] and doc.get("left_to_pay")==0,"payment_amount_update_requires_review")
            effects.once(uid,"paid",lambda:api.post("/async/invoices/"+uid+"/paid.json",{"paid_date":day}))
            latest=api.get(path)
            if latest.get("paid_date")!=day:
                return "waiting_paid"
            require(payment_confirmed(latest,day),"payment_balance_inconsistent")
            if "services" in doc:
                require(amounts(latest)==amounts(doc) and
                        Counter(map(signature,latest["services"]))==Counter(map(signature,doc["services"])),
                        "invoice_amounts_changed_during_payment")
            effects.mark(uid,"paid","confirmed")
            doc=latest
    if owned:
        require(policy=="business","ksef_policy_required")
        if buyer_tax:
            require(len(buyer_tax)==10 and buyer_tax.isascii() and buyer_tax.isdecimal() and
                    sum(int(x)*int(w) for x,w in zip(buyer_tax,"657234567"))%11==int(buyer_tax[-1]),"invalid_document_nip")
            status=api.get("/ksef2/documents/"+uid+"/status.json")
            require(isinstance(status,dict),"ksef_status_format")
            state=status.get("status")
            if state=="success" and status.get("ksef_number"):
                effects.mark(uid,"ksef","confirmed")
            elif state in ("sent","pending"):
                return "waiting_ksef"
            elif state=="error":
                raise Hold("ksef_error")
            elif state in (None,"","not_sent") and not status.get("ksef_number") and not status.get("request_uuid"):
                require("status" in status and "ksef_data" in doc and not doc["ksef_data"],"ksef_unsent_not_verified")
                if effects.status(uid,"ksef")=="reserved":
                    raise Hold("ksef_uncertain")
                if effects.status(uid,"ksef") in ("confirmed","accepted"):
                    raise Hold("ksef_status_changed")
                effects.once(uid,"ksef",lambda:api.post("/ksef2/documents/"+uid+"/send.json",{}))
                return "waiting_ksef"
            else:
                raise Hold("unknown_ksef_status")
        recipient=verified_recipient(doc,client,bound_digest)
        if effects.status(uid,"email")=="reserved":
            raise Hold("email_uncertain")
        effects.once(uid,"email",lambda:api.post("/"+resource+"/"+uid+"/deliver_via_email.json",
            {"print_type":"original","locale":"pl","recipient":recipient,"send_copy":False}))
    return "complete"

def fresh_order(oid,order,client):
    current,current_client=read_order(oid)
    require(current==order and current_client==client,"order_changed_before_write")

def post_original(api,journal,oid,order,client):
    body,target=original_plan(order,client,os.getenv("INFAKT_SERIES","A"),preserve_totals=consumer_release())
    # Before issuing, require a valid email and use known original identity.
    target["recipient_digest"]=recipient_digest(client)
    fresh_order(oid,order,client)
    op=journal.reserve(oid,-1,"original",target)
    marker="PSIELAPKI Shopify "+oid+" operation "+op
    body["invoice"]["notes"]=marker
    result=api.post("/invoices.json",body)
    uid=verified_uuid(result["uuid"])
    actual=api.get("/invoices/"+uid+".json")
    require(actual.get("uuid")==uid,"original_uuid")
    for field in ("client_tax_code","client_street","client_city","client_post_code"):
        expected=body["invoice"].get(field)
        require(str(actual.get(field) or "").strip()==str(expected or "").strip(),"original_client_"+field)
    require(bool(invoice_identity(actual)&order_identity(client)),"original_buyer_identity")
    verified_recipient(actual,client,target["recipient_digest"])
    verified=verify_original(actual,target,marker)
    journal.confirm(op,uid,verified)
    return 0,verified,actual

def pending_correction(journal,oid):
    with journal.tx() as db:
        return db.execute("SELECT id,revision,kind,target,remote_uuid FROM operations WHERE order_id=? AND status='reserved'",(oid,)).fetchone()

def bind_correction(journal,op,uid):
    uid=verified_uuid(uid)
    with journal.tx() as db:
        require(db.execute("UPDATE operations SET remote_uuid=? WHERE id=? AND kind='correction' AND status='reserved' AND remote_uuid IS NULL",(uid,op)).rowcount==1,"correction_binding_conflict")

def verify_correction_readback(doc,uid,marker,record,target,original):
    require(str(doc.get("client_tax_code") or "").strip()==str(original.get("client_tax_code") or "").strip(),"correction_buyer_tax_mismatch")
    require(doc.get("uuid")==uid and doc.get("notes")==marker and bool(doc.get("number")) and
            doc.get("corrected_invoice_number")==original["number"] and
            doc.get("client_id")==original["client_id"] and doc.get("currency")=="PLN" and
            doc.get("status") in STATUSES|{"draft"},"correction_identity_or_status")
    if target.get("corrected_invoice_date"):
        require(doc.get("corrected_invoice_date")==target["corrected_invoice_date"],"correction_original_date_mismatch")
    require(all(str(r.get("flat_rate_tax_symbol"))=="5.5" for r in doc["services"]),"correction_flat_rate")
    require(Counter(map(signature,replay_one(record["invoice_rows"],doc)))==
            Counter(map(signature,target["invoice_rows"])),"correction_readback")
    require(amounts(doc)==tuple(a-b for a,b in zip(total(target["invoice_rows"]),total(record["invoice_rows"]))),"correction_amount")

def post_correction(api,journal,oid,revision,record,original,order,client):
    consumer=consumer_release()
    body,target=correction_plan(record,original,order,preserve_totals=consumer)
    if body is None:
        return None
    consumer_guard(client,original)
    if consumer:
        before_gross=total(record["invoice_rows"])[0]
        after_gross=total(target["invoice_rows"])[0]
        gross_delta=after_gross-before_gross
        current=money(shop_amount(order["currentTotalPriceSet"]))
        paid=money(shop_amount(order["netPaymentSet"]))
        if gross_delta>0 and current==after_gross and before_gross<=paid<current:
            raise Hold("correction_waiting_for_payment")
        require(order["displayFinancialStatus"] in ("PAID","PARTIALLY_REFUNDED","REFUNDED") and
                paid==current,
                "correction_payment_balance_manual_review")
        if gross_delta<0:
            anticipated={"gross_price":gross_delta}
            refund_day=confirmed_correction_refund_date(oid,order,anticipated,record["indexed_correction_uuids"])
            require(refund_day,"correction_refund_requires_verified_transaction")
            # An amount-only PUT recalculates explicitly supplied line VAT.
            body["corrective_invoice"]["paid_price"]=gross_delta
            target["refund_paid_date"]=refund_day
        elif gross_delta>0:
            payment=confirmed_correction_payment(oid,order,original,record,gross_delta)
            require(payment,"exchange_payment_requires_verified_transaction")
            transaction_id,paid_day=payment
            body["corrective_invoice"]["paid_price"]=gross_delta
            target["correction_payment_transaction_id"]=transaction_id
            target["correction_payment_date"]=paid_day
    require(bool(invoice_identity(original)&order_identity(client)),"correction_buyer_identity")
    target["recipient_digest"]=recipient_digest(client)
    fresh_order(oid,order,client)
    op=journal.reserve(oid,revision,"correction",target)
    marker="PSIELAPKI Shopify "+oid+" operation "+op
    body["corrective_invoice"]["notes"]=marker
    result=api.post("/corrective_invoices.json",body)
    uid=verified_uuid(result["uuid"])
    # Persist the returned ID BEFORE any further remote reads or delivery.
    # An unbound reservation remains blocked if the POST outcome is unknown.
    bind_correction(journal,op,uid)
    doc=api.get("/corrective_invoices/"+uid+".json")
    verify_correction_readback(doc,uid,marker,record,target,original)
    return uid,doc,target["recipient_digest"]

def correction_refunds(oid,order):
    data=shopify_auth.graphql(PAY_QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
    require(data and data["id"]==order["id"] and data["updatedAt"]==order["updatedAt"],
            "order_changed_before_write")
    require(len(data["transactions"])<100,"transaction_limit")
    return [r for r in data["transactions"] if r["kind"]=="REFUND" and r["status"]!="FAILURE"]

def pending_refund_matches_balance(oid,order):
    paid=money(shop_amount(order["netPaymentSet"]))
    current=money(shop_amount(order["currentTotalPriceSet"]))
    if paid<=current:
        return False
    refunds=correction_refunds(oid,order)
    return len(refunds)==1 and refunds[0]["status"]=="PENDING" and (
        "payu" in (refunds[0].get("gateway") or "").casefold()
        and money(shop_amount(refunds[0]["amountSet"]))==paid-current)

def confirmed_correction_refund_date(oid,order,doc,prior):
    # Attribute only the first correction to one successful PayU refund.
    # Multiple refunds need an explicit transaction-to-correction mapping.
    if prior or order["displayFinancialStatus"] not in ("REFUNDED","PARTIALLY_REFUNDED"):
        return None
    refunds=correction_refunds(oid,order)
    if len(refunds)!=1:
        return None
    refund=refunds[0]
    if (refund["status"]!="SUCCESS" or "payu" not in (refund.get("gateway") or "").casefold()
            or not refund.get("processedAt") or
            money(shop_amount(refund["amountSet"]))!=-doc["gross_price"]):
        return None
    day=dt(refund["processedAt"]).astimezone(ZONE).date().isoformat()
    return day if day<=datetime.now(ZONE).date().isoformat() else None

def confirmed_correction_payment(oid,order,original,record,delta):
    """Match one new sales agreement to one additional PayU capture."""
    base=total(record["invoice_rows"])[0]
    prior=record.get("correction_payment_transaction_ids",[])
    day=original.get("paid_date")
    if (delta<=0 or len(prior)!=len(record["indexed_correction_uuids"])
            or not day or not payment_confirmed(original,day)
            or order["displayFinancialStatus"]!="PAID"
            or money(shop_amount(order["netPaymentSet"]))!=base+delta
            or money(shop_amount(order["currentTotalPriceSet"]))!=base+delta):
        return None
    old=set(record["sale_ids"])
    agreements=[a for a in order["agreements"]["nodes"] if
                any(s["id"] not in old for s in a["sales"]["nodes"])]
    if len(agreements)!=1:
        return None
    agreement=agreements[0]
    sales=agreement["sales"]["nodes"]
    if (any(s["id"] in old for s in sales)
            or sum(money(shop_amount(s["totalAmount"])) for s in sales)!=delta):
        return None
    if agreement["reason"]=="ORDER_EDIT":
        if not all(s["lineType"]=="PRODUCT" and s["actionType"]=="ORDER"
                   and money(shop_amount(s["totalAmount"]))>0 for s in sales):
            return None
    elif agreement["reason"]=="RETURN":
        product_actions={s["actionType"] for s in sales if s["lineType"]=="PRODUCT"}
        if not {"RETURN","ORDER"}.issubset(product_actions):
            return None
    else:
        return None
    p=shopify_auth.graphql(PAY_QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
    require(p and p["id"]==order["id"] and p["updatedAt"]==order["updatedAt"],"order_changed_before_write")
    tx=p["transactions"]
    if len(tx)>=100 or any(x["kind"]=="REFUND" and x["status"]!="FAILURE" for x in tx):
        return None
    captures=[x for x in tx if x["kind"] in ("SALE","CAPTURE") and x["status"]=="SUCCESS"]
    if (len(captures)!=len(prior)+2
            or not all("payu" in (x.get("gateway") or "").casefold()
                       and x.get("processedAt")
                       and re.fullmatch(r"gid://shopify/OrderTransaction/[0-9]+",x.get("id") or "")
                       and x["amountSet"]["shopMoney"].get("currencyCode")=="PLN" for x in captures)
            or any(x["kind"] in ("SALE","CAPTURE") and x["status"]=="PENDING" for x in tx)):
        return None
    captures.sort(key=lambda x:dt(x["processedAt"]))
    first,*previous,extra=captures
    if (len({x["id"] for x in captures})!=len(captures)
            or [x["id"] for x in previous]!=prior
            or money(shop_amount(first["amountSet"]))!=original["gross_price"]
            or sum(money(shop_amount(x["amountSet"])) for x in captures[:-1])!=base
            or money(shop_amount(extra["amountSet"]))!=delta
            or dt(first["processedAt"]).astimezone(ZONE).date().isoformat()!=day
            or not dt(captures[-2]["processedAt"])<dt(agreement["happenedAt"])<=dt(extra["processedAt"])):
        return None
    paid_day=dt(extra["processedAt"]).astimezone(ZONE).date().isoformat()
    return (extra["id"],paid_day) if paid_day<=datetime.now(ZONE).date().isoformat() else None


def settle_exchange_payment(api,effects,uid,doc,day,verify):
    """Settle only a correction created with its verified paid_price.
    A second ambiguous write or amount-only PUT is deliberately forbidden.
    """
    require(doc["gross_price"]>0 and doc.get("paid_price")==doc["gross_price"]
            and doc.get("left_to_pay")==0,"exchange_prepaid_amount_unverified")
    if not payment_confirmed(doc,day):
        require(doc.get("status")=="draft" and not doc.get("paid_date"),
                "exchange_payment_status_conflict")
        path="/corrective_invoices/"+uid+".json"
        effects.once(uid,"exchange_paid",lambda:api.post(path.removesuffix(".json")+"/paid.json",{"paid_date":day}))
        doc=api.get(path)
        verify(doc)
    require(payment_confirmed(doc,day),"exchange_payment_readback_unverified")
    effects.mark(uid,"exchange_paid","confirmed")
    return doc


def settle_correction_refund(api,effects,uid,doc,day,verify):
    path="/corrective_invoices/"+uid+".json"
    gross=doc["gross_price"]
    expected=("paid",gross,0,day)
    def state(row):
        return tuple(row.get(k) for k in ("status","paid_price","left_to_pay","paid_date"))
    def refresh():
        row=api.get(path)
        verify(row)
        return row
    if state(doc)!=expected:
        require(not doc.get("paid_date") or doc["paid_date"]==day,"correction_refund_date_conflict")
        if (doc.get("paid_price"),doc.get("left_to_pay"))!=(gross,0):
            require(doc.get("status") in STATUSES|{"draft"} and doc.get("paid_price")==0 and
                    doc.get("left_to_pay")==gross,"correction_refund_balance_conflict")
            effects.once(uid,"refund_amount",lambda:api.set_correction_refund_amount(uid,gross))
            doc=refresh()
        require((doc.get("paid_price"),doc.get("left_to_pay"))==(gross,0),
                "correction_refund_amount_unverified")
        if state(doc)!=expected:
            require(doc.get("status")=="draft","correction_refund_unexpected_status")
            effects.once(uid,"refund_paid",lambda:api.post(path.removesuffix(".json")+"/paid.json",
                                                           {"paid_date":day}))
            doc=refresh()
        require(state(doc)==expected,"correction_refund_paid_unverified")
    effects.mark(uid,"refund_amount","confirmed")
    effects.mark(uid,"refund_paid","confirmed")
    return doc

def settle_correction_refund_readback(doc,day):
    require(doc.get("status")=="paid" and doc.get("paid_price")==doc["gross_price"] and
            doc.get("left_to_pay")==0 and doc.get("paid_date")==day,
            "correction_refund_paid_unverified")


# The approved single-row shipping correction for Shopify #10092.
SHIPPING_ROUNDING_ORDER="14019935273342"
SHIPPING_ROUNDING_UUID="2471dada-39a0-46ca-b7ec-9410346b0303"
SHIPPING_ROUNDING_OPERATION="a2236e3e-4029-48f1-ae64-a4e7dab2b05a"

def rounded_shipping_target(target):
    """Keep the received/refunded gross and round 23% VAT from the gross."""
    rows=target["invoice_rows"]
    require(len(rows)==1,"shipping_rounding_line_count")
    row=rows[0]
    require(row["key"].startswith("shipping:") and
            (row["quantity"],row["net_price"],row["tax_price"],row["gross_price"],row["tax_symbol"])
            ==(1,326,74,400,"23"),"shipping_rounding_unexpected_line")
    vat=shipping_vat_from_gross(row)
    net=row["gross_price"]-vat
    require(vat==row["tax_price"]+1,"shipping_rounding_not_reproducible")
    return dict(target,invoice_rows=[dict(row,unit_net_price=net,net_price=net,tax_price=vat)],
                shipping_vat_rounding={"key":row["key"],"shopify_tax_price":row["tax_price"],
                                       "invoice_tax_price":vat,"gross_price":row["gross_price"]})

def repair_shipping_rounding_draft(api,journal,effects,pending,record,original,order,client,doc):
    op,rev,kind,raw,uid=pending
    oid=SHIPPING_ROUNDING_ORDER
    marker="PSIELAPKI Shopify "+oid+" operation "+op
    require(doc.get("number")=="6/KOR/12/2026" and original.get("number")=="369/11/2026"
            and total(record["invoice_rows"])==(10998,8941,2057)
            and not record["indexed_correction_uuids"],"shipping_rounding_wrong_original")
    body,current=correction_plan(record,original,order)
    require(body is not None,"shipping_rounding_no_correction")
    rounded=rounded_shipping_target(current)
    stored=json.loads(raw)
    require(all(stored[k]==current[k] for k in ("shopify_rows","sale_ids")),
            "shipping_rounding_order_changed")
    if stored["invoice_rows"]==rounded["invoice_rows"]:
        require(stored.get("shipping_vat_rounding")==rounded["shipping_vat_rounding"],
                "shipping_rounding_missing_audit")
        return stored,doc

    require(stored["invoice_rows"]==current["invoice_rows"] and doc.get("status")=="draft"
            and doc.get("paid_price")==0 and not doc.get("paid_date")
            and doc.get("left_to_pay")==doc.get("gross_price")
            and all(effects.status(uid,k) is None for k in ("email","refund_amount","refund_paid","ksef")),
            "shipping_rounding_draft_changed")
    require(money(shop_amount(order["netPaymentSet"]))==money(shop_amount(order["currentTotalPriceSet"]))==400 and
            confirmed_correction_refund_date(oid,order,dict(doc,gross_price=-10598),set()) is not None,
            "shipping_rounding_refund_unverified")

    require(bool(invoice_identity(original)&order_identity(client)),"shipping_rounding_buyer_mismatch")
    verified_recipient(doc,client,stored["recipient_digest"])
    repaired=dict(stored,invoice_rows=rounded["invoice_rows"],shipping_vat_rounding=rounded["shipping_vat_rounding"])
    if amounts(doc)!=(-10598,-8616,-1982):
        # The only eligible old draft is the known 4.01 PLN shipping readback.
        row=stored["invoice_rows"][0]
        incorrect=dict(stored,invoice_rows=[dict(row,tax_price=75,gross_price=401)])
        verify_correction_readback(doc,uid,marker,record,incorrect,original)
        services=plan(original,record["invoice_rows"],repaired["invoice_rows"])["corrective_invoice"]["services"]
        fresh_order(oid,order,client)
        effects.once(uid,"shipping_vat_rounding_default_rate_retry",lambda:api.update_correction_draft_services(uid,services))
        doc=api.get("/corrective_invoices/"+uid+".json")
    require(doc.get("status")=="draft" and doc.get("paid_price")==0,"shipping_rounding_readback_not_draft")
    require(doc.get("left_to_pay")==-10598,"shipping_rounding_readback_balance_mismatch")
    verify_correction_readback(doc,uid,marker,record,repaired,original)
    # Only replace an expected, verified target. A timeout is recovered by
    # readback of that same UUID, never by creating a second correction.
    with journal.tx() as db:
        require(db.execute("""UPDATE operations SET target=?
            WHERE id=? AND order_id=? AND revision=? AND kind='correction'
            AND status='reserved' AND remote_uuid=? AND target=?""",
            (json.dumps(repaired,sort_keys=True),op,oid,rev,uid,raw)).rowcount==1,
            "shipping_rounding_reservation_changed")
    effects.mark(uid,"shipping_vat_rounding","confirmed")
    return repaired,doc

def resume_correction(api,journal,effects,oid,order,client,policy,pending):
    op,rev,kind,raw,uid=pending
    require(kind=="correction" and bool(uid),"uncertain_document_operation")
    uid=verified_uuid(uid)
    state=journal.state(oid)
    require(state is not None and state[0]==rev,"correction_revision_changed")
    record=state[1]
    target=json.loads(raw)
    marker="PSIELAPKI Shopify "+oid+" operation "+op
    path="/corrective_invoices/"+uid+".json"
    index=correction_index(api)
    n=number(record["invoice_number"])
    history=history_for(index,n)
    prior=set(record["indexed_correction_uuids"])
    require(uid not in prior,"correction_already_in_history")
    if set(history)==prior:
        return "waiting_correction_index"
    require(set(history)==prior|{uid},"remote_history_changed")
    by_ref,by_number=index
    old_index=({k:[t for t in v if t[0]!=uid] for k,v in by_ref.items() if any(t[0]!=uid for t in v)},
               {k:[u for u in v if u!=uid] for k,v in by_number.items() if any(u!=uid for u in v)})
    original=verify_effective(api,old_index,record)
    doc=api.get(path)
    consumer_guard(client,doc)
    require(history[uid]==(number(doc["number"]),n),"correction_index_identity")
    shipping_rounding=consumer_release() and (oid,op,uid)==(
        SHIPPING_ROUNDING_ORDER,SHIPPING_ROUNDING_OPERATION,SHIPPING_ROUNDING_UUID)
    if shipping_rounding:
        target,doc=repair_shipping_rounding_draft(api,journal,effects,pending,record,original,order,client,doc)
    verify_correction_readback(doc,uid,marker,record,target,original)
    email=effects.status(uid,"email")
    require(email!="reserved","email_uncertain")
    emailed=email in ("accepted","confirmed")
    settlement_started=any(effects.status(uid,k) is not None for k in ("refund_amount","refund_paid"))
    refunded=order.get("displayFinancialStatus") in ("REFUNDED","PARTIALLY_REFUNDED")
    needs_refund=consumer_release() and doc["gross_price"]<0 and (settlement_started or refunded or not emailed)
    refund_day=None
    needs_exchange_payment=consumer_release() and doc["gross_price"]>0
    exchange_day=target.get("correction_payment_date") if needs_exchange_payment else None
    transaction_id=target.get("correction_payment_transaction_id") if needs_exchange_payment else None
    if needs_exchange_payment:
        require(bool(exchange_day),"exchange_payment_requires_verified_transaction")
    if not emailed:
        require(email is None,"unknown_email_state")
        # Never silently resend a document finalized by another operator.
        # A KSeF submission can itself change a business document's status.
        ksef=effects.status(uid,"ksef")
        require(doc["status"]=="draft" or (needs_refund and settlement_started) or
                (needs_exchange_payment and payment_confirmed(doc,exchange_day)) or
                (bool(doc.get("client_tax_code")) and ksef in ("accepted","confirmed")),
                "correction_finalized_outside_worker")
        planned_rounding=target.get("round_shipping_gross",False)
        preserve_totals=target.get("correction_preserve_totals",False)
        _,current=correction_plan(record,original,order,round_shipping_gross=planned_rounding,
                                  preserve_totals=preserve_totals)
        if planned_rounding or preserve_totals:
            require(current.get("shipping_vat_roundings")==target["shipping_vat_roundings"],
                    "shipping_rounding_audit_changed")
        if shipping_rounding:
            current=rounded_shipping_target(current)
        require(all(current[k]==target[k] for k in ("invoice_rows","shopify_rows","sale_ids")),"order_changed_during_correction")
        require(bool(invoice_identity(original)&order_identity(client)),"correction_buyer_identity")
        verified_recipient(doc,client,target["recipient_digest"])
        fresh_order(oid,order,client)
    if needs_refund:
        if not refunded and not settlement_started:
            return "waiting_correction_refund"
        if emailed and doc["status"]=="draft" and not settlement_started:
            return "waiting_correction_finalization"
        require(money(shop_amount(order["netPaymentSet"]))==total(target["invoice_rows"])[0] and
                money(shop_amount(order["currentTotalPriceSet"]))==total(target["invoice_rows"])[0],
                "correction_refund_order_balance_changed")
        refund_day=confirmed_correction_refund_date(oid,order,doc,prior)
        require(refund_day is not None,"correction_refund_requires_verified_transaction")
        if target.get("correction_preserve_totals"):
            require(refund_day==target.get("refund_paid_date") and
                    (doc.get("paid_price"),doc.get("left_to_pay"))==(doc["gross_price"],0),
                    "correction_prepaid_amount_unverified")
        fresh_order(oid,order,client)
        doc=settle_correction_refund(api,effects,uid,doc,refund_day,
            lambda row:verify_correction_readback(row,uid,marker,record,target,original))
        settle_correction_refund_readback(doc,refund_day)
    if needs_exchange_payment:
        if not emailed:
            payment=confirmed_correction_payment(oid,order,original,record,doc["gross_price"])
            require(payment and payment[1]==exchange_day
                    and (transaction_id is None or transaction_id==payment[0]),"exchange_payment_changed")
            transaction_id=payment[0]
            fresh_order(oid,order,client)
            doc=settle_exchange_payment(api,effects,uid,doc,exchange_day,
                lambda row:verify_correction_readback(row,uid,marker,record,target,original))
        require(payment_confirmed(doc,exchange_day),"exchange_payment_readback_unverified")
    final=dict(target,indexed_correction_uuids=record["indexed_correction_uuids"]+[uid])
    final.pop("correction_payment_transaction_id",None)
    if transaction_id:
        final["correction_payment_transaction_ids"]=record.get("correction_payment_transaction_ids",[])+[transaction_id]
        if not emailed:
            verify_effective(api,index,final)
    if not emailed:
        result=deliver(api,effects,uid,"correction",doc,client,order,policy,True,oid,target["recipient_digest"])
        if result!="complete":
            return result
    require(effects.status(uid,"email") in ("accepted","confirmed"),"email_not_accepted")
    if doc.get("client_tax_code"):
        require(effects.status(uid,"ksef")=="confirmed","ksef_not_confirmed")
    doc=api.get(path)
    verify_correction_readback(doc,uid,marker,record,target,original)
    if doc["status"]=="draft":
        return "waiting_correction_finalization"
    if refund_day is not None:
        settle_correction_refund_readback(doc,refund_day)
    if needs_exchange_payment:
        require(payment_confirmed(doc,exchange_day),"exchange_payment_readback_unverified")
    verify_effective(api,correction_index(api),final)
    # The remote UUID remains bound to this exact operation across restarts.
    journal.confirm(op,uid,final)
    # Reconcile the current order on the next pass; grouped events may include
    # changes that arrived while this correction was being finalized.
    return "waiting_reconcile"

# Explicit owner-approved exception: this order was fully refunded in PayU,
# but Shopify retains PLN 5 in its sales ledger. Never write another fiscal
# document or send another email for it automatically. Any changed state holds.
MANUAL_REFUND_OID="14017659404670"
MANUAL_REFUND_INVOICE="bf92b84b-e21e-4566-8e6f-482b2e32d205"
MANUAL_REFUND_CORRECTION="5018163a-d25d-46b3-9225-45fe90c722b7"
MANUAL_REFUND_DONE="manual_full_refund_verified"

def manual_refund_exception(api,journal,order,client):
    require(order["id"]==client["id"]=="gid://shopify/Order/"+MANUAL_REFUND_OID,
            "manual_refund_wrong_order")
    require(order["displayFinancialStatus"]==client["displayFinancialStatus"]=="REFUNDED" and
            money(shop_amount(order["netPaymentSet"]))==0 and
            money(shop_amount(order["currentTotalPriceSet"]))==500 and
            money(shop_amount(order["currentTotalTaxSet"]))==93,
            "manual_refund_order_changed")
    require(pending_correction(journal,MANUAL_REFUND_OID) is None,
            "manual_refund_pending_operation")
    original=api.get("/invoices/"+MANUAL_REFUND_INVOICE+".json")
    doc=api.get("/corrective_invoices/"+MANUAL_REFUND_CORRECTION+".json")
    require(original.get("uuid")==MANUAL_REFUND_INVOICE and original.get("number")=="352/11/2026" and
            amounts(original)==(11997,9754,2243) and not original.get("client_tax_code") and
            bool(invoice_identity(original)&order_identity(client)), "manual_refund_original_mismatch")
    require(doc.get("uuid")==MANUAL_REFUND_CORRECTION and doc.get("number")=="3/KOR/12/2026" and
            doc.get("corrected_invoice_number")=="352/11/2026" and
            doc.get("client_id")==original.get("client_id") and not doc.get("client_tax_code") and
            doc.get("currency")=="PLN" and amounts(doc)==(-11997,-9754,-2243) and
            all(str(r.get("flat_rate_tax_symbol"))=="5.5" for r in doc["services"]),
            "manual_refund_correction_mismatch")
    index=correction_index(api)
    require(set(history_for(index,number(original["number"])))=={MANUAL_REFUND_CORRECTION},
            "manual_refund_history_changed")
    if doc.get("status")=="draft":
        return "waiting_manual_correction_finalization"
    # inFakt activity for this exact UUID records manual delivery before the
    # refund was settled on 2026-12-09. Its paid status supersedes sent.
    paid=(doc.get("status"),doc.get("paid_price"),doc.get("left_to_pay"),doc.get("paid_date"))
    require(doc.get("status")=="sent" or paid==("paid",-11997,0,"2026-12-09"),
            "manual_refund_send_not_verified")
    # Verify the full fiscal chain now nets to zero. Do not seed a false
    # Shopify baseline or change any other orders' reconciliation rules.
    verify_effective(api,index,{"invoice_uuid":MANUAL_REFUND_INVOICE,
          "invoice_number":"352/11/2026","invoice_rows":[],
          "indexed_correction_uuids":[MANUAL_REFUND_CORRECTION]})
    return MANUAL_REFUND_DONE

def process_order(api,journal,effects,oid,order,client,records,links,cut,policy):
    if oid==MANUAL_REFUND_OID:
        return manual_refund_exception(api,journal,order,client)
    consumer_guard(client)
    state=journal.state(oid)
    pending=pending_correction(journal,oid)
    if pending:
        return resume_correction(api,journal,effects,oid,order,client,policy,pending)
    if state is None and oid in records:
        verify_effective(api,correction_index(api),records[oid])
        journal.seed(oid,records[oid])
        state=journal.state(oid)
    if (state and consumer_release() and not state[1]["indexed_correction_uuids"]
            and pending_refund_matches_balance(oid,order)):
        return "waiting_correction_refund"
    if state is None:
        require(oid not in links and dt(client["createdAt"])>=cut,"historical_order_without_verified_mapping")
        if release_scope() is not None or consumer_release():
            if consumer_release() and order["displayFinancialStatus"] in ("PENDING","AUTHORIZED","PARTIALLY_PAID"):
                return "waiting_payment_manual_review"
            require(order["displayFinancialStatus"]=="PAID","paid_order_required")
            body,_=original_plan(order,client,os.getenv("INFAKT_SERIES","A"),preserve_totals=consumer_release())
            require(not body["invoice"].get("client_tax_code"),"consumer_only")
            require(payment_date(oid,order)==datetime.now(ZONE).date().isoformat(),"payment_date_manual_review")
        # A manual/external invoice may have been issued even after cutover.
        # Check both marker and date/total collisions before any new issue.
        day=dt(client["createdAt"]).astimezone(ZONE).date().isoformat()
        gross=money(shop_amount(order["currentTotalPriceSet"]))
        for row in api.scan("/invoices.json",{"q[invoice_date_gteq]":day}):
            require(str(row.get("invoice_date",""))>=day,"invoice_filter_not_honored")
            require(not possible_duplicate(api,row,oid,gross,client),"possible_existing_invoice")
        revision,record,original=post_original(api,journal,oid,order,client)
    else:
        revision,record=state
        # A draft created by this worker can await confirmation of payment.
        # Permit that exact draft only, with verified journal binding and no
        # corrections. All other documents retain the strict fiscal guard.
        original=api.get("/invoices/"+record["invoice_uuid"]+".json")
        if original.get("status")=="draft":
            with journal.tx() as db:
                row=db.execute("SELECT id,target FROM operations WHERE order_id=? AND kind='original' AND status='verified' AND remote_uuid=?",(oid,record["invoice_uuid"])).fetchone()
            require(bool(row) and revision==0 and not record["indexed_correction_uuids"],"unexpected_draft")
            from fiscal_guard import history_for
            from historical_corrections_check import number
            require(not history_for(correction_index(api),number(record["invoice_number"])),"unexpected_draft_correction")
            verify_original(original,json.loads(row[1]),"PSIELAPKI Shopify "+oid+" operation "+row[0])
            require(original.get("uuid")==record["invoice_uuid"] and original.get("number")==record["invoice_number"],"draft_identity_changed")
        else:
            original=verify_effective(api,correction_index(api),record)
    consumer_guard(client,original)
    # Resume delivery of only our own documents before another write.
    with journal.tx() as db:
        owned=db.execute("SELECT kind,remote_uuid,target FROM operations WHERE order_id=? AND status='verified' ORDER BY revision",(oid,)).fetchall()
    for kind,uid,saved_target in owned:
        bound_digest=json.loads(saved_target).get("recipient_digest")
        doc=original if kind=="original" else api.get("/corrective_invoices/"+uid+".json")
        if kind=="original" and record["indexed_correction_uuids"]:
            # Original payment belongs to a corrected chain; do not mark it fully paid.
            if effects.status(uid,"email") not in ("accepted","confirmed"):
                raise Hold("original_delivery_before_correction_review")
            continue
        fresh_order(oid,order,client)
        if (kind=="original" and doc.get("paid_date") and payment_confirmed(doc,doc["paid_date"])
                and effects.status(uid,"email") in ("accepted","confirmed")):
            # The original payment was settled against the original invoice.
            # Do not compare it to later order payments or re-mark/re-send it.
            verified_recipient(doc,client,bound_digest)
            continue
        result=deliver(api,effects,uid,kind,doc,client,order,policy,True,oid,bound_digest)
        if result!="complete":
            return result
        if kind=="original" and doc.get("status")=="draft":
            latest=api.get("/invoices/"+uid+".json")
            if latest.get("status")=="draft":
                return "waiting_original_finalization"
            original=verify_effective(api,correction_index(api),record)
    corr=post_correction(api,journal,oid,revision,record,original,order,client)
    if corr:
        pending=pending_correction(journal,oid)
        require(pending is not None,"missing_correction_reservation")
        return resume_correction(api,journal,effects,oid,order,client,policy,pending)
    if not owned and not record["indexed_correction_uuids"]:
        if consumer_release():
            # Never mutate payment fields on a legacy invoice automatically.
            if order["displayFinancialStatus"]=="PAID" and original.get("status")!="paid":
                raise Hold("legacy_payment_manual_review")
            return "complete"
        return deliver(api,effects,record["invoice_uuid"],"original",original,client,order,policy,False,oid)
    return "complete"

def retry_exact_split_review(db):
    """Retry the old, pre-write planning rejection once, without clearing any
    reservation or reopening unrelated reviews. The ordinary duplicate and
    payment checks still run before issuance."""
    db.execute("""CREATE TABLE IF NOT EXISTS unified_queue_migrations(
        name TEXT PRIMARY KEY, applied_at REAL NOT NULL)""")
    if db.execute("INSERT OR IGNORE INTO unified_queue_migrations VALUES(?,?)",
        ("2026-12-09-exact-split-10489",time.time())).rowcount:
        db.execute("""UPDATE unified_event_results SET status='waiting',
            reason='retry_exact_split_plan',checked_at=0
            WHERE order_id=? AND status='review'
            AND reason='NeedsReview:split_original_line_requires_review'""",("14126629454206",))
    db.commit()

RETRYABLE_ORDER_CHANGES = (
    "Hold:order_changed_before_write",
    "NeedsReview:order_changed_during_read",
)

def retry_order_change_reviews(db):
    # Re-read Shopify after a concurrent edit. Preserve the journal and
    # delivery reservations so restarting an order cannot repeat a write.
    db.execute("""UPDATE unified_event_results SET status='waiting'
        WHERE status='review' AND reason IN (?,?)""", RETRYABLE_ORDER_CHANGES)
    db.commit()


def log_shipping_rounding(status,reason):
    code=reason if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:.\-]{0,90}",reason) else "detail_omitted"
    print("SHIPPING ROUNDING",status,code,flush=True)

def retry_shipping_rounding_review(db,journal):
    migration="2026-12-09-shipping-rounding-default-rate"
    if db.execute("SELECT 1 FROM unified_queue_migrations WHERE name=?",(migration,)).fetchone():
        return
    pending=pending_correction(journal,SHIPPING_ROUNDING_ORDER)
    matches=bool(pending and (pending[0],pending[2],pending[4])==(
        SHIPPING_ROUNDING_OPERATION,"correction",SHIPPING_ROUNDING_UUID))
    if matches:
        for status,reason in db.execute("""SELECT DISTINCT status,reason FROM unified_event_results
            WHERE order_id=?""",(SHIPPING_ROUNDING_ORDER,)):
            log_shipping_rounding(status,reason)
        db.execute("""UPDATE unified_event_results SET status='waiting', checked_at=0,
            reason='shipping_rounding_draft_recheck'
            WHERE order_id=? AND status='review'""",(SHIPPING_ROUNDING_ORDER,))
    else:
        log_shipping_rounding("review","bound_operation_not_found")
    db.execute("INSERT INTO unified_queue_migrations VALUES(?,?)",(migration,time.time()))
    db.commit()

def retry_correction_reviews(db):
    migration="2026-12-09-verified-correction-preflight"
    if db.execute("INSERT OR IGNORE INTO unified_queue_migrations VALUES(?,?)",
                  (migration,time.time())).rowcount:
        db.execute("""UPDATE unified_event_results SET status='waiting', checked_at=0
            WHERE status='review' AND (reason IN ('Hold:correction_payment_balance_manual_review',
                                                  'NeedsReview:unallocated_adjustment')
                OR (order_id=? AND reason='Hold:manual_refund_send_not_verified'))""",
            (MANUAL_REFUND_OID,))
    db.commit()

EXCHANGE_RETRY_OID="14135575511422"
ORDER_EDIT_RETRY_OID="14157866140030"

def retry_exchange_review(db):
    # Revisit only the confirmed exchange's pre-write review. The journal and
    # current remote history are still checked before any write.
    migration="2026-12-16-exchange-shipping-10543"
    if db.execute("INSERT OR IGNORE INTO unified_queue_migrations VALUES(?,?)",(migration,time.time())).rowcount:
        db.execute("""UPDATE unified_event_results SET status='waiting', checked_at=0,
            reason='retry_exchange_shipping'
            WHERE order_id=? AND status='review' AND reason IN (
                'Hold:paid_amount_differs','NeedsReview:unsupported_sale_type',
                'Hold:correction_payment_balance_manual_review')""",(EXCHANGE_RETRY_OID,))
    db.commit()

def retry_order_edit_review(db):
    migration="2026-12-23-paid-order-edit-10705"
    if db.execute("INSERT OR IGNORE INTO unified_queue_migrations VALUES(?,?)",
                  (migration,time.time())).rowcount:
        db.execute("""UPDATE unified_event_results SET status='waiting', checked_at=0,
            reason='retry_paid_order_edit'
            WHERE order_id=? AND status='review' AND reason IN (
                'Hold:exchange_payment_requires_verified_transaction',
                'Hold:correction_payment_balance_manual_review')""",(ORDER_EDIT_RETRY_OID,))
    db.commit()

def batch():
    cut=live_config()
    pilot=release_scope()
    journal=Journal(str(ROOT/"unified_journal.sqlite3"))
    effects=Effects(journal)
    records,links=load()
    api=API()
    with sqlite3.connect(QUEUE,timeout=10) as db:
        # Keep terminal reviews visible, and revisit waiting events without starving later orders.
        db.execute("""CREATE TABLE IF NOT EXISTS unified_event_results(
         topic TEXT NOT NULL,event_id TEXT NOT NULL,order_id TEXT NOT NULL,status TEXT NOT NULL,
         reason TEXT NOT NULL,checked_at REAL NOT NULL,PRIMARY KEY(topic,event_id))""")
        db.commit()
        retry_exact_split_review(db)
        retry_order_change_reviews(db)
        retry_shipping_rounding_review(db,journal)
        retry_correction_reviews(db)
        retry_exchange_review(db)
        retry_order_edit_review(db)
        events=db.execute("""SELECT e.topic,e.event_id,e.order_id FROM correction_events e
          LEFT JOIN unified_event_results r ON r.topic=e.topic AND r.event_id=e.event_id
          WHERE (r.event_id IS NULL OR (r.status='waiting' AND r.checked_at<?)
            OR (e.order_id=? AND r.status='review' AND r.reason NOT LIKE '%manual_refund_%'))
            AND (? IS NULL OR e.order_id=?)
          ORDER BY COALESCE(r.checked_at,0),e.rowid LIMIT 3""",(time.time()-60,MANUAL_REFUND_OID,pilot,pilot)).fetchall()
        groups={}
        for topic,eid,oid in events:
            groups.setdefault(oid,[]).append((topic,eid))
        for oid,keys in groups.items():
            status,reason="review","unknown"
            try:
                order,client=read_order(oid)
                reason=process_order(api,journal,effects,oid,order,client,records,links,cut,os.environ["UNIFIED_KSEF_POLICY"])
                status="complete" if reason in ("complete",MANUAL_REFUND_DONE) else "waiting"
            except (Hold,NeedsReview,ReviewRequired,FiscalReview,LedgerConflict) as exc:
                reason=type(exc).__name__+":"+str(exc)
                if reason in RETRYABLE_ORDER_CHANGES or reason=="Hold:correction_waiting_for_payment":
                    status="waiting"
            except (requests.RequestException,RuntimeError,sqlite3.Error,KeyError,ValueError,TypeError) as exc:
                status,reason="waiting",type(exc).__name__
            with db:
                db.executemany("INSERT OR REPLACE INTO unified_event_results VALUES(?,?,?,?,?,?)",
                    [(t,e,oid,status,reason[:180],time.time()) for t,e in keys])
            if oid==SHIPPING_ROUNDING_ORDER:
                log_shipping_rounding(status,reason)
            if oid==EXCHANGE_RETRY_OID:
                code=reason if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:.\-]{0,90}",reason) else "detail_omitted"
                print("EXCHANGE REPAIR",status,code,flush=True)
            if oid==ORDER_EDIT_RETRY_OID:
                code=reason if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:.\-]{0,90}",reason) else "detail_omitted"
                print("ORDER EDIT REPAIR",status,code,flush=True)
            print("UNIFIED",oid,status,reason[:180],flush=True)
        print("UNIFIED BATCH",len(events),flush=True)

def self_test():
    import unittest
    import tempfile
    from unittest.mock import Mock,patch
    from uuid import uuid4
    class Test(unittest.TestCase):
        def setUp(self):
            self.tmp=tempfile.TemporaryDirectory()
            self.addCleanup(self.tmp.cleanup)
            self.j=Journal(str(Path(self.tmp.name)/"j.sqlite"))
            self.e=Effects(self.j)
            self.uid=str(uuid4())
        def test_manual_exception_never_posts(self):
            api=Mock()
            with patch(__name__+".manual_refund_exception",return_value=MANUAL_REFUND_DONE) as check:
                self.assertEqual(process_order(api,self.j,self.e,MANUAL_REFUND_OID,{}, {},{}, {},None,"business"),MANUAL_REFUND_DONE)
                check.assert_called_once()
            api.post.assert_not_called()
        def test_manual_exception_changed_balance_holds(self):
            api=Mock()
            gid="gid://shopify/Order/"+MANUAL_REFUND_OID
            o={"id":gid,"displayFinancialStatus":"REFUNDED","netPaymentSet":{"shopMoney":{"amount":"0","currencyCode":"PLN"}},
               "currentTotalPriceSet":{"shopMoney":{"amount":"6","currencyCode":"PLN"}}}
            with self.assertRaisesRegex(Hold,"manual_refund_order_changed"):
                manual_refund_exception(api,self.j,o,{"id":gid,"displayFinancialStatus":"REFUNDED"})
            api.post.assert_not_called()
        def test_retry_only_exact_split_review_once(self):
            with sqlite3.connect(":memory:") as db:
                db.execute("CREATE TABLE unified_event_results(order_id TEXT,status TEXT,reason TEXT,checked_at REAL)")
                db.executemany("INSERT INTO unified_event_results VALUES(?,?,?,?)",[
                    ("14126629454206","review","NeedsReview:split_original_line_requires_review",1),
                    ("14126629454206","review","Hold:possible_existing_invoice",1),
                    ("123","review","NeedsReview:split_original_line_requires_review",1)])
                retry_exact_split_review(db)
                self.assertEqual(db.execute("SELECT status FROM unified_event_results ORDER BY rowid").fetchall(),
                                 [("waiting",),("review",),("review",)])
                db.execute("UPDATE unified_event_results SET status='review',reason='NeedsReview:split_original_line_requires_review' WHERE rowid=1")
                retry_exact_split_review(db)
                self.assertEqual(db.execute("SELECT status FROM unified_event_results WHERE rowid=1").fetchone(),("review",))
        def test_retry_only_concurrent_order_changes(self):
            with sqlite3.connect(":memory:") as db:
                db.execute("CREATE TABLE unified_event_results(status TEXT,reason TEXT,checked_at REAL)")
                db.executemany("INSERT INTO unified_event_results VALUES(?,?,?)",[
                    ("review","Hold:order_changed_before_write",1),
                    ("review","NeedsReview:order_changed_during_read",2),
                    ("review","Hold:possible_existing_invoice",3),
                    ("review","Hold:email_uncertain",4),
                    ("complete","Hold:order_changed_before_write",5)])
                retry_order_change_reviews(db)
                self.assertEqual(db.execute("SELECT status,checked_at FROM unified_event_results ORDER BY rowid").fetchall(),
                                 [("waiting",1),("waiting",2),("review",3),("review",4),("complete",5)])
        def test_refund_settlement_resumes_from_verified_draft_without_repeat_put(self):
            api=Mock()
            day="2026-12-09"
            draft={"status":"draft","gross_price":-3999,"paid_price":-3999,"left_to_pay":0,"paid_date":None}
            paid=dict(draft,status="paid",paid_date=day)
            self.e.mark(self.uid,"refund_amount","reserved")
            api.get.return_value=paid
            verify=Mock()
            self.assertEqual(settle_correction_refund(api,self.e,self.uid,draft,day,verify),paid)
            api.set_correction_refund_amount.assert_not_called()
            api.post.assert_called_once_with("/corrective_invoices/"+self.uid+"/paid.json",{"paid_date":day})
            verify.assert_called_once_with(paid)
            self.assertEqual(settle_correction_refund(api,self.e,self.uid,paid,day,verify),paid)
            self.assertEqual(api.post.call_count,1)
        def test_shipping_rounding_repairs_the_same_draft_and_recovers_after_timeout(self):
            oid=SHIPPING_ROUNDING_ORDER
            product={"key":"product:1","name":"Smycz","tax_symbol":"23","flat_rate_tax_symbol":"5.5",
                     "quantity":1,"unit_net_price":7804,"net_price":7804,"tax_price":1795,"gross_price":9599}
            shipping=dict(product,key="shipping:1",name="Wysyłka",unit_net_price=1137,
                          net_price=1137,tax_price=262,gross_price=1399)
            original={"uuid":str(uuid4()),"number":"369/11/2026","invoice_date":"2026-11-23","client_id":42}
            record={"invoice_uuid":original["uuid"],"invoice_number":original["number"],
                    "invoice_rows":[product,shipping],"indexed_correction_uuids":[]}
            expected=dict(shipping,unit_net_price=326,net_price=326,tax_price=74,gross_price=400)
            target=dict(record,invoice_rows=[expected],shopify_rows=[expected],sale_ids=["sale"],
                        recipient_digest="test")
            self.j.seed(oid,record)
            op=self.j.reserve(oid,0,"correction",target)
            bind_correction(self.j,op,self.uid)
            pending=pending_correction(self.j,oid)
            bag={"shopMoney":{"amount":"4.00","currencyCode":"PLN"}}
            order={"currentTotalPriceSet":bag,"netPaymentSet":bag}
            def draft(row):
                services=plan(original,[product,shipping],[row])["corrective_invoice"]["services"]
                return {"uuid":self.uid,"notes":"PSIELAPKI Shopify "+oid+" operation "+op,
                        "number":"6/KOR/12/2026","corrected_invoice_number":original["number"],
                        "client_id":42,"currency":"PLN","status":"draft","paid_price":0,"paid_date":None,
                        "left_to_pay":row["gross_price"]-10998,"gross_price":row["gross_price"]-10998,
                        "net_price":row["net_price"]-8941,"tax_price":row["tax_price"]-2057,"services":services}
            incorrect=draft(dict(expected,tax_price=75,gross_price=401))
            correct=draft(dict(expected,unit_net_price=325,net_price=325,tax_price=75))
            api=Mock()
            api.update_correction_draft_services.side_effect=requests.Timeout()
            with patch(__name__+".correction_plan",return_value=({},target)),patch(__name__+".confirmed_correction_refund_date",return_value="2026-12-09"),patch(__name__+".fresh_order"),patch(__name__+".invoice_identity",return_value={("same",)}),patch(__name__+".order_identity",return_value={("same",)}),patch(__name__+".verified_recipient"):
                with self.assertRaises(requests.Timeout):
                    repair_shipping_rounding_draft(api,self.j,self.e,pending,record,original,order,{},incorrect)
                repaired,doc=repair_shipping_rounding_draft(api,self.j,Effects(self.j),pending,record,original,order,{},correct)
            self.assertEqual(total(repaired["invoice_rows"]),(400,325,75))
            self.assertEqual(repaired["shipping_vat_rounding"]["shopify_tax_price"],74)
            self.assertEqual(amounts(doc),(-10598,-8616,-1982))
            self.assertEqual(json.loads(pending_correction(self.j,oid)[3]),repaired)
            api.update_correction_draft_services.assert_called_once_with(self.uid,correct["services"])
            api.post.assert_not_called()
        def test_refund_settlement_sets_amount_before_paid_status(self):
            api=Mock()
            day="2026-12-09"
            unsettled={"status":"sent","gross_price":-3999,"paid_price":0,"left_to_pay":-3999,"paid_date":None}
            draft=dict(unsettled,status="draft",paid_price=-3999,left_to_pay=0)
            paid=dict(draft,status="paid",paid_date=day)
            api.get.side_effect=[draft,paid]
            self.assertEqual(settle_correction_refund(api,self.e,self.uid,unsettled,day,Mock()),paid)
            self.assertEqual([x[0] for x in api.mock_calls],["set_correction_refund_amount","get","post","get"])
        def test_correction_includes_refund_amount_in_creation(self):
            def bag(amount):
                return {"shopMoney":{"amount":amount,"currencyCode":"PLN"}}
            api=Mock()
            api.post.return_value={"uuid":self.uid}
            original={"client_tax_code":None}
            before=[{"gross_price":1399,"net_price":1137,"tax_price":262}]
            after=[{"gross_price":400,"net_price":326,"tax_price":74}]
            record={"invoice_rows":before,"indexed_correction_uuids":[]}
            target={"invoice_rows":after}
            client={"email":"integration@example.test"}
            order={"displayFinancialStatus":"PARTIALLY_REFUNDED","netPaymentSet":bag("4.00"),
                   "currentTotalPriceSet":bag("4.00")}
            body={"corrective_invoice":{"services":[{"user_calculated":True}]}}
            journal=Mock()
            journal.reserve.return_value=str(uuid4())
            with patch(__name__+".consumer_release",return_value=True),patch(__name__+".correction_plan",return_value=(body,target)),patch(__name__+".confirmed_correction_refund_date",return_value="2026-12-09"),patch(__name__+".fresh_order"),patch(__name__+".invoice_identity",return_value={("same",)}),patch(__name__+".order_identity",return_value={("same",)}),patch(__name__+".bind_correction"),patch(__name__+".verify_correction_readback"):
                post_correction(api,journal,"123",0,record,original,order,client)
            self.assertEqual(api.post.call_args.args[1]["corrective_invoice"]["paid_price"],-999)
            self.assertEqual(target["refund_paid_date"],"2026-12-09")
            api.set_correction_refund_amount.assert_not_called()
        def test_paid_order_edit_then_exchange_with_a_separate_payment(self):
            from historical_baselines import shop_state
            from unified_documents import exact_invoice_lines

            def bag(cents):
                return {"shopMoney":{"amount":str(Decimal(cents)/100),"currencyCode":"PLN"}}
            def conn(rows):
                return {"nodes":rows,"pageInfo":{"hasNextPage":False}}
            def sale(ident,kind,action,gross,vat,**extra):
                taxes=[{"taxLine":{"rate":0.23},"amount":bag(vat)}] if vat else []
                return dict(id=ident,lineType=kind,actionType=action,totalAmount=bag(gross),
                            totalTaxAmount=bag(vat),taxes=taxes,**extra)
            def agreement(reason,stamp,*sales):
                return {"reason":reason,"happenedAt":stamp,"sales":conn(list(sales))}
            def capture(ident,stamp,amount):
                return {"id":"gid://shopify/OrderTransaction/"+str(ident),"kind":"SALE",
                        "status":"SUCCESS","gateway":"PayU BLIK","processedAt":stamp,"amountSet":bag(amount)}
            def snapshot(gross,vat,paid,*agreements):
                return {"id":"gid://shopify/Order/123","updatedAt":agreements[-1]["happenedAt"],
                        "cancelledAt":None,"displayFinancialStatus":"PAID" if gross==paid else "PARTIALLY_PAID",
                        "currentTotalPriceSet":bag(gross),"currentTotalTaxSet":bag(vat),
                        "netPaymentSet":bag(paid),"agreements":conn(list(agreements))}
            harness={"id":"gid://shopify/LineItem/1","title":"Szelki"}
            bucket={"id":"gid://shopify/LineItem/2","title":"Klamra"}
            shipping={"id":"gid://shopify/ShippingLine/3","title":"Paczkomat"}
            replacement={"id":"gid://shopify/LineItem/4","title":"Szelki"}
            bought=agreement("ORDER","2026-01-03T08:01:00Z",
                sale("1","PRODUCT","ORDER",8799,1645,lineItem=harness,quantity=1),
                sale("2","SHIPPING","ORDER",1499,280,shippingLine=shipping))
            edited=agreement("ORDER_EDIT","2026-01-04T08:01:00Z",
                sale("3","PRODUCT","ORDER",1999,374,lineItem=bucket,quantity=1))
            exchanged=agreement("RETURN","2026-01-05T08:01:00Z",
                sale("4","PRODUCT","RETURN",-8799,-1645,lineItem=harness,quantity=1),
                sale("5","PRODUCT","ORDER",9199,1720,lineItem=replacement,quantity=1),
                sale("gid://shopify/Sale/6","FEE","ORDER",1299,0,confirmed_exchange_shipping_policy=True))
            captures=[capture(1,"2026-01-03T08:00:00Z",10298),
                      capture(2,"2026-01-04T08:02:00Z",1999),
                      capture(3,"2026-01-05T08:02:00Z",1699)]
            base_rows,sales=shop_state(snapshot(10298,1925,10298,bought))
            invoice_rows,shop_rows=exact_invoice_lines(base_rows,preserve_totals=True)
            record={"invoice_uuid":self.uid,"invoice_number":"1/TEST","invoice_rows":invoice_rows,
                    "shopify_rows":shop_rows,"sale_ids":sales,"indexed_correction_uuids":[]}
            original={"uuid":self.uid,"number":"1/TEST","invoice_date":"2026-01-03","client_id":42,
                      "currency":"PLN","gross_price":10298,"net_price":8373,"tax_price":1925,
                      "status":"paid","paid_date":"2026-01-03","paid_price":10298,"left_to_pay":0,
                      "services":invoice_rows}
            self.j.seed("123",record)
            client={"email":"integration@example.test"}
            docs={self.uid:original}
            posted=[]
            def get(path):
                return docs[path.rsplit("/",1)[1].removesuffix(".json")].copy()
            def post(path,body):
                if path=="/corrective_invoices.json":
                    doc=dict(body["corrective_invoice"])
                    uid=str(uuid4())
                    doc.update(uuid=uid,number=str(len(docs))+"/KOR/TEST",status="draft",
                               left_to_pay=0,paid_date=None)
                    for field in ("gross_price","net_price","tax_price"):
                        doc[field]=sum(row[field]*(1 if row["correction"] else -1) for row in doc["services"])
                    docs[uid]=doc
                    posted.append(("create",doc["gross_price"]))
                    return {"uuid":uid}
                uid,action=path.rsplit("/",2)[-2:]
                doc=docs[uid]
                if action=="paid.json":
                    doc.update(status="paid",paid_date=body["paid_date"])
                    posted.append(("paid",doc["gross_price"]))
                elif action=="deliver_via_email.json":
                    self.assertTrue(payment_confirmed(doc,doc["paid_date"]))
                    posted.append(("email",doc["gross_price"]))
                else:
                    self.fail(path)
            api=Mock()
            api.get.side_effect=get
            api.post.side_effect=post
            api.scan.side_effect=lambda *a,**k: list(reversed(list(docs.values())[1:]))
            with patch(__name__+".consumer_release",return_value=True), \
                    patch(__name__+".fresh_order"), \
                    patch(__name__+".invoice_identity",return_value={("same",)}), \
                    patch(__name__+".order_identity",return_value={("same",)}), \
                    patch.object(shopify_auth,"graphql") as graphql:
                first=snapshot(12297,2299,12297,bought,edited)
                graphql.return_value={"order":dict(first,transactions=captures[:2])}
                uid,doc,_=post_correction(api,self.j,"123",0,record,original,first,client)
                self.assertEqual(amounts(doc),(1999,1625,374))
                self.assertEqual({row["name"] for row in doc["services"]},{"Klamra"})
                self.assertEqual(resume_correction(api,self.j,self.e,"123",first,client,"business",
                    pending_correction(self.j,"123")),"waiting_reconcile")
                rev,record=self.j.state("123")
                self.assertEqual(record["indexed_correction_uuids"],[uid])
                self.assertEqual(record["correction_payment_transaction_ids"],[captures[1]["id"]])
                self.assertIsNone(post_correction(api,self.j,"123",rev,record,original,first,client))
                unpaid=snapshot(13996,2374,12297,bought,edited,exchanged)
                with self.assertRaisesRegex(Hold,"correction_waiting_for_payment"):
                    post_correction(api,self.j,"123",rev,record,original,unpaid,client)
                second=snapshot(13996,2374,13996,bought,edited,exchanged)
                graphql.return_value={"order":dict(second,transactions=captures[:2]+[
                    dict(captures[2],id=captures[1]["id"])])}
                with self.assertRaisesRegex(Hold,"exchange_payment_requires_verified_transaction"):
                    post_correction(api,self.j,"123",rev,record,original,second,client)
                graphql.return_value={"order":dict(second,transactions=captures)}
                second_uid,doc,_=post_correction(api,self.j,"123",rev,record,original,second,client)
                self.assertEqual(amounts(doc),(1699,1381,318))
                self.assertEqual({row["name"] for row in doc["services"]},
                                 {"Szelki","Ponowna wysyłka - wymiana"})
                self.assertEqual(resume_correction(api,self.j,self.e,"123",second,client,"business",
                    pending_correction(self.j,"123")),"waiting_reconcile")
                rev,record=self.j.state("123")
                self.assertEqual(record["indexed_correction_uuids"],[uid,second_uid])
                self.assertEqual(record["correction_payment_transaction_ids"],[c["id"] for c in captures[1:]])
                self.assertIsNone(post_correction(api,self.j,"123",rev,record,original,second,client))
                self.assertEqual(posted,[("create",1999),("paid",1999),("email",1999),
                                         ("create",1699),("paid",1699),("email",1699)])
        def test_pending_refund_uses_actual_unsettled_balance(self):
            def bag(amount):
                return {"shopMoney":{"amount":amount,"currencyCode":"PLN"}}
            order={"netPaymentSet":bag("109.98"),"currentTotalPriceSet":bag("4.00")}
            refund={"status":"PENDING","gateway":"PayU","amountSet":bag("105.98")}
            with patch(__name__+".correction_refunds",return_value=[refund]):
                self.assertTrue(pending_refund_matches_balance("123",order))
                self.assertFalse(pending_refund_matches_balance("123",dict(order,currentTotalPriceSet=bag("4.01"))))
            with patch(__name__+".correction_refunds",return_value=[dict(refund,status="SUCCESS")]):
                self.assertFalse(pending_refund_matches_balance("123",order))
        def test_refund_date_requires_one_matching_payu_transaction(self):
            order={"id":"gid://shopify/Order/123","updatedAt":"snapshot","displayFinancialStatus":"PARTIALLY_REFUNDED"}
            tx={"kind":"REFUND","status":"SUCCESS","gateway":"PayU","processedAt":"2026-12-09T10:00:00Z",
                "amountSet":{"shopMoney":{"amount":"39.99","currencyCode":"PLN"}}}
            doc={"gross_price":-3999,"invoice_date":"2026-12-09"}
            with patch.object(shopify_auth,"graphql",return_value={"order":dict(order,transactions=[tx])}):
                self.assertEqual(confirmed_correction_refund_date("123",order,doc,set()),"2026-12-09")
                self.assertIsNone(confirmed_correction_refund_date("123",order,doc,{"prior"}))
                self.assertIsNone(confirmed_correction_refund_date("123",order,dict(doc,gross_price=-4000),set()))
        def test_effect_once(self):
            fn=Mock()
            self.assertEqual(self.e.once(self.uid,"email",fn),"accepted")
            self.assertEqual(Effects(self.j).once(self.uid,"email",fn),"accepted")
            fn.assert_called_once()
        def test_timeout_never_retried(self):
            fn=Mock(side_effect=requests.Timeout())
            with self.assertRaises(requests.Timeout):
                self.e.once(self.uid,"paid",fn)
            self.assertEqual(Effects(self.j).once(self.uid,"paid",fn),"reserved")
            fn.assert_called_once()
        def test_release_scope(self):
            with patch.dict(os.environ,{"UNIFIED_PILOT_ORDER_ID":"123","UNIFIED_FULL_RELEASE":""}):
                self.assertEqual(release_scope(),"123")
            with patch.dict(os.environ,{"UNIFIED_PILOT_ORDER_ID":"","UNIFIED_FULL_RELEASE":""}):
                with self.assertRaises(Hold):
                    release_scope()
            with patch.dict(os.environ,{"UNIFIED_PILOT_ORDER_ID":"123","UNIFIED_FULL_RELEASE":"confirmed"}):
                with self.assertRaises(Hold):
                    release_scope()
        def correction_fixture(self,prepaid_date=None):
            before={"key":"product:1","name":"TEST","tax_symbol":"23","quantity":1,
                    "unit_net_price":1000,"net_price":1000,"tax_price":230,"gross_price":1230,"flat_rate_tax_symbol":"5.5"}
            c={"email":"test@example.invalid","billingAddress":{"firstName":"Test","lastName":"One","address1":"A 1","zip":"00-001","city":"Warszawa"}}
            original={"uuid":str(uuid4()),"number":"1/TEST","client_id":42,"currency":"PLN"}
            record={"invoice_uuid":original["uuid"],"invoice_number":original["number"],"invoice_rows":[before],
                    "shopify_rows":[before],"sale_ids":["sale1"],"shopify_updated_at":"2026-12-08T10:00:00Z","indexed_correction_uuids":[]}
            target=dict(record,invoice_rows=[],shopify_rows=[],sale_ids=["sale1","sale2"],recipient_digest=recipient_digest(c))
            if prepaid_date:
                target.update(correction_preserve_totals=True,refund_paid_date=prepaid_date,
                              shipping_vat_roundings={})
            self.j.seed("123",record)
            op=self.j.reserve("123",0,"correction",target)
            doc={"uuid":self.uid,"number":"1/KOR/TEST","corrected_invoice_number":"1/TEST",
                 "notes":"PSIELAPKI Shopify 123 operation "+op,"status":"draft","client_id":42,"currency":"PLN",
                 "gross_price":-1230,"net_price":-1000,"tax_price":-230,
                 "services":[dict(before,group="1",correction=False),
                             dict(before,group="1",correction=True,quantity=0,net_price=0,tax_price=0,gross_price=0)]}
            return op,original,record,target,doc,c
        def test_consumer_refund_is_settled_before_email(self):
            op,original,record,target,doc,c=self.correction_fixture()
            bind_correction(self.j,op,self.uid)
            zero={"shopMoney":{"amount":"0.00","currencyCode":"PLN"}}
            order={"displayFinancialStatus":"REFUNDED","netPaymentSet":zero,"currentTotalPriceSet":zero}
            day="2026-12-09"
            doc.update(paid_price=0,left_to_pay=-1230,paid_date=None)
            api=Mock()
            api.get.side_effect=lambda *a,**k:dict(doc)
            def amount(uid,value):
                self.assertEqual(value,-1230)
                doc.update(paid_price=value,left_to_pay=0)
            def post(path,body):
                if path.endswith("/paid.json"):
                    doc.update(status="paid",paid_date=day)
                else:
                    settle_correction_refund_readback(doc,day)
            api.set_correction_refund_amount.side_effect=amount
            api.post.side_effect=post
            index=({"1/TEST":[(self.uid,"1/KOR/TEST","1/TEST")]},{"1/KOR/TEST":[self.uid]})
            with patch(__name__+".consumer_release",return_value=True),patch(__name__+".confirmed_correction_refund_date",return_value=day),patch(__name__+".correction_index",return_value=index),patch(__name__+".verify_effective",return_value=original),patch(__name__+".correction_plan",return_value=({},target)),patch(__name__+".fresh_order"),patch(__name__+".invoice_identity",return_value={("same",)}),patch(__name__+".order_identity",return_value={("same",)}):
                self.assertEqual(resume_correction(api,self.j,self.e,"123",order,c,"business",pending_correction(self.j,"123")),"waiting_reconcile")
            self.assertEqual([x.args[0].rsplit("/",1)[-1] for x in api.post.call_args_list],
                             ["paid.json","deliver_via_email.json"])
            self.assertEqual(self.e.status(self.uid,"email"),"accepted")
        def test_prepaid_correction_resumes_after_paid_response_is_lost(self):
            day="2026-12-09"
            op,original,record,target,doc,c=self.correction_fixture(prepaid_date=day)
            bind_correction(self.j,op,self.uid)
            self.e.mark(self.uid,"refund_paid","reserved")
            doc.update(status="paid",paid_price=-1230,left_to_pay=0,paid_date=day)
            zero={"shopMoney":{"amount":"0.00","currencyCode":"PLN"}}
            order={"displayFinancialStatus":"REFUNDED","netPaymentSet":zero,"currentTotalPriceSet":zero}
            index=({"1/TEST":[(self.uid,"1/KOR/TEST","1/TEST")]},{"1/KOR/TEST":[self.uid]})
            api=Mock()
            api.get.return_value=doc
            with patch(__name__+".consumer_release",return_value=True),patch(__name__+".confirmed_correction_refund_date",return_value=day),patch(__name__+".correction_index",return_value=index),patch(__name__+".verify_effective",return_value=original),patch(__name__+".correction_plan",return_value=({},target)),patch(__name__+".fresh_order"),patch(__name__+".invoice_identity",return_value={("same",)}),patch(__name__+".order_identity",return_value={("same",)}):
                self.assertEqual(resume_correction(api,self.j,self.e,"123",order,c,"business",pending_correction(self.j,"123")),"waiting_reconcile")
            api.set_correction_refund_amount.assert_not_called()
            api.post.assert_called_once()
            self.assertTrue(api.post.call_args.args[0].endswith("/deliver_via_email.json"))
        def test_correction_draft_resume_without_duplicate(self):
            op,original,record,target,doc,c=self.correction_fixture()
            bind_correction(self.j,op,self.uid)
            with self.assertRaises(Hold):
                bind_correction(self.j,op,str(uuid4()))
            api=Mock()
            api.get.side_effect=lambda *a,**k:dict(doc)
            order={"displayFinancialStatus":"PAID"}
            index=({"1/TEST":[(self.uid,"1/KOR/TEST","1/TEST")]},{"1/KOR/TEST":[self.uid]})
            with patch(__name__+".consumer_release",return_value=False),patch(__name__+".correction_index",return_value=index),patch(__name__+".verify_effective",return_value=original),patch(__name__+".correction_plan",return_value=({},target)),patch(__name__+".fresh_order"),patch(__name__+".invoice_identity",return_value={("same",)}),patch(__name__+".order_identity",return_value={("same",)}):
                self.assertEqual(resume_correction(api,self.j,self.e,"123",order,c,"business",pending_correction(self.j,"123")),"waiting_correction_finalization")
                self.assertEqual(self.j.state("123")[0],0)
                doc["status"]="sent"
                j=Journal(str(self.j.path))
                self.assertEqual(resume_correction(api,j,Effects(j),"123",order,c,"business",pending_correction(j,"123")),"waiting_reconcile")
                self.assertEqual(j.state("123")[0],1)
                self.assertIsNone(pending_correction(j,"123"))
                api.post.assert_called_once()
                self.assertTrue(api.post.call_args.args[0].endswith("/deliver_via_email.json"))
        def test_unbound_correction_never_reposted(self):
            self.correction_fixture()
            api=Mock()
            with self.assertRaisesRegex(Hold,"uncertain_document_operation"):
                resume_correction(api,self.j,self.e,"123",{},{},"business",pending_correction(self.j,"123"))
            api.post.assert_not_called()
        def test_correction_wrong_flat_rate_blocks_delivery(self):
            op,original,record,target,doc,c=self.correction_fixture()
            doc["services"][1]["flat_rate_tax_symbol"]=None
            with self.assertRaisesRegex(Hold,"correction_flat_rate"):
                verify_correction_readback(doc,self.uid,doc["notes"],record,target,original)
        def test_production_key_selection(self):
            with patch.dict(os.environ,{"UNIFIED_RELEASE_PROFILE":"paid-consumer","UNIFIED_FULL_RELEASE":"confirmed",
                     "INFAKT_PRODUCTION_API_KEY":"synthetic-production","INFAKT_API_KEY":"synthetic-sandbox"}):
                self.assertEqual(production_key(),"synthetic-production")
                with patch.dict(os.environ,{"INFAKT_PRODUCTION_API_KEY":""}):
                    with self.assertRaises(Hold):
                        production_key()
        def test_company_without_nip_uses_personal_buyer(self):
            order={"id":"gid://shopify/Order/123"}
            client={"billingAddress":{"company":"Test Studio","firstName":"Test","lastName":"Buyer"}}
            with patch(__name__+".consumer_release",return_value=True),patch(__name__+".fetch_order_snapshot",return_value=(order,client)):
                _,normalized=read_order("123")
                self.assertEqual(normalized["billingAddress"]["company"],"")
                self.assertEqual(client["billingAddress"]["company"],"Test Studio")
                consumer_guard(normalized)
                for with_nip in (
                    dict(client,customAttributes=[{"key":"NIP","value":"1234563218"}]),
                    {"billingAddress":{"company":"Test Studio NIP: 123-456-32-18"}},
                    {"billingAddress":{"company":"Test Studio NIP: 123"}}):
                    with patch(__name__+".fetch_order_snapshot",return_value=(order,with_nip)):
                        _,normalized=read_order("123")
                        self.assertEqual(normalized,with_nip)
                        with self.assertRaisesRegex(Hold,"business_document_manual_review"):
                            consumer_guard(normalized)
        def test_consumer_release_guard(self):
            with patch.dict(os.environ,{"UNIFIED_RELEASE_PROFILE":"paid-consumer","UNIFIED_FULL_RELEASE":"confirmed"}):
                self.assertTrue(consumer_release())
                consumer_guard({"billingAddress":{},"customAttributes":[]})
                for client,doc in [
                    ({"billingAddress":{"company":"TEST"}},None),
                    ({"customAttributes":[{"key":"NIP","value":"1234563218"}]},None),
                    ({},{"client_tax_code":"1234563218"})]:
                    with self.assertRaisesRegex(Hold,"business_document_manual_review"):
                        consumer_guard(client,doc)
        def test_live_disabled(self):
            with patch.dict(os.environ,{"UNIFIED_MODE":"preview"}):
                with self.assertRaises(Hold):
                    live_config()
        def test_wrong_recipient_no_post(self):
            api=Mock()
            with self.assertRaises(Hold):
                deliver(api,self.e,self.uid,"original",{"uuid":self.uid,"client_email":"other@example.invalid"},
                    {"email":"test@example.invalid","billingAddress":{}},{"displayFinancialStatus":"PENDING"},"business",True,"123")
            api.post.assert_not_called()
        def test_email_once_paid_pending(self):
            api=Mock()
            doc={"uuid":self.uid,"client_email":"test@example.invalid"}
            c={"email":"test@example.invalid","billingAddress":{}}
            for _ in range(2):
                self.assertEqual(deliver(api,self.e,self.uid,"original",doc,c,{"displayFinancialStatus":"PENDING"},"business",True,"123"),"complete")
            api.post.assert_called_once()
        def test_business_ksef_then_email_once(self):
            api=Mock()
            doc={"uuid":self.uid,"client_tax_code":"1234563218","client_email":"test@example.invalid","ksef_data":None}
            c={"email":"test@example.invalid","billingAddress":{"company":"TEST"}}
            order={"displayFinancialStatus":"PENDING"}
            api.get.return_value={"status":None}
            self.assertEqual(deliver(api,self.e,self.uid,"original",doc,c,order,"business",True,"123"),"waiting_ksef")
            api.post.assert_called_once_with("/ksef2/documents/"+self.uid+"/send.json",{})
            api.get.return_value={"status":"sent"}
            self.assertEqual(deliver(api,self.e,self.uid,"original",doc,c,order,"business",True,"123"),"waiting_ksef")
            self.assertEqual(api.post.call_count,1)
            api.get.return_value={"status":"success","ksef_number":"TEST-KSEF"}
            for _ in range(2):
                self.assertEqual(deliver(api,self.e,self.uid,"original",doc,c,order,"business",True,"123"),"complete")
            self.assertEqual(api.post.call_count,2)
            self.assertEqual(api.post.call_args.args[0],"/invoices/"+self.uid+"/deliver_via_email.json")
        def test_ksef_error_blocks_email(self):
            api=Mock()
            api.get.return_value={"status":"error"}
            with self.assertRaisesRegex(Hold,"ksef_error"):
                deliver(api,self.e,self.uid,"correction",{"uuid":self.uid,"client_tax_code":"1234563218"},
                    {"email":"test@example.invalid","billingAddress":{}},{"displayFinancialStatus":"PENDING"},"business",True,"123")
            api.post.assert_not_called()
        def test_consumer_correction_email_only(self):
            api=Mock()
            doc={"uuid":self.uid,"client_email":"test@example.invalid"}
            c={"email":"test@example.invalid","billingAddress":{}}
            self.assertEqual(deliver(api,self.e,self.uid,"correction",doc,c,{},"business",True,"123"),"complete")
            api.get.assert_not_called()
            self.assertEqual(api.post.call_args.args[0],"/corrective_invoices/"+self.uid+"/deliver_via_email.json")
        def test_missing_email_requires_binding(self):
            c={"email":"test@example.invalid"}
            self.assertEqual(verified_recipient({},c,recipient_digest(c)),c["email"])
            with self.assertRaises(Hold):
                verified_recipient({},c)
            with self.assertRaises(Hold):
                verified_recipient({},{"email":"changed@example.invalid"},recipient_digest(c))
        def test_payment_balance_inconsistent(self):
            d={"status":"paid","paid_date":"2026-12-08","gross_price":2460,"paid_price":0,"left_to_pay":2460}
            self.assertFalse(payment_confirmed(d,"2026-12-08"))
            d.update(paid_price=2460,left_to_pay=0)
            self.assertTrue(payment_confirmed(d,"2026-12-08"))
        def test_same_total_distinct_address(self):
            api=Mock()
            row={"uuid":self.uid,"gross_price":12300}
            c={"billingAddress":{"firstName":"Test","lastName":"One","address1":"A 1","zip":"00-001","city":"Warszawa"}}
            api.get.return_value=dict(row,client_company_name="Test Two",client_street="B 2",client_post_code="00-001",client_city="Warszawa")
            self.assertFalse(possible_duplicate(api,row,"123",12300,c))
            api.get.return_value["client_street"]="A 1"
            self.assertTrue(possible_duplicate(api,row,"123",12300,c))
        def test_known_ksef_422(self):
            response=Mock(status_code=422)
            response.json.return_value={"errors":[KSEF_NOT_REQUESTED]}
            self.assertEqual(decode_ksef_response(response),{"status":"not_sent"})
            response.json.return_value={"errors":["integration inactive"]}
            with self.assertRaisesRegex(Hold,"ksef_422_unrecognized"):
                decode_ksef_response(response)
        def test_ksef_accepted_then_missing_blocks(self):
            api=Mock()
            doc={"uuid":self.uid,"client_tax_code":"1234563218","ksef_data":None}
            c={"email":"test@example.invalid","billingAddress":{"company":"TEST"}}
            order={"displayFinancialStatus":"PENDING"}
            self.e.mark(self.uid,"ksef","accepted")
            api.get.return_value={"status":"not_sent"}
            with self.assertRaisesRegex(Hold,"ksef_status_changed"):
                deliver(api,self.e,self.uid,"original",doc,c,order,"business",True,"123")
            api.post.assert_not_called()
        def test_unknown_ksef_state_blocks(self):
            api=Mock()
            api.get.return_value={}
            with self.assertRaisesRegex(Hold,"ksef_unsent_not_verified"):
                deliver(api,self.e,self.uid,"original",{"uuid":self.uid,"client_tax_code":"1234563218","ksef_data":None},
                    {"email":"test@example.invalid","billingAddress":{}},{"displayFinancialStatus":"PENDING"},"business",True,"123")
            api.post.assert_not_called()
    with patch("requests.sessions.Session.request",side_effect=AssertionError("network forbidden")):
        result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Test))
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("UNIFIED EFFECT TESTS OK; NO REMOTE WRITES")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-test",action="store_true")
    g.add_argument("--once",action="store_true")
    a=p.parse_args()
    if a.self_test:
        self_test()
    else:
        # Fail closed before any live batch if local no-network tests regress.
        self_test()
        batch()

