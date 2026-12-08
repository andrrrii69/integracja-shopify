"""Stage historical invoice links locally, without authorizing any fiscal operation.
No network calls, no credentials requested, no changes to Shopify/inFakt.
The active invoice ledger is deliberately NOT seeded from these candidates.
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT=Path("/var/data")

def order_id(value):
    if not isinstance(value,str) or not re.fullmatch(r"[0-9]+",value):
        raise ValueError("Invalid order ID")
    return value

def invoice_id(value):
    if not isinstance(value,str) or str(uuid.UUID(value))!=value:
        raise ValueError("Invalid invoice UUID")
    return value

def classify(row):
    reason=row["classification"]
    d=row["line_diagnostics"]
    fields=("max_abs_line_gross_delta","max_abs_line_tax_delta","gross_total_delta",
            "tax_total_delta","missing_or_extra_names")
    has_details=isinstance(d,dict) and all(type(d.get(k)) is int for k in fields)
    if has_details and d["gross_total_delta"]==0 and d["missing_or_extra_names"]==0:
        g,t=d["max_abs_line_gross_delta"],d["max_abs_line_tax_delta"]
        if reason=="line_exact_candidate" and g==0 and t==0 and d["tax_total_delta"]==0:
            return "exact_candidate"
        if reason in ("line_gross_rounding_review","line_vat_rounding_review") and 0<=g<=3 and 0<=t<=2 and (g or t):
            return "rounding_candidate"
    return "review"

def parse_snapshot(doc,shop):
    if doc.get("schema")!=1 or doc.get("purpose")!="unapproved_candidates_only" or doc.get("shop")!=shop:
        raise ValueError("Unexpected snapshot schema, purpose or shop")
    start,end=map(datetime.fromisoformat,(doc["start"],doc["end"]))
    if start.tzinfo is None or end.tzinfo is None or end<=start or (end-start).total_seconds()>31*86400:
        raise ValueError("Invalid snapshot window")
    stats=doc["stats"]
    candidates=doc["candidates"]
    unmatched=doc["unmatched_order_ids"]
    if doc["unresolved_claims"] or stats.get("orders_with_multiple_invoice_candidates")!=0:
        raise ValueError("Snapshot has unresolved duplicate claims")
    if len(candidates)!=stats["unique_identity_date_amount_candidate"] or len(unmatched)!=stats["orders_without_invoice_candidate"]:
        raise ValueError("Incomplete snapshot")
    if len(doc["unmatched_invoice_uuids"])!=stats.get("no_candidate",0):
        raise ValueError("Incomplete unmatched invoice list")
    if sum(Counter(r["classification"] for r in candidates).values())!=len(candidates):
        raise ValueError("Invalid classifications")
    for reason,count in Counter(r["classification"] for r in candidates).items():
        if stats.get(reason)!=count:
            raise ValueError("Classification count mismatch")
    rows=[]
    seen_orders=set()
    seen_invoices=set()
    for r in candidates:
        oid,uid=order_id(r["order_id"]),invoice_id(r["invoice_uuid"])
        if oid in seen_orders or uid in seen_invoices:
            raise ValueError("Duplicate candidate")
        seen_orders.add(oid)
        seen_invoices.add(uid)
        rows.append((oid,uid,classify(r),r["classification"],
                     json.dumps(r["line_diagnostics"],sort_keys=True)))
    for oid in unmatched:
        oid=order_id(oid)
        if oid in seen_orders:
            raise ValueError("Duplicate unmatched order")
        seen_orders.add(oid)
        rows.append((oid,None,"unmatched","no_invoice_candidate","{}"))
    unmatched_ids=[invoice_id(x) for x in doc["unmatched_invoice_uuids"]]
    if len(set(unmatched_ids))!=len(unmatched_ids) or seen_invoices.intersection(unmatched_ids):
        raise ValueError("Conflicting unmatched invoices")
    return sorted(rows)

def stage(snapshot_path):
    if not ROOT.is_mount():
        raise RuntimeError("Persistent /var/data mount required")
    if snapshot_path.parent.resolve()!=ROOT or not re.fullmatch(r"historical-audit-[0-9a-f]{32}\.json",snapshot_path.name) or snapshot_path.is_symlink():
        raise ValueError("Expected an audit snapshot in /var/data")
    shop=os.environ["SHOPIFY_SHOP_DOMAIN"].strip().lower()
    raw=snapshot_path.read_bytes()
    fingerprint=hashlib.sha256(raw).hexdigest()
    doc=json.loads(raw)
    rows=parse_snapshot(doc,shop)
    dbpath=ROOT/"historical_links.sqlite3"
    if dbpath.is_symlink():
        raise RuntimeError("Unexpected database symlink")
    # Keep historical candidate data private and separate from the operational ledger.
    old_mask=os.umask(0o077)
    try:
        db=sqlite3.connect(dbpath,timeout=10)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS audit_metadata(
                id INTEGER PRIMARY KEY CHECK(id=1), snapshot_sha TEXT NOT NULL, shop TEXT NOT NULL,
                window_start TEXT NOT NULL, window_end TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS historical_links(
                order_id TEXT PRIMARY KEY, invoice_uuid TEXT UNIQUE, status TEXT NOT NULL
                  CHECK(status IN ('exact_candidate','rounding_candidate','review','unmatched')),
                reason TEXT NOT NULL, diagnostics TEXT NOT NULL)""")
            existing=db.execute("SELECT snapshot_sha,shop FROM audit_metadata WHERE id=1").fetchone()
            if existing:
                if existing!=(fingerprint,shop) or db.execute("SELECT * FROM historical_links ORDER BY order_id").fetchall()!=rows:
                    raise RuntimeError("Different snapshot or changed data; refusing to overwrite")
                print("LINKS ALREADY STAGED",flush=True)
            else:
                if db.execute("SELECT COUNT(*) FROM historical_links").fetchone()[0]:
                    raise RuntimeError("Existing links without audit metadata")
                db.executemany("INSERT INTO historical_links VALUES(?,?,?,?,?)",rows)
                db.execute("INSERT INTO audit_metadata VALUES(1,?,?,?,?)",(fingerprint,shop,doc["start"],doc["end"]))
            if db.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                raise RuntimeError("Database integrity check failed")
            db.commit()
            for status,count in db.execute("SELECT status,COUNT(*) FROM historical_links GROUP BY status ORDER BY status"):
                print("LINKS RESULT",status,"=",count,flush=True)
            print("LINKS TOTAL:",len(rows),flush=True)
            for oid,uid,status,reason,diag in rows:
                if status in ("review","unmatched"):
                    print("LINKS EXCEPTION order_id="+oid,"invoice_uuid="+(uid or "-"),"reason="+reason,flush=True)
            print("LINKS SAVED:",dbpath,flush=True)
            print("NO ACTIVE LEDGER IMPORT; NO SHOPIFY OR INFAKT CHANGES",flush=True)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
    finally:
        os.umask(old_mask)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage",required=True,type=Path)
    args=parser.parse_args()
    stage(args.stage)

if __name__=="__main__":
    main()
