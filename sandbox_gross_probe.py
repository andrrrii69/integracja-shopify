"""Sandbox-only experimental gross pricing probe. Not production code."""
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
import requests

BASE="https://api.sandbox-infakt.pl/api/v3"
MARKER="PSIELAPKI SANDBOX GROSS PROBE V1"

def require(ok, msg):
    if not ok:
        raise ValueError(msg)

def main():
    require(sys.argv[1:]==["--probe-gross"],"Explicit --probe-gross required")
    require(os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl","Sandbox only")
    require(bool(os.getenv("INFAKT_API_KEY")),"Missing sandbox key")
    headers={"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],"Accept":"application/json","Content-Type":"application/json"}
    def call(method,path,**kwargs):
        r=requests.request(method,BASE+path,headers=headers,timeout=25,allow_redirects=False,**kwargs)
        print("GROSS PROBE",method,path,"HTTP",r.status_code,flush=True)
        return r
    # Sandbox test invoice from the previously verified experiment.
    orig=call("GET","/invoices/2f917ff6-7d35-489a-97f6-f69bf0316e24.json")
    require(orig.status_code==200,"Original sandbox test invoice unavailable")
    original=orig.json()
    require(original.get("client_id") and Decimal(str(original.get("gross_price")))==30750
            and {x.get("name") for x in original.get("services",[])}=={"TEST Szelki","TEST Smycz"},
            "Unexpected sandbox original")
    listed=call("GET","/invoices.json",params={"limit":100})
    require(listed.status_code==200,"Cannot check previous probe")
    data=listed.json()
    rows=data if isinstance(data,list) else data.get("entities",data.get("items"))
    require(isinstance(rows,list) and len(rows)<100,"Cannot verify complete small sandbox list")
    for item in rows:
        ident=str(uuid.UUID(item["uuid"]))
        r=call("GET","/invoices/"+ident+".json")
        require(r.status_code==200,"Cannot check existing document")
        doc=r.json()
        if doc.get("notes")==MARKER or any(s.get("name","").startswith("TEST GROSS PROBE") for s in doc.get("services",[])):
            print("GROSS PROBE ALREADY EXISTS; do not create again",flush=True)
            print("EXISTING UUID:",ident,flush=True)
            return 0
    today=datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
    # Candidate fields: gross_price, net_price, tax_price and unit_gross_price.
    # This is an experiment, not a claim that the API accepts these fields.
    services=[{"name":"TEST GROSS PROBE A","quantity":1,"tax_symbol":"23",
               "unit_net_price":93,"unit_gross_price":115,"net_price":93,
               "tax_price":22,"gross_price":115,"flat_rate_tax_symbol":"5.5"},
              {"name":"TEST GROSS PROBE B","quantity":2,"tax_symbol":"23",
               "unit_net_price":93,"unit_gross_price":115,"net_price":187,
               "tax_price":43,"gross_price":230,"flat_rate_tax_symbol":"5.5"}]
    payload={"invoice":{"kind":"vat","sale_type":"merchandise","status":"draft",
        "sell_date":today,"issue_date":today,"payment_due_date":today,
        "payment_method":"payu","currency":"PLN","client_id":original["client_id"],
        "notes":MARKER,"services":services}}
    r=call("POST","/invoices.json",json=payload)
    if r.status_code not in (200,201):
        print("GROSS PROBE REJECTED OR UNVERIFIED; inspect sandbox before retry",flush=True)
        try:
            for field in ("errors","invoice_errors"):
                if field in r.json():
                    print("VALIDATION:",str(r.json()[field])[:1500],flush=True)
        except ValueError:
            pass
        return 1
    ident=str(uuid.UUID(r.json()["uuid"]))
    print("GROSS PROBE UUID:",ident,flush=True)
    r=call("GET","/invoices/"+ident+".json")
    require(r.status_code==200,"Readback failed; do not retry")
    doc=r.json()
    fields=("name","quantity","unit_net_price","unit_gross_price","net_price","tax_price","gross_price")
    print("GROSS PROBE LINES:",[{k:s.get(k) for k in fields} for s in doc.get("services",[])],flush=True)
    print("GROSS PROBE TOTAL:",doc.get("gross_price"),"EXPECTED: 345",flush=True)
    actual={s["name"]:Decimal(str(s.get("gross_price"))) for s in doc.get("services",[])}
    if Decimal(str(doc.get("gross_price")))==345 and actual=={"TEST GROSS PROBE A":115,"TEST GROSS PROBE B":230}:
        print("GROSS PROBE EXACT: invoice candidate works; corrections still need separate test",flush=True)
    else:
        print("GROSS PROBE MISMATCH: candidate fields did not preserve exact line gross",flush=True)
    return 0

if __name__=="__main__":
    try:
        sys.exit(main())
    except (ValueError,TypeError,KeyError,ArithmeticError,requests.RequestException) as exc:
        print("GROSS PROBE STOP; inspect sandbox; no automatic retry:",type(exc).__name__,flush=True)
        sys.exit(1)
