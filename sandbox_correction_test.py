"""One explicit sandbox-only correction experiment; never runs on import."""
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
import requests

BASE = "https://api.sandbox-infakt.pl/api/v3"

def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--first-correction":
        print("Usage: python sandbox_correction_test.py --first-correction ORIGINAL_UUID")
        return 2
    if os.getenv("INFAKT_HOST") != "api.sandbox-infakt.pl" or not os.getenv("INFAKT_API_KEY"):
        print("REFUSED: sandbox host and key required")
        return 2
    original_uuid = str(uuid.UUID(sys.argv[2]))
    headers = {"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"],
               "Accept":"application/json","Content-Type":"application/json"}
    def call(method,path,**kwargs):
        return requests.request(method,BASE+path,headers=headers,timeout=25,
                                allow_redirects=False,**kwargs)
    try:
        r = call("GET","/invoices/"+original_uuid+".json")
        if r.status_code != 200:
            print("ORIGINAL READ HTTP:",r.status_code)
            return 1
        inv = r.json()
        rows = inv.get("services",[])
        actual = sorted((s.get("name"),Decimal(str(s.get("quantity"))),
                         s.get("unit_net_price"),s.get("tax_symbol")) for s in rows)
        expected = [("TEST Smycz",Decimal(1),5000,"23"),
                    ("TEST Szelki",Decimal(2),10000,"23")]
        if (inv.get("uuid") != original_uuid or str(inv.get("gross_price")) != "30750"
                or actual != expected or not inv.get("client_id")
                or not inv.get("number") or inv.get("currency") != "PLN"):
            print("REFUSED: original does not match the synthetic PLN invoice")
            return 2
        # First experiment is restricted to a sandbox with no existing corrections.
        r = call("GET","/corrective_invoices.json",params={"limit":1})
        print("EXISTING CORRECTIONS READ HTTP:",r.status_code,flush=True)
        if r.status_code != 200:
            print("REFUSED: cannot verify that no correction exists")
            return 1
        data = r.json()
        items = data if isinstance(data,list) else data.get("entities",data.get("items"))
        if not isinstance(items,list) or items:
            print("REFUSED: correction list not empty or unrecognized; inspect sandbox")
            return 2
        today = datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
        services = []
        for i,s in enumerate(rows,1):
            row = {k:s[k] for k in ("name","tax_symbol","unit_net_price","unit","flat_rate_tax_symbol")
                   if k in s and s[k] is not None}
            qty = int(s["quantity"])
            services += [dict(row,quantity=qty,group=str(i),correction=False),
                         dict(row,quantity=qty-1 if s["name"]=="TEST Szelki" else qty,
                              group=str(i),correction=True)]
        payload = {"corrective_invoice":{
            "corrected_invoice_number":inv["number"],
            "client_id":inv["client_id"],"correction_reason":"other",
            "invoice_date":today,"sale_date":inv.get("sale_date") or today,
            "payment_method":"payu","currency":"PLN",
            "notes":"PSIELAPKI SANDBOX TEST 1 - zwrot jednej sztuki szelek",
            "services":services
        }}
        print("TEST 1 EXPECTED DELTA: -12300 grosze; remaining 18450",flush=True)
        r = call("POST","/corrective_invoices.json",json=payload)
        print("CORRECTION CREATE HTTP:",r.status_code,flush=True)
        if r.status_code not in (200,201,202):
            print("CORRECTION NOT VERIFIED; inspect sandbox before any retry")
            try:
                # Validation only, from isolated synthetic data. Never print headers.
                body = r.json()
                for field in ("errors","invoice_errors"):
                    if field in body:
                        print("VALIDATION:",str(body[field])[:1500])
            except ValueError:
                pass
            return 1
        result = r.json()
        if result.get("invoice_task_reference_number"):
            print("CORRECTION TASK:",result["invoice_task_reference_number"])
            print("QUEUED ONLY: verify task or sandbox document; do not retry")
            return 0
        correction_uuid = result.get("uuid")
        if not correction_uuid:
            print("UNVERIFIED: no correction UUID; do not retry")
            return 1
        print("CORRECTION UUID:",correction_uuid,flush=True)
        r = call("GET","/corrective_invoices/"+str(uuid.UUID(correction_uuid))+".json")
        print("CORRECTION READ HTTP:",r.status_code)
        if r.status_code != 200:
            print("UNVERIFIED: check sandbox manually; do not retry")
            return 1
        doc = r.json()
        print("CORRECTION NUMBER:",doc.get("number"))
        print("CORRECTION ORIGINAL NUMBER:",doc.get("corrected_invoice_number"))
        print("CORRECTION GROSS RAW:",doc.get("gross_price"))
        if (doc.get("uuid")==correction_uuid and
            doc.get("corrected_invoice_number")==inv["number"] and
            str(doc.get("gross_price")) in ("-12300","-12300.0")):
            print("SANDBOX FIRST CORRECTION OK: -123.00 PLN")
            return 0
        print("REVIEW REQUIRED: document exists but total or reference not verified; do not retry")
        return 1
    except (requests.RequestException, ValueError, TypeError, KeyError):
        print("TEST INTERRUPTED: inspect sandbox before retrying; no automatic retry")
        return 1

if __name__=="__main__":
    sys.exit(main())
