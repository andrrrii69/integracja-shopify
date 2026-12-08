"""Preview queued Shopify events against historical baselines.
No invoice or order writes. Never consumes operational queue events.
Run manually with --once; results are diagnostic, not authorization to issue corrections.
"""
import argparse
import json
import os
import sqlite3
from pathlib import Path
from collections import Counter
from datetime import datetime, timezone
import requests
import shopify_auth
from historical_baselines import QUERY, shop_state, NeedsReview
from historical_preview import proposal
from corrections import fetch_order, ReviewRequired, mode

ROOT=Path("/var/data")
QUEUE=ROOT/"corrections.sqlite3"

def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def load_baselines():
    with sqlite3.connect("file:/var/data/historical_baselines.sqlite3?mode=ro",uri=True) as db:
        audits=db.execute("SELECT snapshot_sha,expected_count,completed FROM baseline_audits").fetchall()
        require(len(audits)==1 and audits[0][2]==1,"Incomplete baseline audit")
        sha,count,_=audits[0]
        rows=db.execute("SELECT order_id,status,payload FROM baseline_candidates WHERE snapshot_sha=?",(sha,)).fetchall()
        require(len(rows)==count,"Baseline count mismatch")
    with sqlite3.connect("file:/var/data/historical_links.sqlite3?mode=ro",uri=True) as db:
        require(db.execute("SELECT snapshot_sha,shop FROM audit_metadata WHERE id=1").fetchone()==(sha,shopify_auth.shop_domain()),"Audit/shop mismatch")
        historical={oid:status for oid,status in db.execute("SELECT order_id,status FROM historical_links")}
    return {oid:json.loads(p) for oid,status,p in rows if status=="baseline_candidate"},historical

def evaluate(oid,baselines,historical):
    if oid not in baselines:
        return {"category":"review","reason":"historical_exception" if oid in historical else "no_staged_invoice_mapping"}
    order=shopify_auth.graphql(QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
    if not order or order["id"]!="gid://shopify/Order/"+oid:
        return {"category":"review","reason":"order_unavailable"}
    target,sales=shop_state(order)
    if order["cancelledAt"] and target:
        return {"category":"review","reason":"cancelled_with_nonzero_lines"}
    detail=fetch_order(oid)
    if detail["id"]!=order["id"] or detail["lineItems"]["pageInfo"]["hasNextPage"]:
        return {"category":"review","reason":"order_detail_incomplete"}
    quantities={r["id"].rsplit("/",1)[-1]:r["currentQuantity"] for r in detail["lineItems"]["nodes"]}
    if any(quantities.get(r["key"].split(":",1)[1])!=r["quantity"] for r in target if r["key"].startswith("product:")):
        return {"category":"review","reason":"quantity_mismatch"}
    result=proposal(baselines[oid],target,sales)
    # Store only diagnostic amounts, no line descriptions or customer data.
    return {k:v for k,v in result.items() if k not in ("before","after")}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once",action="store_true",required=True)
    parser.add_argument("--limit",type=int,default=50)
    args=parser.parse_args()
    require(1<=args.limit<=200,"Limit must be 1..200")
    require(mode()=="preview" and os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl","Preview/Sandbox required")
    require(ROOT.is_mount() and os.getenv("CORRECTIONS_DB_PATH")==str(QUEUE) and QUEUE.is_file() and not QUEUE.is_symlink(),"Persistent queue required")
    baselines,historical=load_baselines()
    db=sqlite3.connect(str(QUEUE),timeout=10)
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS queue_preview_results(
                topic TEXT NOT NULL,event_id TEXT NOT NULL,order_id TEXT NOT NULL,
                checked_at TEXT NOT NULL,category TEXT NOT NULL,result TEXT NOT NULL,
                PRIMARY KEY(topic,event_id))""")
        print("QUEUE EVENTS TOTAL:",db.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0],flush=True)
        for topic,n in db.execute("SELECT topic,COUNT(*) FROM correction_events GROUP BY topic ORDER BY topic"):
            print("QUEUE RECEIVED",topic,n,flush=True)
        events=db.execute("""SELECT e.topic,e.event_id,e.order_id FROM correction_events e
            LEFT JOIN queue_preview_results p ON p.topic=e.topic AND p.event_id=e.event_id
            WHERE e.status='pending' AND p.event_id IS NULL ORDER BY e.rowid LIMIT ?""",(args.limit,)).fetchall()
        groups={}
        for topic,event,oid in events:
            groups.setdefault(oid,[]).append((topic,event))
        stats=Counter()
        for oid,keys in groups.items():
            try:
                result=evaluate(oid,baselines,historical)
            except (NeedsReview,ReviewRequired,KeyError,ValueError,TypeError,ArithmeticError) as exc:
                result={"category":"review","reason":type(exc).__name__}
            except (requests.RequestException,RuntimeError) as exc:
                print("QUEUE PREVIEW TEMPORARY FAILURE; EVENTS RETAINED:",type(exc).__name__,flush=True)
                continue
            category=result["category"]
            with db:
                db.executemany("INSERT OR IGNORE INTO queue_preview_results VALUES(?,?,?,?,?,?)",
                    [(t,e,oid,datetime.now(timezone.utc).isoformat(),category,json.dumps(result,sort_keys=True)) for t,e in keys])
            stats[category]+=1
            print("QUEUE PREVIEW ORDER",oid,category,
                "gross_delta_grosze=",result.get("gross_delta_grosze","-"),
                "reason=",result.get("reason","-"),flush=True)
        print("QUEUE BATCH EVENTS:",len(events),flush=True)
        for k,v in sorted(stats.items()):
            print("QUEUE PREVIEW RESULT",k,"=",v,flush=True)
        remaining=db.execute("""SELECT COUNT(*) FROM correction_events e
            LEFT JOIN queue_preview_results p ON p.topic=e.topic AND p.event_id=e.event_id
            WHERE e.status='pending' AND p.event_id IS NULL""").fetchone()[0]
        print("QUEUE EVENTS NOT YET PREVIEWED:",remaining,flush=True)
        print("PREVIEW ONLY; ALL OPERATIONAL EVENTS RETAINED; NO INFAKT OR SHOPIFY WRITES",flush=True)
    finally:
        db.close()

if __name__=="__main__":
    main()
