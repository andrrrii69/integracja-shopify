"""One-time, sandbox-only probe of explicit consistent line totals.
No production writes, customer data, email or KSeF.
"""
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
import requests

BASE="https://api.sandbox-infakt.pl/api/v3"
MARKER="PSIELAPKI SANDBOX EXACT TOTAL V2"
PREFIX="TEST EXACT V2 "

def require(ok, message):
    if not ok:
        raise ValueError(message)

def main():
    require(sys.argv[1:]==["--probe-exact"],"Explicit --probe-exact required")
    require(os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl","Sandbox only")
    require(bool(os.getenv("INFAKT_API_KEY")),"Missing sandbox key")
    headers={"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],"Accept":"application/json","Content-Type":"application/json"}
    def call(method,path,**kwargs):
        r=requests.request(method,BASE+path,headers=headers,timeout=25,allow_redirects=False,**kwargs)
        print("EXACT V2",method,path,"HTTP",r.status_code,flush=True)
        if r.status_code not in ((200,) if method=="GET" else (200,201)):
            try:
                for k in ("errors","invoice_errors"):
                    if k in r.json():
                        print("VALIDATION:",str(r.json()[k])[:1000],flush=True)
            except ValueError:
                pass
            raise ValueError("API rejected or unverified; inspect sandbox before retry")
        return r.json()
    def read_invoice(uid):
        return call("GET","/invoices/"+str(uuid.UUID(uid))+".json")
    orig=read_invoice("2f917ff6-7d35-489a-97f6-f69bf0316e24")
    require(orig.get("client_id") and Decimal(str(orig.get("gross_price")))==30750
            and {s.get("name") for s in orig.get("services",[])}=={"TEST Szelki","TEST Smycz"},
            "Unexpected original sandbox test invoice")
    listing=call("GET","/invoices.json",params={"limit":100})
    items=listing if isinstance(listing,list) else listing.get("entities",listing.get("items"))
    require(isinstance(items,list) and len(items)<100,"Cannot verify small sandbox invoice list")
    for item in items:
        d=read_invoice(item["uuid"])
        if d.get("notes")==MARKER or any(s.get("name","").startswith(PREFIX) for s in d.get("services",[])):
            print("EXACT V2 ALREADY EXISTS; inspect sandbox; no additional writes",flush=True)
            return 0
    def line(label, net, tax, gross):
        require(net+tax==gross,"Invalid fixture")
        return {"name":PREFIX+label,"quantity":1,"tax_symbol":"23","unit_net_price":net,
                "net_price":net,"tax_price":tax,"gross_price":gross,"flat_rate_tax_symbol":"5.5"}
    rows=[line("A",1220,280,1500),line("B1",93,22,115),line("B2",93,22,115)]
    today=datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
    created=call("POST","/invoices.json",json={"invoice":{
        "kind":"vat","sale_type":"merchandise","status":"issued","sell_date":today,"issue_date":today,
        "payment_due_date":today,"payment_method":"payu","currency":"PLN","client_id":orig["client_id"],
        "notes":MARKER,"services":rows}})
    uid=str(uuid.UUID(created["uuid"]))
    print("EXACT V2 ORIGINAL UUID:",uid,flush=True)
    inv=read_invoice(uid)
    fields=("name","quantity","unit_net_price","net_price","tax_price","gross_price")
    actual=inv.get("services",[])
    print("EXACT V2 ORIGINAL LINES:",[{k:s.get(k) for k in fields} for s in actual],flush=True)
    print("EXACT V2 ORIGINAL GROSS:",inv.get("gross_price"),"EXPECTED: 1730",flush=True)
    def signature(s):
        return tuple(str(s[k]) if k=="name" else Decimal(str(s[k])) for k in fields)
    if (str(inv.get("uuid"))!=uid or not inv.get("number") or not inv.get("client_id") or
        Decimal(str(inv.get("gross_price")))!=1730 or sorted(map(signature,actual))!=sorted(map(signature,rows))):
        print("EXACT V2 ORIGINAL MISMATCH; stopping before corrections",flush=True)
        return 0
    print("EXACT V2 ORIGINAL OK",flush=True)
    before=list(rows)
    for step, label, expected_delta in [(1,"A",-1500),(2,"B1",-115)]:
        services=[]
        for i,s in enumerate(before,1):
            after=dict(s)
            if s["name"]==PREFIX+label:
                after.update(quantity=0,net_price=0,tax_price=0,gross_price=0)
            services.extend([dict(s,group=str(i),correction=False),
                             dict(after,group=str(i),correction=True)])
        c=call("POST","/corrective_invoices.json",json={"corrective_invoice":{
            "corrected_invoice_number":inv["number"],"client_id":inv["client_id"],
            "correction_reason":"other","invoice_date":today,"sale_date":inv.get("sale_date") or today,
            "payment_method":"payu","currency":"PLN","notes":MARKER+" CORRECTION "+str(step),
            "services":services}})
        cid=str(uuid.UUID(c["uuid"]))
        print("EXACT V2 CORRECTION UUID:",cid,flush=True)
        doc=call("GET","/corrective_invoices/"+cid+".json")
        print("EXACT V2 CORRECTION",step,"GROSS:",doc.get("gross_price"),"EXPECTED:",expected_delta,flush=True)
        if (doc.get("uuid")!=cid or doc.get("corrected_invoice_number")!=inv["number"] or
            Decimal(str(doc.get("gross_price")))!=expected_delta):
            print("EXACT V2 CORRECTION MISMATCH; stopping; do not retry",flush=True)
            return 0
        print("EXACT V2 CORRECTION",step,"OK",flush=True)
        before=[s for s in before if s["name"]!=PREFIX+label]
    print("EXACT V2 ALL CHECKS OK; remaining 115 grosze",flush=True)
    return 0

if __name__=="__main__":
    try:
        sys.exit(main())
    except (ValueError,TypeError,KeyError,ArithmeticError,requests.RequestException) as exc:
        print("EXACT V2 STOP; inspect sandbox; no automatic retry:",type(exc).__name__,flush=True)
        if isinstance(exc,ValueError) and not isinstance(exc,requests.RequestException):
            print(str(exc)[:180],flush=True)
        sys.exit(1)
