"""Explicit sandbox-only test: create one synthetic VAT invoice, then read it.
Do not add this command permanently to a deployment pipeline.
No production credentials, Shopify data, email or KSeF calls.
"""
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
import requests

BASE = "https://api.sandbox-infakt.pl/api/v3"

def main():
    if sys.argv[1:] != ["--create-test-invoice"]:
        print("Explicit --create-test-invoice flag required")
        return 2
    if os.getenv("INFAKT_HOST") != "api.sandbox-infakt.pl":
        print("REFUSED: sandbox host required")
        return 2
    key = os.getenv("INFAKT_API_KEY")
    if not key:
        print("REFUSED: missing sandbox API key")
        return 2
    headers = {"X-inFakt-ApiKey":key,"Accept":"application/json","Content-Type":"application/json"}
    today = datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
    marker = "PSIELAPKI-SANDBOX-" + uuid.uuid4().hex
    payload = {"invoice":{
        "kind":"vat","sale_type":"merchandise","status":"issued",
        "sell_date":today,"issue_date":today,"payment_due_date":today,
        "payment_method":"payu","currency":"PLN","external_id":marker,
        "client_first_name":"Klient","client_last_name":"Testowy",
        "client_company_name":"Klient Testowy",
        "client_street":"Testowa 1","client_city":"Warszawa",
        "client_post_code":"00-001","client_country":"PL",
        "client_business_activity_kind":"private_person",
        "services":[
            {"name":"TEST Szelki","quantity":2,"tax_symbol":"23","unit_net_price":10000,"flat_rate_tax_symbol":"5.5"},
            {"name":"TEST Smycz","quantity":1,"tax_symbol":"23","unit_net_price":5000,"flat_rate_tax_symbol":"5.5"}
        ]
    }}
    print("SANDBOX TEST MARKER:",marker,flush=True)
    try:
        r = requests.post(BASE+"/invoices.json",json=payload,headers=headers,timeout=25,allow_redirects=False)
        print("TEST INVOICE CREATE HTTP:",r.status_code,flush=True)
        if not r.ok or r.is_redirect:
            print("Creation rejected. Inspect sandbox before retrying.")
            # No response body to avoid printing account data or credentials.
            return 1
        data = r.json()
        invoice_uuid = data.get("uuid")
        if not invoice_uuid:
            print("No invoice UUID in response; inspect sandbox before retrying.")
            return 1
        print("TEST INVOICE UUID:",invoice_uuid,flush=True)
        r = requests.get(BASE+"/invoices/"+str(uuid.UUID(invoice_uuid))+".json",
                         headers=headers,timeout=15,allow_redirects=False)
        print("TEST INVOICE READ HTTP:",r.status_code)
        if r.status_code != 200:
            return 1
        d = r.json()
        print("TEST INVOICE NUMBER:",d.get("number"))
        print("TEST INVOICE GROSS RAW:",d.get("gross_price"))
        print("TEST INVOICE CLIENT ID:",d.get("client_id"))
        print("TEST INVOICE DATE FIELDS:", {k:d.get(k) for k in ("invoice_date","issue_date","sell_date","sale_date") if k in d})
        print("TEST EXTERNAL ID MATCH:",d.get("external_id")==marker)
        print("TEST SERVICES:",[{k:s.get(k) for k in ("name","quantity","unit_net_price","tax_symbol")} for s in d.get("services",[])])
        if d.get("uuid") != invoice_uuid or str(d.get("gross_price")) not in ("30750","30750.0"):
            print("REVIEW REQUIRED: gross total or UUID differs from expected API cents")
            return 1
        print("SANDBOX ORIGINAL OK: 307.50 PLN")
        return 0
    except (requests.RequestException, ValueError, TypeError, KeyError):
        print("SANDBOX TEST interrupted; check sandbox for document before retrying")
        return 1

if __name__ == "__main__":
    sys.exit(main())
