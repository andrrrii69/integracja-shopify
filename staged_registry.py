"""Read the complete staged registry without authorizing any fiscal write."""
import json
import sqlite3
from pathlib import Path
from invoice_ledger import canonical, verified_uuid
import shopify_auth

ROOT=Path("/var/data")

def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def read(name,root):
    path=root/name
    require(path.is_file() and not path.is_symlink(),"Missing or unsafe staged registry: "+name)
    return sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)

def load(root=ROOT,shop=None):
    shop=shop or shopify_auth.shop_domain()
    with read("historical_links.sqlite3",root) as db:
        sha,stored_shop=db.execute("SELECT snapshot_sha,shop FROM audit_metadata WHERE id=1").fetchone()
        require(stored_shop==shop,"Audit/shop mismatch")
        links={oid:(uid,status) for oid,uid,status in db.execute("SELECT order_id,invoice_uuid,status FROM historical_links")}
    with read("historical_baselines.sqlite3",root) as db:
        audits=db.execute("SELECT snapshot_sha,expected_count,completed FROM baseline_audits").fetchall()
        require(len(audits)==1 and audits[0][0]==sha and audits[0][2]==1,"Incomplete baseline audit")
        rows=db.execute("SELECT order_id,invoice_uuid,status,payload FROM baseline_candidates WHERE snapshot_sha=?",(sha,)).fetchall()
        require(len(rows)==audits[0][1],"Baseline count mismatch")
    records={}
    used={u for u,_ in links.values() if u}
    def add(oid,uid,payload):
        require(oid.isdecimal() and verified_uuid(uid)==uid,"Invalid staged identity")
        p=json.loads(payload)
        require(bool(p["invoice_number"]) and isinstance(p["sale_ids"],list) and
                len(set(p["sale_ids"]))==len(p["sale_ids"]) and isinstance(p["shopify_rows"],list),"Invalid staged payload")
        canonical(p["invoice_rows"])
        require(all(r.get("flat_rate_tax_symbol")=="5.5" for r in p["invoice_rows"]),"Unexpected staged flat rate")
        require({r["key"] for r in p["invoice_rows"]}=={r["key"] for r in p["shopify_rows"]},"Staged keys mismatch")
        require(isinstance(p["indexed_correction_uuids"],list) and len(set(p["indexed_correction_uuids"]))==len(p["indexed_correction_uuids"]),"Invalid correction history")
        require(oid not in records,"Duplicate staged order")
        records[oid]=dict(p,invoice_uuid=uid)
    for oid,uid,status,payload in rows:
        require(oid in links and links[oid][0]==uid,"Historical identity conflict")
        if status=="baseline_candidate":
            add(oid,uid,payload)
    incremental=root/"cutover_baselines.sqlite3"
    if incremental.exists():
        with read(incremental.name,root) as db:
            require(db.execute("SELECT snapshot_sha,shop FROM metadata WHERE id=1").fetchone()==(sha,shop),"Incremental audit mismatch")
            for oid,uid,payload in db.execute("SELECT order_id,invoice_uuid,payload FROM cutover_baselines"):
                require(oid not in links and uid not in used,"Incremental identity conflict")
                add(oid,uid,payload)
                used.add(uid)
                links[oid]=(uid,"incremental_candidate")
    return records,{oid:status for oid,(_,status) in links.items()}
