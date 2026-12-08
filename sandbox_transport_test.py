"""One-time sandbox transport test. No production calls, real order data or KSeF submission.
Enter an email address belonging to the operator, not a customer's address.
Every POST is recorded durably before sending. Never rerun uncertain writes.
"""
import argparse
import getpass
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import requests
from collections import Counter
from corrections import plan
from historical_baselines import service,signature,replay_one
from historical_balances_check import amounts

BASE="https://api.sandbox-infakt.pl/api/v3"
ROOT=Path("/var/data")
MARKER="PSIELAPKI TEST TRANSPORT V1"
def require(ok,reason):
    if not ok:
        raise RuntimeError(reason)

def run(resume, delivery_only):
    require(os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl" and os.getenv("UNIFIED_MODE","preview")=="preview" and os.getenv("CORRECTIONS_MODE")=="preview","Sandbox preview required")
    require(ROOT.is_mount() and bool(os.getenv("INFAKT_API_KEY")),"Persistent disk and sandbox key required")
    marker=ROOT/"sandbox-transport-v1.sqlite3"
    require(resume == marker.is_file() and not marker.is_symlink(),"Unexpected test journal state; do not repeat")
    require(not delivery_only or resume,"Delivery-only requires existing sandbox journal")
    recipient=getpass.getpass("Your own test inbox (hidden, no customer address): ").strip()
    require(bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",recipient)),"Invalid test inbox")
    require(input("Send two synthetic sandbox documents to your own inbox? Type TEST: ").strip()=="TEST","Not authorized")
    if not resume:
        fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        os.close(fd)
    db=sqlite3.connect(marker)
    db.execute("PRAGMA synchronous=FULL")
    if not resume:
        db.execute("CREATE TABLE operations (name TEXT PRIMARY KEY,status TEXT NOT NULL,uuid TEXT)")
        db.commit()
    else:
        history={name:(status,uid) for name,status,uid in db.execute("SELECT name,status,uuid FROM operations")}
        require(history.get("create")==("verified","e5ee2452-ff6e-4f0d-b1b1-fcfaaba7eb77") and
                set(history)<= {"create","paid"} and
                ("paid" not in history or history["paid"][0] in ("accepted","verified")),
                "Unexpected journal history; no writes permitted")
    session=requests.Session()
    session.headers.update({"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],"Accept":"application/json"})
    def get(path):
        r=session.get(BASE+path,timeout=25,allow_redirects=False)
        require(r.status_code==200,"GET HTTP "+str(r.status_code))
        return r.json()
    def post(name,path,body):
        db.execute("INSERT INTO operations VALUES(?,'reserved',NULL)",(name,))
        db.commit()
        r=session.post(BASE+path,json=body,timeout=25,allow_redirects=False)
        print("TRANSPORT",name,"HTTP",r.status_code,flush=True)
        require(r.status_code in (200,201,202,204),"POST not confirmed; inspect sandbox")
        result=r.json() if r.content.strip() else {}
        require(isinstance(result,dict),"Unexpected response")
        db.execute("UPDATE operations SET status='accepted',uuid=? WHERE name=?",(result.get("uuid") or result.get("invoice_task_reference_number"),name))
        db.commit()
        return result
    def mark(name):
        db.execute("UPDATE operations SET status='verified' WHERE name=?",(name,))
        db.commit()
    def checked_inbox(doc):
        stored=doc.get("client_email")
        if not stored:
            require(str(doc.get("client_id","")).isdecimal(),"Missing client id")
            c=get("/clients/"+str(doc["client_id"])+".json")
            require(str(c.get("id"))==str(doc["client_id"]),"Client id mismatch")
            stored=c.get("email")
        # The fixture has no real customer data. Test the documented explicit
        # recipient parameter even if the sandbox does not save client_email.
        print("TRANSPORT STORED EMAIL:", "matches" if isinstance(stored,str) and stored.casefold()==recipient.casefold() else ("different" if stored else "missing"),flush=True)
        require(not doc.get("client_tax_code"),"Unexpected tax id")
    today=datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
    def rows(q):
        return [{"key":"product:1","name":"TEST PSIELAPKI TRANSPORT","quantity":q,"unit_net_price":1000,"net_price":1000*q,"tax_price":230*q,"gross_price":1230*q,"tax_symbol":"23","flat_rate_tax_symbol":"5.5"}]
    body={"invoice":{"kind":"vat","sale_type":"merchandise","status":"issued",
        "sell_date":today,"issue_date":today,"payment_due_date":today,
        "payment_method":"payu","currency":"PLN","notes":MARKER,
        "client_first_name":"Test","client_last_name":"Transportowy","client_company_name":"Test Transportowy",
        "client_street":"Testowa 1","client_city":"Warszawa","client_post_code":"00-001",
        "client_country":"PL","client_business_activity_kind":"private_person","client_email":recipient,
        "services":[{k:v for k,v in r.items() if k!="key"} for r in rows(2)]},"send_to_ksef":False}
    if resume:
        uid="e5ee2452-ff6e-4f0d-b1b1-fcfaaba7eb77"
        print("TRANSPORT REUSING ORIGINAL; NO NEW ORIGINAL",flush=True)
    else:
        result=post("create","/invoices.json",body)
        uid=str(uuid.UUID(result["uuid"]))
    print("TRANSPORT ORIGINAL UUID",uid,flush=True)
    path="/invoices/"+uid+".json"
    doc=get(path)
    require(doc.get("uuid")==uid and doc.get("notes")==MARKER and doc.get("currency")=="PLN" and amounts(doc)==(2460,2000,460),"Original mismatch")
    require(not doc.get("client_tax_code"),"Unexpected tax id")
    expected=rows(2)
    flat=[r.get("flat_rate_tax_symbol") for r in doc["services"]]
    require(flat in (["5.5"],[None]),"Unexpected flat rate")
    if flat==[None]:
        for r in expected:
            r.pop("flat_rate_tax_symbol")
    require(Counter(map(signature,map(service,doc["services"])))==Counter(map(signature,expected)),"Original line mismatch")
    mark("create")
    print("TRANSPORT ORIGINAL VERIFIED; FLAT RATE:",flat,flush=True)
    checked_inbox(doc)
    print("TRANSPORT EXPLICIT OPERATOR RECIPIENT; SYNTHETIC DOCUMENT ONLY",flush=True)
    already_requested=resume and "paid" in history
    payment_day="2026-12-08" if already_requested else today
    require(not delivery_only or already_requested,"Delivery-only requires accepted payment request")
    if already_requested:
        print("TRANSPORT REUSING PAYMENT REQUEST; NO REPEATED POST",flush=True)
    else:
        require(not doc.get("paid_date") and doc.get("status")!="paid" and str(doc.get("paid_price") or 0) in ("0","0.0"),"Original already paid; inspect before proceeding")
        post("paid","/async/invoices/"+uid+"/paid.json",{"paid_date":payment_day})
    def numeric(v):
        if v is None or isinstance(v,bool):
            return None
        try:
            n=Decimal(str(v))
            return n if n.is_finite() else None
        except (InvalidOperation,ValueError):
            return None
    payment_verified=False
    for i in range(1 if delivery_only else 12):
        doc=get(path)
        # Raw v3 amounts are in grosze. left_to_pay is the documented
        # balance field; paid_price is not present in every response.
        balance=numeric(doc.get("left_to_pay"))
        paid=numeric(doc.get("paid_price"))
        date_ok=doc.get("paid_date")==payment_day
        balance_ok=(balance==0 and (paid is None or paid==2460)) if balance is not None else paid==2460
        if date_ok and doc.get("status")=="paid" and balance_ok:
            mark("paid")
            payment_verified=True
            print("TRANSPORT PAID VERIFIED",flush=True)
            break
        if not delivery_only:
            time.sleep(2)
    else:
        print("TRANSPORT PAYMENT READBACK:",{k:doc.get(k) for k in ("status","paid_date","paid_price","gross_price","left_to_pay")},flush=True)
        require(delivery_only and date_ok and doc.get("status")=="paid","Payment not verified; no repeated POST")
        print("TRANSPORT PAYMENT BALANCE UNVERIFIED; SANDBOX DELIVERY TEST ONLY; PAYMENT NOT MARKED VERIFIED",flush=True)
    email={"print_type":"original","locale":"pl","recipient":recipient,"send_copy":False}
    checked_inbox(doc)
    post("email_original","/invoices/"+uid+"/deliver_via_email.json",email)
    print("TRANSPORT ORIGINAL EMAIL ACCEPTED (check inbox)",flush=True)
    target=rows(1)
    if flat==[None]:
        for r in target:
            r.pop("flat_rate_tax_symbol")
    correction=plan(doc,expected,target)
    correction["corrective_invoice"]["notes"]=MARKER+" CORRECTION"
    correction["send_to_ksef"]=False
    c=post("correction","/corrective_invoices.json",correction)
    cid=str(uuid.UUID(c["uuid"]))
    print("TRANSPORT CORRECTION UUID",cid,flush=True)
    cp="/corrective_invoices/"+cid
    cd=get(cp+".json")
    require(cd.get("uuid")==cid and cd.get("corrected_invoice_number")==doc["number"] and cd.get("client_id")==doc["client_id"] and amounts(cd)==(-1230,-1000,-230),"Correction mismatch")
    require(Counter(map(signature,replay_one(expected,cd)))==Counter(map(signature,target)),"Correction readback mismatch")
    mark("correction")
    checked_inbox(cd)
    post("email_correction",cp+"/deliver_via_email.json",email)
    print("TRANSPORT CORRECTION EMAIL ACCEPTED (check inbox)",flush=True)
    # Probe the GET contract only. Never submit synthetic documents to KSeF.
    for u in (uid,cid):
        r=session.get(BASE+"/ksef2/documents/"+u+"/status.json",timeout=25,allow_redirects=False)
        fields={}
        if r.status_code==200:
            d=r.json()
            fields={"status":d.get("status"),"has_number":bool(d.get("ksef_number")),"has_request":bool(d.get("request_uuid"))}
        print("TRANSPORT KSEF STATUS GET",r.status_code,fields,flush=True)
    print("TRANSPORT DONE; SANDBOX ONLY; EMAIL ACCEPTANCE IS NOT DELIVERY; KSEF SUBMISSION NOT TESTED",flush=True)
    print("TRANSPORT PAYMENT BALANCE VERIFIED:",payment_verified,flush=True)
    db.close()

if __name__=="__main__":
    p=argparse.ArgumentParser()
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--run-sandbox-transport",action="store_true")
    g.add_argument("--resume-sandbox-transport",action="store_true")
    g.add_argument("--resume-delivery-only",action="store_true")
    a=p.parse_args()
    try:
        run(a.resume_sandbox_transport or a.resume_delivery_only,a.resume_delivery_only)
    except Exception as e:
        print("TRANSPORT STOP:",type(e).__name__,str(e) if isinstance(e,RuntimeError) else "",flush=True)
        print("DO NOT REPEAT OR REMOVE TEST JOURNAL; INSPECT SANDBOX",flush=True)
        raise SystemExit(1)
