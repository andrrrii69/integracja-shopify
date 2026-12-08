"""Read-only 30-day historical invoice audit. No imports, no document writes.

Run interactively in Render Shell. Production inFakt credential is read via
getpass only, never persisted or passed to the running application.
"""
import getpass
import json
import os
import tempfile
import re
import sys
import unicodedata
import uuid
import time
from decimal import Decimal
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
import shopify_auth
from corrections import money, shop_amount

BASE="https://api.infakt.pl/api/v3"
QUERY="""query HistoricalOrders($q:String!, $cursor:String) {
 orders(first:100,query:$q,after:$cursor,sortKey:CREATED_AT,reverse:true) {
  pageInfo { hasNextPage endCursor }
  nodes { id createdAt originalTotalPriceSet { shopMoney { amount currencyCode } }
   billingAddress { name company address1 address2 zip city }
  }
 }
}"""

ORIGINAL_SALES="""query OriginalSales($id:ID!) {
 order(id:$id) {
  agreements(first:30) {
   pageInfo { hasNextPage }
   nodes { reason sales(first:50) {
    pageInfo { hasNextPage }
    nodes {
     id actionType lineType quantity
     totalAmount { shopMoney { amount currencyCode } }
     totalTaxAmount { shopMoney { amount currencyCode } }
     ... on ProductSale { lineItem { title } }
     ... on ShippingLineSale { shippingLine { title } }
    }
   } }
  }
 }
}"""

def title_key(value):
    return " ".join(unicodedata.normalize("NFC",str(value or "")).split()).casefold()

def whole(value):
    d=Decimal(str(value))
    if not d.is_finite() or d!=d.to_integral_value():
        raise ValueError("Nonintegral invoice value")
    return int(d)

def add_line(groups,title,qty,gross,tax):
    key=title_key(title)
    if not key or qty<=0 or gross<0 or tax<0 or tax>gross:
        raise ValueError("Unsupported line")
    if gross==0 and tax==0:
        return
    row=groups[key]
    row[0]+=qty
    row[1]+=gross
    row[2]+=tax

def original_line_check(oid,invoice,expected_total,details=None):
    order=shopify_auth.graphql(ORIGINAL_SALES,{"id":"gid://shopify/Order/"+oid})["order"]
    if not order:
        return "line_history_unavailable"
    conn=order["agreements"]
    if conn["pageInfo"]["hasNextPage"]:
        return "line_history_pagination_review"
    orig=[a for a in conn["nodes"] if a["reason"]=="ORDER"]
    if len(orig)!=1 or orig[0]["sales"]["pageInfo"]["hasNextPage"]:
        return "line_history_pagination_review"
    sales=orig[0]["sales"]["nodes"]
    if len({s["id"] for s in sales})!=len(sales):
        return "line_history_duplicate_review"
    expected=defaultdict(lambda:[0,0,0])
    actual=defaultdict(lambda:[0,0,0])
    try:
        for sale in sales:
            gross=money(shop_amount(sale["totalAmount"]))
            tax=money(shop_amount(sale["totalTaxAmount"]))
            if not gross and not tax:
                continue
            if sale["actionType"]!="ORDER":
                return "line_history_action_review"
            if sale["lineType"]=="PRODUCT" and sale.get("lineItem"):
                title=sale["lineItem"]["title"]
                qty=whole(sale["quantity"])
            elif sale["lineType"]=="SHIPPING" and sale.get("shippingLine"):
                title="Wysyłka - "+sale["shippingLine"]["title"]
                qty=1
            else:
                return "line_history_type_review"
            add_line(expected,title,qty,gross,tax)
        if sum(v[1] for v in expected.values())!=expected_total:
            return "original_sales_total_review"
        services=invoice.get("services")
        if not isinstance(services,list):
            return "invoice_services_missing"
        for line in services:
            add_line(actual,line["name"],whole(line["quantity"]),whole(line["gross_price"]),whole(line["tax_price"]))
        if details is not None:
            common=expected.keys() & actual.keys()
            details.update({
                "max_abs_line_gross_delta":max((abs(actual[k][1]-expected[k][1]) for k in common),default=0),
                "max_abs_line_tax_delta":max((abs(actual[k][2]-expected[k][2]) for k in common),default=0),
                "gross_total_delta":sum(v[1] for v in actual.values())-sum(v[1] for v in expected.values()),
                "tax_total_delta":sum(v[2] for v in actual.values())-sum(v[2] for v in expected.values()),
                "missing_or_extra_names":len(expected.keys() ^ actual.keys()),
            })
        if {k:v[0] for k,v in expected.items()}!={k:v[0] for k,v in actual.items()}:
            return "line_names_or_quantities_review"
        if {k:v[1] for k,v in expected.items()}!={k:v[1] for k,v in actual.items()}:
            return "line_gross_rounding_review"
        if dict(expected)!=dict(actual):
            return "line_vat_rounding_review"
        return "line_exact_candidate"
    except (ValueError,TypeError,KeyError,ArithmeticError):
        return "line_format_review"

def norm(value):
    return "".join(c for c in unicodedata.normalize("NFKC",str(value or "")).casefold() if c.isalnum())

def identities(name,company,street,zip_code,city):
    names={norm(name),norm(company)}-{""}
    address=(norm(street),norm(zip_code),norm(city))
    return {(n,*address) for n in names} if all(address) else set()

def save_candidate_snapshot(snapshot):
    """Write a private, separate audit snapshot, never the active ledger."""
    directory="/var/data"
    if not os.path.isdir(directory) or not os.path.ismount(directory):
        raise RuntimeError("Persistent /var/data mount required; no audit snapshot saved")
    fd,temp=tempfile.mkstemp(prefix=".historical-audit-",dir=directory)
    target=os.path.join(directory,"historical-audit-"+uuid.uuid4().hex+".json")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as handle:
            json.dump(snapshot,handle,ensure_ascii=False,sort_keys=True,allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp,target)
        dirfd=os.open(directory,os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        return target
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def main():
    if not sys.stdin.isatty():
        raise RuntimeError("Interactive Shell required")
    if sys.argv[1:] not in ([],["--save-candidates"]):
        raise RuntimeError("Use --save-candidates to save a separate local audit snapshot")
    save_snapshot=sys.argv[1:]==["--save-candidates"]
    end=datetime.now(ZoneInfo("Europe/Warsaw"))
    start=end-timedelta(days=30)
    query="created_at:>='"+start.isoformat()+"' created_at:<='"+end.isoformat()+"'"
    orders={}
    by_signature=defaultdict(set)
    cursor=None
    for _ in range(50):
        conn=shopify_auth.graphql(QUERY,{"q":query,"cursor":cursor})["orders"]
        for o in conn["nodes"]:
            created=datetime.fromisoformat(o["createdAt"].replace("Z","+00:00"))
            if created<start or created>end:
                continue
            oid=o["id"].rsplit("/",1)[-1]
            amount=money(shop_amount(o["originalTotalPriceSet"]))
            date=created.date().isoformat()
            localdate=created.astimezone(ZoneInfo("Europe/Warsaw")).date().isoformat()
            orders[oid]=(amount,{date,localdate})
            b=o.get("billingAddress") or {}
            street=" ".join(filter(None,[b.get("address1"),b.get("address2")]))
            for identity in identities(b.get("name"),b.get("company"),street,b.get("zip"),b.get("city")):
                for d in {date,localdate}:
                    by_signature[(d,amount,identity)].add(oid)
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor=conn["pageInfo"]["endCursor"]
    else:
        raise RuntimeError("Shopify pagination limit reached")
    print("HISTORY SHOPIFY ORDERS:",len(orders),flush=True)
    print("HISTORY ORDERS WITH MATCHABLE ADDRESS:",len(set().union(*by_signature.values())) if by_signature else 0,flush=True)
    key=getpass.getpass("Production inFakt API key (hidden; read-only audit): ").strip()
    if not key:
        raise RuntimeError("Missing API key")
    session=requests.Session()
    session.headers.update({"X-inFakt-ApiKey":key,"Accept":"application/json"})
    def get(path,params=None):
        for attempt in range(4):
            time.sleep(0.25)
            response=session.get(BASE+path,params=params,timeout=25,allow_redirects=False)
            if response.status_code==429 and attempt<3:
                try:
                    delay=min(60,max(2,int(response.headers.get("Retry-After","5"))))
                except ValueError:
                    delay=5
                print("HISTORY RATE LIMIT; retrying read",flush=True)
                time.sleep(delay)
                continue
            if response.status_code!=200:
                raise RuntimeError("inFakt GET HTTP "+str(response.status_code))
            return response.json()
        raise RuntimeError("inFakt read retry limit")
    stats=Counter()
    claimed=defaultdict(set)
    unique_candidates={}
    seen=set()
    unmatched_invoices=[]
    candidate_rows=[]
    delta_hist=Counter()
    # Fixed date filter and offset; do not assume limit>10 is honored.
    offset=0
    date_from=(start.date()-timedelta(days=1)).isoformat()
    date_to=(end.date()+timedelta(days=1)).isoformat()
    for page in range(250):
        listing=get("/invoices.json",{"limit":10,"offset":offset,
            "q[invoice_date_gteq]":date_from,"q[invoice_date_lteq]":date_to})
        items=listing if isinstance(listing,list) else listing.get("entities",listing.get("items"))
        if not isinstance(items,list):
            raise RuntimeError("Unexpected invoice list format")
        if not items:
            break
        ids=[str(uuid.UUID(str(item["uuid"]))) for item in items]
        if len(set(ids))!=len(ids) or set(ids)&seen:
            raise RuntimeError("Invoice pagination repeated rows; audit incomplete")
        seen.update(ids)
        offset+=len(ids)
        for item,uid in zip(items,ids):
            issue=item.get("invoice_date")
            if isinstance(issue,str) and not date_from<=issue<=date_to:
                raise RuntimeError("Invoice date filter not honored; audit incomplete")
            # Verify details rather than relying on fields omitted from list response.
            inv=get("/invoices/"+uid+".json")
            if inv.get("uuid")!=uid:
                raise RuntimeError("Invoice readback UUID mismatch")
            if inv.get("currency")!="PLN" or inv.get("kind") not in (None,"vat"):
                stats["unsupported_type_or_currency"]+=1
                continue
            date=inv.get("sale_date") or inv.get("invoice_date")
            if not isinstance(date,str) or not date_from<=date<=date_to:
                stats["outside_period_or_missing_date"]+=1
                continue
            raw=inv.get("gross_price")
            if type(raw) is not int:
                stats["unverified_amount_format"]+=1
                continue
            stats["in_scope"]+=1
            name=" ".join(filter(None,[inv.get("client_first_name"),inv.get("client_last_name")]))
            candidates=set()
            for identity in identities(name,inv.get("client_company_name"),inv.get("client_street"),inv.get("client_post_code"),inv.get("client_city")):
                candidates.update(by_signature.get((date,raw,identity),set()))
            ext=str(inv.get("external_id") or "")
            if re.fullmatch(r"[0-9]+",ext):
                stats["external_id_present"]+=1
                if candidates=={ext}:
                    stats["external_id_identity_amount_date_match"]+=1
                else:
                    stats["external_id_unverified"]+=1
                    for oid in candidates|({ext} if ext in orders else set()):
                        claimed[oid].add(uid)
                    continue
            else:
                stats["external_id_absent"]+=1
            for oid in candidates:
                claimed[oid].add(uid)
            if len(candidates)==1:
                stats["unique_identity_date_amount_candidate"]+=1
                unique_candidates[uid]=(next(iter(candidates)),{"services":inv.get("services")})
            elif candidates:
                stats["ambiguous_candidate"]+=1
            else:
                stats["no_candidate"]+=1
                unmatched_invoices.append(uid)
        if page%5==0:
            print("HISTORY SCAN invoices:",len(seen),flush=True)
    else:
        raise RuntimeError("Invoice pagination limit reached; audit incomplete")
    stats["invoices_scanned"]=len(seen)
    stats["orders_with_multiple_invoice_candidates"]=sum(len(v)>1 for v in claimed.values())
    stats["orders_without_invoice_candidate"]=len(set(orders)-set(claimed))
    # A unique candidate must be unique in both directions. No automatic import.
    for i,(uid,(oid,invoice)) in enumerate(unique_candidates.items(),1):
        if len(claimed[oid])!=1:
            stats["duplicate_candidate_review"]+=1
            continue
        time.sleep(0.15)
        details={}
        result=original_line_check(oid,invoice,orders[oid][0],details)
        stats[result]+=1
        candidate_rows.append({"order_id":oid,"invoice_uuid":uid,"classification":result,"line_diagnostics":details})
        if result in ("line_gross_rounding_review","line_vat_rounding_review") and details:
            delta_hist[(result,details["max_abs_line_gross_delta"],details["max_abs_line_tax_delta"])]+=1
        if i%50==0:
            print("HISTORY LINE CHECKS:",i,"/",len(unique_candidates),flush=True)
    for k,v in sorted(stats.items()):
        print("HISTORY RESULT",k,"=",v,flush=True)
    for (reason,gross,tax),count in sorted(delta_hist.items()):
        print("HISTORY DELTA",reason,"max_line_gross_grosze=",gross,"max_line_vat_grosze=",tax,"orders=",count,flush=True)
    print("HISTORY FULL PAGINATION COMPLETED",flush=True)
    if save_snapshot:
        target=save_candidate_snapshot({
            "schema":1,"purpose":"unapproved_candidates_only","shop":shopify_auth.shop_domain(),
            "start":start.isoformat(),"end":end.isoformat(),"stats":dict(stats),
            "candidates":candidate_rows,
            "unmatched_order_ids":sorted(set(orders)-set(claimed)),
            "unmatched_invoice_uuids":sorted(unmatched_invoices),
            "unresolved_claims":{oid:sorted(uids) for oid,uids in claimed.items() if len(uids)>1},
        })
        print("HISTORY SNAPSHOT SAVED:",target,flush=True)
        print("HISTORY CANDIDATES SAVED:",len(candidate_rows),flush=True)
    print("HISTORY READ ONLY; NO ACTIVE IMPORT, DOCUMENTS OR SHOPIFY CHANGES",flush=True)

if __name__=="__main__":
    try:
        main()
    except (ValueError,TypeError,KeyError,RuntimeError,requests.RequestException) as exc:
        print("HISTORY STOP:",type(exc).__name__,flush=True)
        if type(exc) is RuntimeError:
            print(str(exc),flush=True)
        sys.exit(1)
