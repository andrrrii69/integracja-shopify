"""Read-only production document index; saves an isolated local audit, never activates links."""
import getpass
import json
import os
import sqlite3
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

ROOT=Path("/var/data")
BASE="https://api.infakt.pl/api/v3"

def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def uid(value):
    return str(uuid.UUID(str(value)))

def number(value):
    return value.strip() if isinstance(value,str) else ""

def main():
    require(sys.stdin.isatty(),"Interactive Shell required")
    require(ROOT.is_mount(),"Persistent disk required")
    with sqlite3.connect("file:/var/data/historical_links.sqlite3?mode=ro",uri=True) as db:
        meta=db.execute("SELECT snapshot_sha,shop,window_start,window_end FROM audit_metadata WHERE id=1").fetchone()
        require(bool(meta),"Missing historical audit metadata")
        require(meta[1]==os.environ["SHOPIFY_SHOP_DOMAIN"].strip().lower(),"Shop mismatch")
        links=db.execute("SELECT order_id,invoice_uuid,status FROM historical_links ORDER BY order_id").fetchall()
    require(bool(links),"Empty historical registry")
    wanted={uid(u): (oid,status) for oid,u,status in links if u}
    require(len(wanted)==sum(bool(u) for _,u,_ in links),"Duplicate original UUID")
    start=datetime.fromisoformat(meta[2])
    end=datetime.fromisoformat(meta[3])
    date_from=(start.date()-timedelta(days=1)).isoformat()
    date_to=(end.date()+timedelta(days=1)).isoformat()
    key=getpass.getpass("Production inFakt API key (hidden; read-only): ").strip()
    require(bool(key),"Missing API key")
    session=requests.Session()
    session.headers.update({"X-inFakt-ApiKey":key,"Accept":"application/json"})
    def get(path,params=None):
        for attempt in range(4):
            time.sleep(.25)
            response=session.get(BASE+path,params=params,timeout=25,allow_redirects=False)
            if response.status_code==429 and attempt<3:
                try:
                    delay=min(60,max(2,int(response.headers.get("Retry-After","5"))))
                except ValueError:
                    delay=5
                time.sleep(delay)
                continue
            require(response.status_code==200,"GET HTTP "+str(response.status_code))
            return response.json()
        raise RuntimeError("Read retry limit")
    def scan(path,params,label):
        seen=set()
        rows=[]
        for page in range(2500):
            data=get(path,dict(params,limit=10,offset=len(rows)))
            items=data if isinstance(data,list) else data.get("entities",data.get("items"))
            require(isinstance(items,list),"Unexpected list response")
            if not items:
                break
            ids=[uid(item["uuid"]) for item in items]
            require(len(set(ids))==len(ids) and not seen.intersection(ids),"Repeated pagination; incomplete audit")
            seen.update(ids)
            rows.extend(items)
            if page%20==0:
                print("CORRECTION AUDIT SCAN",label,len(rows),flush=True)
        else:
            raise RuntimeError("Pagination limit; incomplete audit")
        return rows
    originals=scan("/invoices.json",{"q[invoice_date_gteq]":date_from,"q[invoice_date_lteq]":date_to},"originals")
    by_number=defaultdict(set)
    original_numbers={}
    for item in originals:
        u=uid(item["uuid"])
        n=number(item.get("number"))
        date=item.get("invoice_date")
        require(isinstance(date,str) and date_from<=date<=date_to,"Original date filter not honored")
        if n:
            by_number[n].add(u)
        if u in wanted and n:
            original_numbers[u]=n
    # Missing list entries must not be interpreted as missing documents.
    # Read individual documents, but keep these exceptional mappings on review.
    outside_list=set(wanted)-set(original_numbers)
    for u in sorted(outside_list):
        item=get("/invoices/"+u+".json")
        require(uid(item["uuid"])==u,"Original UUID mismatch")
        n=number(item.get("number"))
        if n:
            original_numbers[u]=n
            by_number[n].add(u)
    corrections=scan("/corrective_invoices.json",{},"all_corrections")
    by_cnumber=defaultdict(list)
    indexed={}
    for item in corrections:
        u=uid(item["uuid"])
        n=number(item.get("number"))
        ref=number(item.get("corrected_invoice_number"))
        if not n or not ref:
            detail=get("/corrective_invoices/"+u+".json")
            require(uid(detail["uuid"])==u,"Correction UUID mismatch")
            n=number(detail.get("number"))
            ref=number(detail.get("corrected_invoice_number"))
        require(bool(n and ref),"Missing correction number or original reference; audit incomplete")
        indexed[u]={"uuid":u,"number":n,"corrected_invoice_number":ref}
        by_cnumber[n].append(u)
    # Index direct and chained references conservatively. Number is a candidate key,
    # not proof of identity. All remote corrections must be reread before any future write.
    attached=defaultdict(list)
    for u,doc in indexed.items():
        ref=doc["corrected_invoice_number"]
        visited={u}
        while ref not in by_number and ref in by_cnumber:
            chain=by_cnumber[ref]
            require(len(chain)==1 and chain[0] not in visited,"Ambiguous or cyclic correction chain")
            visited.add(chain[0])
            ref=indexed[chain[0]]["corrected_invoice_number"]
        for original in by_number.get(ref,()):
            if original in wanted:
                attached[original].append(doc)
    result=[]
    stats=Counter()
    for u,(oid,status) in sorted(wanted.items()):
        n=original_numbers.get(u,"")
        previous=sorted(attached.get(u,[]),key=lambda d:d["uuid"])
        if status=="review" or not n or u in outside_list or len(by_number[n])!=1 or n in by_cnumber:
            category="review"
        elif previous:
            category="existing_corrections"
        else:
            category="no_correction_found"
        stats[category]+=1
        result.append({"order_id":oid,"invoice_uuid":u,"invoice_number":n,
            "link_status":status,"category":category,"previous_correction_candidates":previous})
    stats["unmatched_orders"]=sum(not u for _,u,_ in links)
    stats["correction_documents_scanned"]=len(corrections)
    stats["originals_scanned"]=len(originals)
    # Save no customer names, addresses, API keys or full document bodies.
    payload={"schema":1,"purpose":"unapproved_correction_index","shop":meta[1],
        "historical_snapshot_sha":meta[0],"checked_at":datetime.now(ZoneInfo("Europe/Warsaw")).isoformat(),
        "stats":dict(stats),"links":result}
    fd,tmp=tempfile.mkstemp(prefix=".correction-index-",dir=ROOT)
    target=ROOT/("historical-correction-index-"+uuid.uuid4().hex+".json")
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
        print("CORRECTION AUDIT RESULT",k,"=",v,flush=True)
    print("CORRECTION AUDIT SAVED:",target,flush=True)
    print("NO ACTIVE IMPORT OR REMOTE WRITES; RECHECK BEFORE ANY CORRECTION",flush=True)

if __name__=="__main__":
    try:
        main()
    except (RuntimeError,ValueError,TypeError,KeyError,sqlite3.Error,requests.RequestException) as exc:
        print("CORRECTION AUDIT STOP:",type(exc).__name__,flush=True)
        if type(exc) is RuntimeError:
            print(str(exc),flush=True)
        sys.exit(1)
