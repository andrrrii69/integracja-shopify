"""Read existing correction balances from production; save an isolated audit.
This script never creates documents, changes Shopify or seeds the active ledger.
The saved index is a historical snapshot, not evidence that no newer correction exists.
"""
import argparse
import getpass
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
import shopify_auth
from corrections import money, shop_amount
from historical_corrections_check import uid, require, number

ROOT=Path("/var/data")
BASE="https://api.infakt.pl/api/v3"
QUERY="""query HistoricalBalance($id:ID!) {
 order(id:$id) {
  id cancelledAt displayFinancialStatus
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalTaxSet { shopMoney { amount currencyCode } }
  netPaymentSet { shopMoney { amount currencyCode } }
 }
}"""

def amounts(doc):
    values=tuple(doc.get(k) for k in ("gross_price","net_price","tax_price"))
    require(all(type(v) is int for v in values),"Missing or nonintegral monetary fields")
    require(values[0]==values[1]+values[2],"Document gross does not equal net plus VAT")
    return values

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index",required=True,type=Path)
    p=parser.parse_args().index
    require(sys.stdin.isatty(),"Interactive Shell required")
    require(ROOT.is_mount(),"Persistent disk required")
    require(p.parent.resolve()==ROOT and not p.is_symlink() and
            bool(re.fullmatch(r"historical-correction-index-[0-9a-f]{32}\.json",p.name)),
            "Invalid index path")
    data=json.loads(p.read_bytes())
    require(data["schema"]==1 and data["purpose"]=="unapproved_correction_index" and
            data["shop"]==shopify_auth.shop_domain(),"Wrong index or shop")
    with sqlite3.connect("file:/var/data/historical_links.sqlite3?mode=ro",uri=True) as db:
        meta=db.execute("SELECT snapshot_sha,shop FROM audit_metadata WHERE id=1").fetchone()
        links=db.execute("SELECT order_id,invoice_uuid,status FROM historical_links WHERE invoice_uuid IS NOT NULL").fetchall()
    require(meta==(data["historical_snapshot_sha"],data["shop"]),"Index does not match staged audit")
    require(sorted(links)==sorted((x["order_id"],x["invoice_uuid"],x["link_status"]) for x in data["links"]),
            "Index links differ from staged registry")
    selected=[x for x in data["links"] if x["previous_correction_candidates"]]
    require(len({x["order_id"] for x in selected})==len(selected),"Repeated order")
    print("BALANCE ORDERS WITH INDEXED CORRECTIONS:",len(selected),flush=True)
    key=getpass.getpass("Production inFakt API key (hidden; read-only): ").strip()
    require(bool(key),"Missing API key")
    session=requests.Session()
    session.headers.update({"X-inFakt-ApiKey":key,"Accept":"application/json"})
    def get(path):
        for attempt in range(4):
            time.sleep(.25)
            response=session.get(BASE+path,timeout=25,allow_redirects=False)
            if response.status_code==429 and attempt<3:
                try:
                    delay=min(60,max(2,int(response.headers.get("Retry-After","5"))))
                except ValueError:
                    delay=5
                time.sleep(delay)
                continue
            require(response.status_code==200,"inFakt GET HTTP "+str(response.status_code))
            return response.json()
        raise RuntimeError("Read retry limit")
    stats=Counter()
    result=[]
    for link in selected:
        oid=link["order_id"]
        original_uuid=uid(link["invoice_uuid"])
        row={"order_id":oid,"invoice_uuid":original_uuid,"category":"review"}
        try:
            original=get("/invoices/"+original_uuid+".json")
            require(uid(original["uuid"])==original_uuid and number(original["number"])==link["invoice_number"],
                    "Original identity mismatch")
            require(original.get("currency")=="PLN" and original.get("client_id"),"Original currency or client unverified")
            require(original.get("status") in ("issued","paid","sent","printed"),"Original status unverified")
            gross,net,tax=amounts(original)
            row["original_gross_grosze"]=gross
            row["original_tax_grosze"]=tax
            previous=[]
            known={link["invoice_number"]}
            candidates=link["previous_correction_candidates"]
            require(len({uid(x["uuid"]) for x in candidates})==len(candidates),"Repeated correction UUID")
            known.update(number(x["number"]) for x in candidates)
            require(len(known)==len(candidates)+1,"Ambiguous correction numbers")
            for c in candidates:
                cid=uid(c["uuid"])
                correction=get("/corrective_invoices/"+cid+".json")
                require(uid(correction["uuid"])==cid and number(correction["number"])==c["number"],
                        "Correction identity mismatch")
                ref=number(correction["corrected_invoice_number"])
                require(ref==c["corrected_invoice_number"] and ref in known,"Correction reference mismatch")
                require(correction.get("currency")=="PLN" and correction.get("client_id")==original["client_id"],
                        "Correction currency or client mismatch")
                require(correction.get("status") in ("issued","paid","sent","printed"),"Correction status unverified")
                cg,cn,ct=amounts(correction)
                gross+=cg
                net+=cn
                tax+=ct
                services=correction.get("services")
                previous.append({"uuid":cid,"gross_delta_grosze":cg,"tax_delta_grosze":ct,
                                 "services_count":len(services) if isinstance(services,list) else None,
                                 "before_after_fields_present":bool(services and isinstance(services,list) and
                                     all("group" in s and "correction" in s for s in services))})
            row["corrections"]=previous
            require(gross>=0 and net>=0 and tax>=0,"Negative remaining invoice balance")
            order=shopify_auth.graphql(QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
            require(order and order["id"]=="gid://shopify/Order/"+oid,"Shopify order unavailable")
            target=money(shop_amount(order["currentTotalPriceSet"]))
            target_tax=money(shop_amount(order["currentTotalTaxSet"]))
            paid=money(shop_amount(order["netPaymentSet"]))
            row.update({"remaining_gross_grosze":gross,"remaining_net_grosze":net,"remaining_tax_grosze":tax,
                        "shopify_gross_grosze":target,"shopify_tax_grosze":target_tax,
                        "shopify_net_payment_grosze":paid,"gross_difference_grosze":gross-target,
                        "tax_difference_grosze":tax-target_tax})
            row["category"]="totals_match" if gross==target and tax==target_tax else "totals_differ"
            if link["category"]=="review":
                row["category"]="review"
                row["reason"]="Historical link requires review"
            stats["payment_matches"]+=int(gross==paid)
        except (ValueError,TypeError,KeyError,RuntimeError,ArithmeticError,requests.RequestException) as exc:
            row["reason"]=str(exc) if type(exc) is RuntimeError else type(exc).__name__
        stats[row["category"]]+=1
        result.append(row)
        print("BALANCE ORDER",oid,row["category"],
              "gross_diff=",row.get("gross_difference_grosze","-"),
              "vat_diff=",row.get("tax_difference_grosze","-"),
              "reason=",row.get("reason","-"),flush=True)
    payload={"schema":1,"purpose":"unapproved_historical_balances","shop":data["shop"],
             "source_index":p.name,"historical_snapshot_sha":meta[0],
             "checked_at":datetime.now(ZoneInfo("Europe/Warsaw")).isoformat(),
             "stats":dict(stats),"orders":result}
    fd,tmp=tempfile.mkstemp(prefix=".historical-balances-",dir=ROOT)
    target=ROOT/("historical-balances-"+__import__("uuid").uuid4().hex+".json")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(payload,f,ensure_ascii=False,sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,target)
        directory=os.open(ROOT,os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    for k,v in sorted(stats.items()):
        print("BALANCE RESULT",k,"=",v,flush=True)
    print("BALANCE AUDIT SAVED:",target,flush=True)
    print("NO ACTIVE IMPORT OR REMOTE WRITES; LINE HISTORY AND FRESH CORRECTION LIST REQUIRED BEFORE ANY WRITE",flush=True)

if __name__=="__main__":
    try:
        main()
    except (ValueError,TypeError,KeyError,RuntimeError,sqlite3.Error,requests.RequestException) as exc:
        print("BALANCE STOP:",type(exc).__name__,flush=True)
        if type(exc) is RuntimeError:
            print(str(exc),flush=True)
        sys.exit(1)
