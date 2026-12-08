"""Explicit one-time end-to-end SANDBOX test, with separate durable ledger.
Never call production inFakt, Shopify, email or KSeF.
A failed or interrupted run must be reconciled manually; never retry the POSTs.
"""
import json
import os
import sqlite3
import sys
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from corrections import plan
from historical_preview import proposal
from historical_baselines import replay_one, service, signature
from historical_balances_check import amounts
from invoice_ledger import Ledger

ROOT=Path("/var/data")
BASE="https://api.sandbox-infakt.pl/api/v3"
MARKER="PSIELAPKI SANDBOX E2E V1"
ORDER="900000000000001"
RESUME_UUID="3858cba7-b797-4b75-b4ab-8a4b996db77d"
def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def rows(q):
    return [] if q==0 else [{"key":"product:1","name":"TEST E2E V1 Szelki",
        "quantity":q,"unit_net_price":1000,"net_price":q*1000,
        "tax_price":q*230,"gross_price":q*1230,"tax_symbol":"23"}]

def same_rows(actual,expected):
    return Counter(map(signature,actual))==Counter(map(signature,expected))

def main():
    require(sys.argv[1:]==["--resume-sandbox-e2e",RESUME_UUID],"Explicit resume of the already created sandbox invoice required")
    require(os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl" and bool(os.getenv("INFAKT_API_KEY")),"Sandbox host and key required")
    require(os.getenv("CORRECTIONS_MODE","off")=="off","Corrections must remain off")
    require(ROOT.is_mount(),"Persistent disk required")
    headers={"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],"Accept":"application/json","Content-Type":"application/json"}
    def call(method,path,**kwargs):
        r=requests.request(method,BASE+path,headers=headers,timeout=25,allow_redirects=False,**kwargs)
        print("E2E",method,path,"HTTP",r.status_code,flush=True)
        require(r.status_code in ((200,) if method=="GET" else (200,201)),"Unexpected API status; do not retry writes")
        return r.json()
    def get_invoice(uid):
        d=call("GET","/invoices/"+str(uuid.UUID(uid))+".json")
        require(d.get("uuid")==uid,"Original UUID mismatch")
        return d
    def list_corrections():
        seen=set()
        found=[]
        for _ in range(100):
            d=call("GET","/corrective_invoices.json",params={"limit":10,"offset":len(found)})
            items=d if isinstance(d,list) else d.get("entities",d.get("items"))
            require(isinstance(items,list),"Unexpected correction list")
            if not items:
                return found
            ids=[str(uuid.UUID(x["uuid"])) for x in items]
            require(len(set(ids))==len(ids) and not seen.intersection(ids),"Repeated correction page")
            seen.update(ids)
            found.extend(items)
        raise RuntimeError("Correction pagination incomplete")
    seed=get_invoice("2f917ff6-7d35-489a-97f6-f69bf0316e24")
    require(seed.get("client_id") and {s.get("name") for s in seed.get("services",[])}=={"TEST Szelki","TEST Smycz"},"Unexpected test client")
    # Reuse only the invoice created in the interrupted first run.
    # A missing flat_rate_tax_symbol was observed in the sandbox readback.
    # This run tests VAT arithmetic and correction mechanics, NOT ryczalt.
    marker=ROOT/"sandbox-e2e-v1.started"
    require(marker.is_file() and not marker.is_symlink(),"Missing initial run marker")
    dbpath=ROOT/"sandbox-e2e-v1.sqlite3"
    require(dbpath.is_file() and not dbpath.is_symlink(),"Missing original test ledger")
    with sqlite3.connect("file:"+str(dbpath)+"?mode=ro",uri=True) as db:
        require(db.execute("SELECT COUNT(*) FROM invoice_state").fetchone()[0]==0 and
                db.execute("SELECT COUNT(*) FROM invoice_operations").fetchone()[0]==0,
                "Test ledger already contains operations; manual reconciliation required")
    inv_uuid=RESUME_UUID
    inv=get_invoice(inv_uuid)
    require(inv.get("client_id")==seed["client_id"] and inv.get("currency")=="PLN" and
            inv.get("number") and inv.get("notes")==MARKER,"Original metadata mismatch")
    initial=rows(3)
    actual=[service(s) for s in inv["services"]]
    require(all(s.get("flat_rate_tax_symbol") is None for s in inv["services"]),
            "Unexpected change to sandbox flat-rate field")
    require(same_rows(actual,initial) and amounts(inv)==(3690,3000,690),"Original line/totals mismatch")
    print("E2E ORIGINAL REUSED; NO NEW ORIGINAL INVOICE",flush=True)
    print("E2E FLAT RATE NULL IN SANDBOX; RYCZALT NOT VERIFIED",flush=True)
    known=set()
    prior_shop=initial
    sales=["initial"]
    def verify_remote_history():
        found=set()
        for d in list_corrections():
            if not d.get("corrected_invoice_number"):
                d=call("GET","/corrective_invoices/"+str(uuid.UUID(d["uuid"]))+".json")
            require(bool(d.get("corrected_invoice_number")),"Missing correction reference")
            if d["corrected_invoice_number"]==inv["number"]:
                found.add(str(uuid.UUID(d["uuid"])))
        require(found==known,"Unexpected remote correction history")
    verify_remote_history()
    # Reserve the one-time resume before seeding or issuing corrections.
    # Never remove either marker to repeat an uncertain run.
    resume_marker=ROOT/"sandbox-e2e-v1.resume.started"
    fd=os.open(resume_marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w") as f:
        f.write(inv_uuid)
        f.flush()
        os.fsync(f.fileno())
    dirfd=os.open(ROOT,os.O_RDONLY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)
    ledger=Ledger(str(dbpath))
    ledger.seed_verified(ORDER,inv_uuid,[dict(actual[0],key=initial[0]["key"])])
    for step,q,expected in [(1,2,-1230),(2,3,1230),(3,0,-3690)]:
        ledger=Ledger(str(ROOT/"sandbox-e2e-v1.sqlite3"))
        state=ledger.state(ORDER)
        before=json.loads(state["rows_json"])
        target=rows(q)
        new_sales=sales+["change-"+str(step)]
        preview=proposal({"invoice_rows":before,"shopify_rows":prior_shop,"sale_ids":sales},target,new_sales)
        require(preview["category"]=="proposal" and preview["gross_delta_grosze"]==expected,"Incorrect proposal")
        # Use the actual preview rows, not a separately calculated correction.
        merged={r["key"]:r for r in before}
        for r in preview["before"]:
            merged.pop(r["key"])
        for r in preview["after"]:
            merged[r["key"]]=r
        # Explicit sandbox-only omission. Production signatures remain strict.
        after=[{k:v for k,v in r.items() if k!="flat_rate_tax_symbol"} for r in merged.values()]
        require(same_rows(after,target),"Unexpected target")
        verify_remote_history()
        op=ledger.reserve(ORDER,state["revision"],after)
        require(bool(op),"Missing reservation")
        body=plan(inv,before,after)
        require(bool(body),"Missing correction payload")
        body["corrective_invoice"]["notes"]=MARKER+" operation "+op
        created=call("POST","/corrective_invoices.json",json=body)
        cid=str(uuid.UUID(created["uuid"]))
        print("E2E CORRECTION UUID:",cid,flush=True)
        require(cid not in known,"Duplicate correction UUID")
        doc=call("GET","/corrective_invoices/"+cid+".json")
        require(doc.get("uuid")==cid and doc.get("corrected_invoice_number")==inv["number"] and
                doc.get("client_id")==inv["client_id"] and doc.get("currency")=="PLN","Correction identity mismatch")
        require(amounts(doc)==(expected,expected//123*100,expected//123*23),"Correction amount mismatch")
        # Only confirm the ledger if the returned before/after lines prove the new state.
        print("E2E CORRECTION FLAT RATE FIELDS:",[r.get("flat_rate_tax_symbol") for r in doc.get("services",[])],flush=True)
        replayed=replay_one(before,doc)
        require(same_rows(replayed,after),"Correction service readback mismatch")
        known.add(cid)
        verify_remote_history()
        ledger.confirm_verified(op,cid,after)
        require(ledger.state(ORDER)["revision"]==step,"Incorrect revision")
        require(ledger.reserve(ORDER,step,after) is None,"Duplicate target not blocked")
        duplicate=proposal({"invoice_rows":after,"shopify_rows":target,"sale_ids":new_sales},target,new_sales)
        require(duplicate["category"]=="no_change","Duplicate event not blocked")
        print("E2E STEP",step,"VERIFIED; DELTA",expected,"DUPLICATE BLOCKED",flush=True)
        prior_shop=target
        sales=new_sales
    require(json.loads(ledger.state(ORDER)["rows_json"])==[],"Final balance not zero")
    verify_remote_history()
    print("E2E SUCCESS: 3690 - 1230 + 1230 - 3690 = 0; 3 VERIFIED CORRECTIONS",flush=True)

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("E2E STOP:",type(exc).__name__,str(exc) if type(exc) is RuntimeError else "",flush=True)
        print("DO NOT REPEAT OR REMOVE MARKER; inspect sandbox and reserved operation first",flush=True)
        sys.exit(1)
