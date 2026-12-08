"""Single approved correction pilot for one actual refund, with no bulk writes."""
import argparse
import fcntl
import getpass
import warnings
import traceback
import os
import sys
from unified_worker import (
    API, Journal, Effects, post_correction, deliver, require, recipient_digest,
    invoice_identity, order_identity, money, shop_amount, fresh_order
)
from fiscal_guard import correction_index, verify_effective
from staged_registry import load
from unified_documents import read_order, correction_plan, total

OID = "13998562443646"

def check(api, record):
    original = verify_effective(api, correction_index(api), record)
    order, client = read_order(OID)
    body, target = correction_plan(record, original, order)
    require(original["number"] == "231/11/2026", "Wrong invoice")
    require(not original.get("client_tax_code"), "NIP detected")
    require(not (client.get("billingAddress") or {}).get("company"), "Company requires review")
    require(order["displayFinancialStatus"] == "PARTIALLY_REFUNDED", "Wrong status")
    require(money(shop_amount(order["netPaymentSet"])) == 500, "Payment mismatch")
    require(total(record["invoice_rows"]) == (8398,6828,1570), "Before mismatch")
    require(total(target["invoice_rows"]) == (500,407,93) and bool(body), "After mismatch")
    require(bool(invoice_identity(original) & order_identity(client)), "Buyer mismatch")
    digest = recipient_digest(client)
    stored = original.get("client_email")
    require(not stored or (isinstance(stored,str) and stored.strip().casefold() ==
            client["email"].strip().casefold()), "Original recipient mismatch")
    require(all(str(s.get("flat_rate_tax_symbol")) == "5.5"
                for s in body["corrective_invoice"]["services"]), "Correction payload flat rate")
    return original, order, client, digest

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--execute",action="store_true",required=True)
    p.parse_args()
    require(sys.stdin.isatty(),"Interactive Shell required")
    require(os.getenv("UNIFIED_MODE")=="preview","Preview required")
    # Operator confirmed legacy service is suspended. Scope the confirmation
    # to this one explicitly approved pilot process, not the background worker.
    key=os.getenv("INFAKT_PRODUCTION_API_KEY","").strip()
    if not key:
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            key=getpass.getpass("Production inFakt API key (hidden): ").strip()
    require(bool(key),"Missing production API key")
    # The operator supplied this UTC timestamp at the legacy cutover.
    # Set only within this single-order process if not configured in Render.
    os.environ.update(UNIFIED_CUTOVER_AT=os.getenv("UNIFIED_CUTOVER_AT") or "2026-12-08T22:24:28Z",
                      UNIFIED_KSEF_POLICY="business",UNIFIED_LEGACY_DISABLED="confirmed",
                      UNIFIED_MODE="live",UNIFIED_PILOT_ORDER_ID=OID,
                      UNIFIED_FULL_RELEASE="no",UNIFIED_PILOT_APPROVED="yes",
                      INFAKT_HOST="api.infakt.pl",
                      INFAKT_API_KEY=key)
    print("PILOT CONFIG READY; ONE ORDER ONLY",flush=True)
    api=API()
    records,_=load()
    require(OID in records,"Missing staged record for pilot order")
    record=records[OID]
    journal=Journal("/var/data/unified_journal.sqlite3")
    effects=Effects(journal)
    fd=os.open("/var/data/preview_worker.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print("PREVIEW WORKER BUSY; NO DOCUMENT WRITE")
            return
        with journal.tx() as db:
            prior=db.execute("SELECT kind,status,remote_uuid FROM operations WHERE order_id=?",(OID,)).fetchall()
        if prior:
            print("EXISTING OPERATION:",prior,flush=True)
            raise RuntimeError("Inspect existing operation")
        state=journal.state(OID)
        require(state is None or state==(0,record),"Existing journal state differs")
        original,order,client,digest=check(api,record)
        print("KOREKTA: 231/11/2026 | -78,98 PLN | BEZ KSEF | EMAIL DO KLIENTA",flush=True)
        require(input("Potwierdz wystawienie i wysylke e-mail (KOREKTA): ").strip()=="KOREKTA","Cancelled")
        original,latest_order,latest_client,latest_digest=check(api,record)
        require(latest_order==order and latest_client==client and latest_digest==digest,
                "Order or recipient changed")
        journal.seed(OID,record)
        print("START CORRECTION WRITE; DO NOT REPEAT IF STOPPED",flush=True)
        uid,doc,bound=post_correction(api,journal,OID,0,record,original,order,client)
        print("CORRECTION VERIFIED:",doc["number"],uid,flush=True)
        fresh_order(OID,order,client)
        result=deliver(api,effects,uid,"correction",doc,client,order,"business",True,OID,bound)
        print("DELIVERY:",result,"EMAIL STATE:",effects.status(uid,"email"),flush=True)
        require(result=="complete" and effects.status(uid,"email") in ("accepted","confirmed"),"Delivery not accepted")
        print("PILOT CORRECTION SUCCESS; EMAIL ACCEPTED; OTHER ORDERS UNCHANGED")
    finally:
        os.close(fd)

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        # Report code location, not arbitrary exception contents or API payloads.
        frames=traceback.extract_tb(exc.__traceback__)
        location=" > ".join(f"{os.path.basename(x.filename)}:{x.lineno}" for x in frames[-3:])
        print("PILOT STOP:",type(exc).__name__,location,flush=True)
        if isinstance(exc,KeyError) and len(exc.args)==1 and exc.args[0] in ("UNIFIED_CUTOVER_AT","INFAKT_PRODUCTION_API_KEY","SHOPIFY_CLIENT_ID","SHOPIFY_CLIENT_SECRET","SHOPIFY_SHOP_DOMAIN","invoice_rows","services","corrective_invoice","netPaymentSet","uuid"):
            print("MISSING FIELD:",exc.args[0],flush=True)
        print("DO NOT REPEAT IF A DOCUMENT WRITE WAS ATTEMPTED; INSPECT JOURNAL AND INFAKT")
        sys.exit(1)
