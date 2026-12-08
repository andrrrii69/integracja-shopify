"""Read-only incremental cutover inventory; does not activate any mapping.
Checks only orders created after the original audit, plus queued unmapped IDs.
No production invoice writes, no Shopify mutations, no automatic retries of writes.
"""
import getpass
import json
import os
import sqlite3
import sys
import warnings
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
import shopify_auth
from historical_invoice_check import QUERY, identities, original_line_check
from historical_links import classify
from corrections import money, shop_amount
from historical_baselines import service, shop_state, map_rows, QUERY as STATE_QUERY
from historical_balances_check import amounts

ROOT=Path("/var/data")
BASE="https://api.infakt.pl/api/v3"
def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def read(name):
    return sqlite3.connect("file:"+str(ROOT/name)+"?mode=ro",uri=True)

def dt(v):
    return datetime.fromisoformat(v.replace("Z","+00:00"))

def get_all_orders(start,end):
    cursor=None
    seen={}
    query="created_at:>='"+start.isoformat()+"' created_at:<='"+end.isoformat()+"'"
    for _ in range(100):
        conn=shopify_auth.graphql(QUERY,{"q":query,"cursor":cursor})["orders"]
        for o in conn["nodes"]:
            oid=o["id"].rsplit("/",1)[-1]
            require(oid not in seen,"Duplicate Shopify pagination")
            if start<=dt(o["createdAt"])<=end:
                seen[oid]=o
        if not conn["pageInfo"]["hasNextPage"]:
            return seen
        cursor=conn["pageInfo"]["endCursor"]
    raise RuntimeError("Incomplete order scan")

def save_stage(sha,shop,rows,linked):
    """Atomic append-only local staging. Existing baselines are never replaced."""
    path=ROOT/"cutover_baselines.sqlite3"
    require(not path.is_symlink(),"Unexpected database symlink")
    old=os.umask(0o077)
    try:
        db=sqlite3.connect(path,timeout=10)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS metadata (
                id INTEGER PRIMARY KEY CHECK(id=1), snapshot_sha TEXT NOT NULL, shop TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS cutover_baselines (
                order_id TEXT PRIMARY KEY, invoice_uuid TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO metadata VALUES(1,?,?)",(sha,shop))
            require(db.execute("SELECT snapshot_sha,shop FROM metadata WHERE id=1").fetchone()==(sha,shop),"Staging metadata mismatch")
            used={u for u in linked.values() if u}
            added=0
            for oid,uid,payload in rows:
                require(oid not in linked and uid not in used,"Historical link conflict")
                prior=db.execute("SELECT invoice_uuid FROM cutover_baselines WHERE order_id=?",(oid,)).fetchone()
                if prior:
                    require(prior==(uid,),"Changed candidate identity; manual review required")
                    continue
                db.execute("INSERT INTO cutover_baselines VALUES(?,?,?)",(oid,uid,payload))
                added+=1
            require(db.execute("PRAGMA quick_check").fetchone()[0]=="ok","Staging integrity failure")
            total=db.execute("SELECT COUNT(*) FROM cutover_baselines").fetchone()[0]
            db.commit()
            print("CUTOVER STAGED NEW:",added,flush=True)
            print("CUTOVER STAGED TOTAL:",total,flush=True)
        finally:
            db.close()
    finally:
        os.umask(old)


def main():
    require(sys.argv[1:] in (["--check"],["--stage"],["--stage-auto"]),"Use --check, --stage or --stage-auto")
    auto=sys.argv[1:]==["--stage-auto"]
    stage=sys.argv[1:]!=["--check"]
    require(ROOT.is_mount() and os.getenv("CORRECTIONS_MODE")=="preview" and
            os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl","Preview/Sandbox runtime required")
    with read("historical_links.sqlite3") as db:
        sha,shop,end=db.execute("SELECT snapshot_sha,shop,window_end FROM audit_metadata WHERE id=1").fetchone()
        require(shop==shopify_auth.shop_domain(),"Wrong shop")
        linked=dict(db.execute("SELECT order_id,invoice_uuid FROM historical_links"))
    if (ROOT/"cutover_baselines.sqlite3").exists():
        with read("cutover_baselines.sqlite3") as db:
            require(db.execute("SELECT snapshot_sha,shop FROM metadata WHERE id=1").fetchone()==(sha,shop),"Incremental metadata mismatch")
            for oid,invoice_uuid in db.execute("SELECT order_id,invoice_uuid FROM cutover_baselines"):
                require(oid not in linked and invoice_uuid not in linked.values(),"Incremental identity conflict")
                linked[oid]=invoice_uuid
    now=datetime.now(ZoneInfo("Europe/Warsaw"))
    boundary=max(dt(end),now-timedelta(days=28))
    # Include adjacent orders to detect identity/date/amount collisions at the boundary.
    orders=get_all_orders(boundary-timedelta(days=1),now)
    gaps={oid for oid,o in orders.items() if dt(o["createdAt"])>boundary and oid not in linked}
    print("CUTOVER GAP ORDERS:",len(gaps),flush=True)
    if not gaps:
        print("CUTOVER NO NEW ORDERS; NO REMOTE WRITES",flush=True)
        return
    by_sig=defaultdict(set)
    for oid,o in orders.items():
        b=o.get("billingAddress") or {}
        street=" ".join(filter(None,[b.get("address1"),b.get("address2")]))
        timestamp=dt(o["createdAt"])
        dates={timestamp.date().isoformat(),timestamp.astimezone(ZoneInfo("Europe/Warsaw")).date().isoformat()}
        for ident in identities(b.get("name"),b.get("company"),street,b.get("zip"),b.get("city")):
            for day in dates:
                by_sig[(day,money(shop_amount(o["originalTotalPriceSet"])),ident)].add(oid)
    # Do not let getpass fall back to echoing the secret.
    if auto:
        key=os.getenv("INFAKT_PRODUCTION_API_KEY","").strip()
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            key=getpass.getpass("Production inFakt key (hidden; GET only): ").strip()
    require(bool(key),"Missing production key")
    session=requests.Session()
    session.headers.update({"X-inFakt-ApiKey":key,"Accept":"application/json"})
    def get(path,params=None):
        r=session.get(BASE+path,params=params,timeout=25,allow_redirects=False)
        require(r.status_code==200,"inFakt GET HTTP "+str(r.status_code))
        return r.json()
    def scan(path,params):
        offset=0
        seen=set()
        for _ in range(2500):
            d=get(path,dict(params,limit=10,offset=offset))
            items=d if isinstance(d,list) else d.get("entities",d.get("items"))
            require(isinstance(items,list),"Unexpected pagination")
            if not items:
                return
            ids=[str(uuid.UUID(str(x["uuid"]))) for x in items]
            require(len(set(ids))==len(ids) and not seen.intersection(ids),"Repeated page")
            seen.update(ids)
            offset+=len(ids)
            yield from items
        raise RuntimeError("Incomplete inFakt scan")
    date_from=(min(dt(orders[oid]["createdAt"]).astimezone(ZoneInfo("Europe/Warsaw")).date() for oid in gaps)-timedelta(days=1)).isoformat()
    date_to=(now.date()+timedelta(days=1)).isoformat()
    claimed=defaultdict(list)
    used={u for u in linked.values() if u}
    ambiguous=set()
    for item in scan("/invoices.json",{"q[invoice_date_gteq]":date_from,"q[invoice_date_lteq]":date_to}):
        uid=str(uuid.UUID(str(item["uuid"])))
        require(date_from<=item["invoice_date"]<=date_to,"Invoice date filter not honored")
        inv=get("/invoices/"+uid+".json")
        require(inv["uuid"]==uid,"Invoice UUID mismatch")
        if inv.get("currency")!="PLN" or inv.get("kind") not in (None,"vat"):
            continue
        name=" ".join(filter(None,[inv.get("client_first_name"),inv.get("client_last_name")]))
        candidates=set()
        for ident in identities(name,inv.get("client_company_name"),inv.get("client_street"),inv.get("client_post_code"),inv.get("client_city")):
            candidates.update(by_sig.get((inv.get("sale_date") or inv.get("invoice_date"),inv.get("gross_price"),ident),set()))
        ext=str(inv.get("external_id") or "")
        if ext.isdecimal() and candidates!={ext}:
            ambiguous.update((candidates|{ext})&gaps)
            continue
        if len(candidates)!=1 or uid in used:
            ambiguous.update(candidates&gaps)
            continue
        oid=next(iter(candidates))
        if oid in gaps:
            claimed[oid].append(inv)
    # The correction list is scanned once, not once per order.
    refs=set()
    for item in scan("/corrective_invoices.json",{}):
        ref=item.get("corrected_invoice_number")
        if not ref:
            uid=str(uuid.UUID(str(item["uuid"])))
            detail=get("/corrective_invoices/"+uid+".json")
            require(detail["uuid"]==uid,"Correction UUID mismatch")
            ref=detail.get("corrected_invoice_number")
        require(isinstance(ref,str) and bool(ref.strip()),"Missing correction reference")
        refs.add(ref.strip())
    stats=Counter()
    staged=[]
    for oid in sorted(gaps):
        category="review"
        reason="ambiguous_identity"
        if oid not in ambiguous:
            candidates=claimed[oid]
            if not candidates:
                reason="no_invoice_candidate"
            elif len(candidates)!=1:
                reason="multiple_invoice_candidates"
            else:
                inv=candidates[0]
                try:
                    require(inv.get("number") and inv["number"].strip() not in refs,"Existing corrections require replay")
                    require(inv.get("status") in ("issued","paid","sent","printed"),"Unsupported document status")
                    require(bool(inv.get("client_id")),"Missing client")
                    details={}
                    line_reason=original_line_check(oid,inv,money(shop_amount(orders[oid]["originalTotalPriceSet"])),details)
                    kind=classify({"classification":line_reason,"line_diagnostics":details})
                    require(kind in ("exact_candidate","rounding_candidate"),"Original lines require review")
                    o=shopify_auth.graphql(STATE_QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
                    require(o and o["id"]=="gid://shopify/Order/"+oid,"Order missing")
                    require(not o.get("cancelledAt") and all(a["reason"]=="ORDER" for a in o["agreements"]["nodes"]),"Changed order requires review")
                    expected,sales=shop_state(o)
                    actual=[service(s) for s in inv["services"]]
                    require(all(s.get("flat_rate_tax_symbol")=="5.5" for s in actual),"Flat rate not verified")
                    require(tuple(sum(s[k] for s in actual) for k in ("gross_price","net_price","tax_price"))==amounts(inv),"Invoice totals")
                    mapped=map_rows(actual,expected,kind=="rounding_candidate")
                    staged.append((oid,inv["uuid"],json.dumps({"invoice_number":inv["number"],"invoice_rows":mapped,"shopify_rows":expected,"sale_ids":sales,"shopify_updated_at":o["updatedAt"],"indexed_correction_uuids":[],"checked_at":now.isoformat()},sort_keys=True,ensure_ascii=False)))
                    category="candidate"
                    reason="verified_current_lines"
                except (ValueError,TypeError,KeyError,ArithmeticError,RuntimeError) as exc:
                    reason=str(exc) if type(exc) is RuntimeError else type(exc).__name__
        stats[category]+=1
        print("CUTOVER ORDER",oid,category,reason,flush=True)
    for k,v in sorted(stats.items()):
        print("CUTOVER RESULT",k,"=",v,flush=True)
    if stage:
        save_stage(sha,shop,staged,linked)
    print("CUTOVER CANDIDATES ONLY; NO ACTIVE IMPORT OR REMOTE WRITES",flush=True)

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("CUTOVER STOP",type(exc).__name__,str(exc) if type(exc) is RuntimeError else "",flush=True)
        sys.exit(1)
