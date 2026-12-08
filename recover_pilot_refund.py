"""Recover the already-created consumer correction; never create a document."""
import os, sys, json, fcntl, getpass, warnings, time
from collections import Counter
from unified_worker import API, Journal, Effects, deliver, require, recipient_digest, invoice_identity, order_identity, fresh_order
from fiscal_guard import correction_index, verify_effective, history_for, STATUSES
from historical_corrections_check import number
from historical_baselines import signature, replay_one
from historical_balances_check import amounts
from unified_documents import read_order, correction_plan, total

OID="13998562443646"
UID="5e3e4805-f29f-4ab3-9d17-76b00fd3b196"
OP="07b37c45-cc4d-4d5f-a8da-dfb9affd100b"
PATH="/corrective_invoices/"+UID+".json"
MARKER="PSIELAPKI Shopify "+OID+" operation "+OP

def main():
    require(sys.stdin.isatty(),"Interactive shell required")
    require(os.getenv("UNIFIED_MODE")=="preview","Preview required")
    key=os.getenv("INFAKT_PRODUCTION_API_KEY","").strip()
    if not key:
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            key=getpass.getpass("Production inFakt API key (hidden): ").strip()
    require(bool(key),"Missing production key")
    os.environ.update(UNIFIED_MODE="live",UNIFIED_PILOT_ORDER_ID=OID,
        UNIFIED_FULL_RELEASE="no",UNIFIED_PILOT_APPROVED="yes",
        UNIFIED_LEGACY_DISABLED="confirmed",UNIFIED_KSEF_POLICY="business",
        UNIFIED_CUTOVER_AT=os.getenv("UNIFIED_CUTOVER_AT") or "2026-12-08T22:24:28Z",
        INFAKT_HOST="api.infakt.pl",INFAKT_API_KEY=key)
    api=API()
    journal=Journal("/var/data/unified_journal.sqlite3")
    effects=Effects(journal)
    fd=os.open("/var/data/preview_worker.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print("WORKER BUSY; NO REMOTE WRITE"); return
        with journal.tx() as db:
            ops=db.execute("SELECT id,revision,kind,status,target,remote_uuid FROM operations WHERE order_id=?",(OID,)).fetchall()
        require(len(ops)==1 and ops[0][:3]==(OP,0,"correction"),"Unexpected operation history")
        _,rev,kind,status,raw,remote=ops[0]
        if status=="verified":
            require(remote==UID,"Unexpected verified UUID")
            print("ALREADY VERIFIED; EMAIL STATE:",effects.status(UID,"email")); return
        require(status=="reserved" and remote is None,"Unexpected journal state")
        state=journal.state(OID)
        require(state is not None and state[0]==0,"Unexpected revision")
        record=state[1]
        target=json.loads(raw)
        require(total(record["invoice_rows"])==(8398,6828,1570) and total(target["invoice_rows"])==(500,407,93),"Journal amounts")
        index=correction_index(api)
        history=history_for(index,number(record["invoice_number"]))
        require(set(history)==set(record["indexed_correction_uuids"])|{UID},"Unexpected correction history")
        # Verify the original and every previous correction, excluding only the
        # exact reserved document; its identity and effective lines follow below.
        by_ref,by_number=index
        prior_index=({k:[t for t in v if t[0]!=UID] for k,v in by_ref.items()},
                     {k:[u for u in v if u!=UID] for k,v in by_number.items()})
        original=verify_effective(api,prior_index,record)
        def check_doc(doc):
            require(doc.get("uuid")==UID and doc.get("notes")==MARKER and
                doc.get("number")=="2/KOR/12/2026" and
                doc.get("corrected_invoice_number")=="231/11/2026" and
                doc.get("client_id")==original["client_id"] and
                doc.get("currency")=="PLN" and not doc.get("client_tax_code") and
                not original.get("client_tax_code"),"Document identity")
            require(amounts(doc)==(-7898,-6421,-1477),"Correction totals")
            require(all(str(s.get("flat_rate_tax_symbol"))=="5.5" for s in doc["services"]),"Flat rate")
            require(Counter(map(signature,replay_one(record["invoice_rows"],doc)))==
                    Counter(map(signature,target["invoice_rows"])),"Correction effective lines")
        doc=api.get(PATH)
        check_doc(doc)
        order,client=read_order(OID)
        _,current=correction_plan(record,original,order)
        require(all(current[k]==target[k] for k in ("invoice_rows","shopify_rows","sale_ids")),"Order changed")
        require(bool(invoice_identity(original)&order_identity(client)) and
                not (client.get("billingAddress") or {}).get("company"),"Buyer identity")
        require(recipient_digest(client)==target["recipient_digest"],"Recipient changed")
        email=effects.status(UID,"email")
        print("EXISTING CORRECTION:",doc["number"],doc["status"],"EMAIL:",email,flush=True)
        if email is None:
            require(doc["status"]=="draft","Document already finalized outside journal; inspect email manually")
            require(input("Wyslac istniejaca korekte -78,98 PLN do klienta? Wpisz WYSYLAJ: ").strip()=="WYSYLAJ","Cancelled")
            fresh_order(OID,order,client)
            doc=api.get(PATH)
            check_doc(doc)
            require(doc.get("status")=="draft","Document changed before email")
            require(set(history_for(correction_index(api),number(record["invoice_number"])))==set(history),"History changed")
            deliver(api,effects,UID,"correction",doc,client,order,"business",True,OID,target["recipient_digest"])
            email=effects.status(UID,"email")
        require(email in ("accepted","confirmed"),"Email uncertain; never resend")
        print("EMAIL ACCEPTED; NO NEW DOCUMENT CREATED",flush=True)
        for _ in range(6):
            doc=api.get(PATH)
            check_doc(doc)
            if doc.get("status") in STATUSES:
                break
            time.sleep(2)
        require(doc.get("status") in STATUSES,"Awaiting non-draft status; do not resend email")
        target=dict(target,indexed_correction_uuids=record["indexed_correction_uuids"]+[UID])
        verify_effective(api,correction_index(api),target)
        journal.confirm(OP,UID,target)
        print("CORRECTION RECOVERY SUCCESS; STATUS:",doc["status"],"; JOURNAL VERIFIED; EMAIL ACCEPTED")
    finally:
        os.close(fd)

if __name__=="__main__":
    try:
        main()
    except Exception as e:
        print("RECOVERY STOP:",type(e).__name__,flush=True)
        if str(e) in ("Awaiting non-draft status; do not resend email","Email uncertain; never resend","Document already finalized outside journal; inspect email manually","Order changed","Recipient changed","Cancelled"):
            print(str(e),flush=True)
        print("NO DOCUMENT CREATION; DO NOT RESEND MANUALLY WITHOUT CHECKING EMAIL STATE")
        sys.exit(1)
