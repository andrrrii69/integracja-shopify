"""Final transport preflight. Production GET only; one synthetic sandbox
invoice to verify the paid_price-at-creation path. No email or KSeF POST.
Never rerun a reserved sandbox write. No production activation.
"""
import argparse
import getpass
import os
import sqlite3
import time
import uuid
import warnings
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from fiscal_guard import ReadAPI
from unified_worker import payment_confirmed
from historical_balances_check import amounts

ROOT=Path("/var/data")
SANDBOX="https://api.sandbox-infakt.pl/api/v3"
MARKER="PSIELAPKI TEST PAID AT CREATE V1"
def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def production_read():
    with warnings.catch_warnings():
        warnings.simplefilter("error",getpass.GetPassWarning)
        key=getpass.getpass("Production inFakt key (hidden; GET only): ").strip()
    api=ReadAPI(key)
    sample=api.get("/invoices/bcf3ed11-bb71-4727-a565-7ec1cab1c94e.json")
    require(sample.get("uuid")=="bcf3ed11-bb71-4727-a565-7ec1cab1c94e","Unexpected sample identity")
    print("PRODUCTION EXISTING PAID BALANCE:",payment_confirmed(sample,sample.get("paid_date")),flush=True)
    def status(doc,label):
        uid=str(uuid.UUID(str(doc["uuid"])))
        r=api.session.get("https://api.infakt.pl/api/v3/ksef2/documents/"+uid+"/status.json",timeout=25,allow_redirects=False)
        d={}
        if r.status_code==200:
            d=r.json()
        print("PRODUCTION KSEF",label,"HTTP",r.status_code,
              "status_present",isinstance(d,dict) and "status" in d,
              "status",d.get("status") if isinstance(d,dict) else None,
              "has_number",bool(d.get("ksef_number")) if isinstance(d,dict) else False,
              "has_request",bool(d.get("request_uuid")) if isinstance(d,dict) else False,
              "document_ksef_data_present","ksef_data" in doc,
              "document_ksef_data_nonempty",bool(doc.get("ksef_data")),flush=True)
    status(sample,"consumer_or_existing")
    # Search bounded recent invoices for a genuine NIP document. Never print NIP,
    # customer name, address, document number, or KSeF number.
    found=False
    for offset in range(0,200,10):
        d=api.get("/invoices.json",{"limit":10,"offset":offset})
        rows=d if isinstance(d,list) else d.get("entities",d.get("items"))
        require(isinstance(rows,list),"Unexpected list response")
        if not rows:
            break
        for row in rows:
            if not (row.get("client_tax_code") or row.get("client_company_name") or row.get("ksef_data") or row.get("ksef_number")):
                continue
            uid=str(uuid.UUID(str(row["uuid"])))
            doc=api.get("/invoices/"+uid+".json")
            if doc.get("client_tax_code"):
                status(doc,"NIP")
                found=True
                break
        if found:
            break
    if not found:
        print("PRODUCTION KSEF NIP SAMPLE NOT FOUND IN BOUNDED LIST",flush=True)
    print("PRODUCTION GET ONLY COMPLETE",flush=True)

def sandbox_paid():
    require(ROOT.is_mount() and os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl" and
            os.getenv("UNIFIED_MODE","preview")=="preview" and os.getenv("CORRECTIONS_MODE")=="preview",
            "Sandbox preview required")
    session=requests.Session()
    session.headers.update({"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],"Accept":"application/json"})
    path=ROOT/"sandbox-paid-at-create-v1.sqlite3"
    require(not path.is_symlink(),"Unsafe journal")
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    os.close(fd)
    with sqlite3.connect(path,timeout=10) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS operations (name TEXT PRIMARY KEY,uuid TEXT,status TEXT)")
        db.commit()
        def reserve(name):
            db.execute("INSERT INTO operations VALUES(?,NULL,'reserved')",(name,))
            db.commit()
        def accept(name,uid):
            db.execute("UPDATE operations SET uuid=?,status='accepted' WHERE name=?",(uid,name))
            db.commit()
        def get(uid):
            r=session.get(SANDBOX+"/invoices/"+uid+".json",timeout=25,allow_redirects=False)
            require(r.status_code==200,"Sandbox GET failed")
            d=r.json()
            require(d.get("uuid")==uid and d.get("notes")==MARKER and not d.get("client_tax_code") and
                    amounts(d)==(2460,2000,460),"Sandbox fixture mismatch")
            return d
        old=db.execute("SELECT uuid,status FROM operations WHERE name='create'").fetchone()
        if old:
            require(old[0] and old[1]=="accepted","Uncertain creation; inspect sandbox")
            uid=str(uuid.UUID(old[0]))
            print("SANDBOX EXISTING FIXTURE REUSED",flush=True)
        else:
            day=datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
            body={"invoice":{"kind":"vat","sale_type":"merchandise","status":"issued",
                  "sale_date":day,"invoice_date":day,"payment_date":day,"payment_method":"payu",
                  "currency":"PLN","paid_price":2460,"notes":MARKER,
                  "client_first_name":"Test","client_last_name":"Saldo","client_company_name":"Test Saldo",
                  "client_street":"Testowa 1","client_city":"Warszawa","client_post_code":"00-001",
                  "client_country":"PL","client_business_activity_kind":"private_person",
                  "services":[{"name":"TEST PSIELAPKI PAID","quantity":2,"unit_net_price":1000,
                               "tax_symbol":"23","flat_rate_tax_symbol":"5.5"}]},"send_to_ksef":False}
            reserve("create")
            r=session.post(SANDBOX+"/invoices.json",json=body,timeout=25,allow_redirects=False)
            require(r.status_code==201,"Sandbox create HTTP "+str(r.status_code))
            uid=str(uuid.UUID(r.json()["uuid"]))
            accept("create",uid)
        d=get(uid)
        day=d["invoice_date"]
        print("SANDBOX CREATE READBACK:",{k:d.get(k) for k in ("status","paid_date","paid_price","gross_price","left_to_pay","invoice_date","payment_date")},flush=True)
        if not payment_confirmed(d,day) and d.get("paid_date") is None and d.get("status")!="paid":
            old=db.execute("SELECT status FROM operations WHERE name='paid'").fetchone()
            if old:
                print("SANDBOX PAYMENT ALREADY REQUESTED; GET ONLY",flush=True)
            else:
                reserve("paid")
                r=session.post(SANDBOX+"/async/invoices/"+uid+"/paid.json",json={"paid_date":day},timeout=25,allow_redirects=False)
                require(r.status_code in (200,201,202,204),"Sandbox payment HTTP "+str(r.status_code))
                accept("paid",None)
            for _ in range(10):
                d=get(uid)
                if payment_confirmed(d,day):
                    break
                time.sleep(2)
        print("SANDBOX FINAL READBACK:",{k:d.get(k) for k in ("status","paid_date","paid_price","gross_price","left_to_pay")},flush=True)
        print("SANDBOX PAID AT CREATE PATH VERIFIED:",payment_confirmed(d,day),flush=True)
        print("SANDBOX FLAT RATE:",[s.get("flat_rate_tax_symbol") for s in d["services"]],flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--check",action="store_true",required=True)
    p.parse_args()
    require(os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl" and os.getenv("UNIFIED_MODE","preview")=="preview","Preview required")
    sandbox_paid()
    production_read()
    print("PREFLIGHT COMPLETE; NO PRODUCTION WRITES; KSEF SUBMISSION NOT TESTED",flush=True)
