"""Explicit sandbox-only sequential correction test; no automatic retry."""
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
import requests

BASE = "https://api.sandbox-infakt.pl/api/v3"

def require(condition, message):
    if not condition:
        raise ValueError(message)

def main():
    if len(sys.argv) != 4 or sys.argv[1] != "--remaining-corrections":
        print("Usage: --remaining-corrections ORIGINAL_UUID FIRST_CORRECTION_UUID")
        return 2
    require(os.getenv("INFAKT_HOST") == "api.sandbox-infakt.pl", "Sandbox host required")
    require(bool(os.getenv("INFAKT_API_KEY")), "Sandbox key required")
    original_id, first_id = [str(uuid.UUID(x)) for x in sys.argv[2:]]
    headers = {"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],
               "Accept":"application/json","Content-Type":"application/json"}
    def call(method, path, **kwargs):
        r = requests.request(method, BASE + path, headers=headers,
                             timeout=25, allow_redirects=False, **kwargs)
        print(method, path, "HTTP", r.status_code, flush=True)
        require(r.status_code in ((200,) if method=="GET" else (200,201,202)),
                "API rejected request; inspect sandbox before retrying")
        return r.json()
    def read_correction(cid, amount, number):
        c = call("GET","/corrective_invoices/"+cid+".json")
        require(c.get("uuid")==cid and c.get("corrected_invoice_number")==number
                and Decimal(str(c.get("gross_price")))==amount,
                "Correction reference or amount differs")
        print("VERIFIED CORRECTION:", c.get("number"), "GROSS:", c["gross_price"], flush=True)
    def verify_list(known):
        data = call("GET","/corrective_invoices.json",params={"limit":100})
        items = data if isinstance(data,list) else data.get("entities",data.get("items"))
        require(isinstance(items,list) and len(items)==len(known)
                and {str(x.get("uuid")) for x in items}==set(known),
                "Unexpected correction list; refusing to write")
    inv = call("GET","/invoices/"+original_id+".json")
    require(inv.get("uuid")==original_id and inv.get("currency")=="PLN"
            and Decimal(str(inv.get("gross_price")))==30750
            and inv.get("client_id") and inv.get("number"), "Unexpected original")
    lines = inv["services"]
    require(sorted((x["name"],Decimal(str(x["quantity"])),x["unit_net_price"],x["tax_symbol"]) for x in lines)
            == [("TEST Smycz",Decimal(1),5000,"23"),("TEST Szelki",Decimal(2),10000,"23")],
            "Unexpected original services")
    number = inv["number"]
    read_correction(first_id,-12300,number)
    known=[first_id]
    before={"TEST Szelki":1,"TEST Smycz":1}
    for step, target, amount, remaining in [(2,"TEST Smycz",-6150,12300),(3,"TEST Szelki",-12300,0)]:
        verify_list(known)
        services=[]
        for i,s in enumerate(lines,1):
            qty=before[s["name"]]
            if qty==0:
                continue
            row={k:s[k] for k in ("name","tax_symbol","unit_net_price","unit","flat_rate_tax_symbol")
                 if k in s and s[k] is not None}
            services.extend([dict(row,quantity=qty,group=str(i),correction=False),
                             dict(row,quantity=qty-int(s["name"]==target),group=str(i),correction=True)])
        today=datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
        print("TEST",step,"EXPECTED DELTA:",amount,flush=True)
        d=call("POST","/corrective_invoices.json",json={"corrective_invoice":{
            "corrected_invoice_number":number,"client_id":inv["client_id"],
            "correction_reason":"other","invoice_date":today,"sale_date":inv.get("sale_date") or today,
            "payment_method":"payu","currency":"PLN",
            "notes":"PSIELAPKI SANDBOX TEST "+str(step),"services":services}})
        require(bool(d.get("uuid")),"Correction not synchronously verified; inspect sandbox")
        cid=str(uuid.UUID(d["uuid"]))
        print("CREATED CORRECTION UUID:",cid,flush=True)
        require(cid not in known,"Unexpected reused correction UUID")
        read_correction(cid,amount,number)
        known.append(cid)
        before[target]-=1
        print("SANDBOX TEST",step,"OK; REMAINING GROSZE:",remaining,flush=True)
    verify_list(known)
    print("ALL THREE CORRECTIONS VERIFIED; 30750 - 12300 - 6150 - 12300 = 0",flush=True)
    return 0

if __name__=="__main__":
    try:
        sys.exit(main())
    except (ValueError,TypeError,KeyError,ArithmeticError,requests.RequestException) as exc:
        # Never retry a write with unknown outcome.
        print("STOP: inspect sandbox before retry; error type:",type(exc).__name__,flush=True)
        if isinstance(exc,ValueError) and not isinstance(exc,requests.RequestException):
            print(str(exc)[:180],flush=True)
        sys.exit(1)
