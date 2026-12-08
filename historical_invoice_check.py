"""Read-only sample of historical invoice matches. No imports, no document writes.

Run interactively in Render Shell. Production inFakt credential is read via
getpass only, never persisted or passed to the running application.
"""
import getpass
import re
import sys
import unicodedata
import uuid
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

def norm(value):
    return "".join(c for c in unicodedata.normalize("NFKC",str(value or "")).casefold() if c.isalnum())

def identities(name,company,street,zip_code,city):
    names={norm(name),norm(company)}-{""}
    address=(norm(street),norm(zip_code),norm(city))
    return {(n,*address) for n in names} if all(address) else set()

def main():
    if not sys.stdin.isatty():
        raise RuntimeError("Interactive Shell required")
    start=datetime.now(ZoneInfo("Europe/Warsaw"))-timedelta(days=30)
    query="created_at:>='"+start.isoformat()+"'"
    orders={}
    by_signature=defaultdict(set)
    cursor=None
    for _ in range(50):
        conn=shopify_auth.graphql(QUERY,{"q":query,"cursor":cursor})["orders"]
        for o in conn["nodes"]:
            created=datetime.fromisoformat(o["createdAt"].replace("Z","+00:00"))
            if created<start:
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
        response=session.get(BASE+path,params=params,timeout=25,allow_redirects=False)
        if response.status_code!=200:
            raise RuntimeError("inFakt GET HTTP "+str(response.status_code))
        return response.json()
    listing=get("/invoices.json",{"limit":30})
    items=listing if isinstance(listing,list) else listing.get("entities",listing.get("items"))
    if not isinstance(items,list):
        raise RuntimeError("Unexpected invoice list format")
    stats=Counter()
    claimed=defaultdict(set)
    for item in items[:30]:
        uid=str(uuid.UUID(str(item["uuid"])))
        inv=get("/invoices/"+uid+".json")
        if inv.get("currency")!="PLN" or inv.get("kind") not in (None,"vat"):
            stats["unsupported_type_or_currency"]+=1
            continue
        date=inv.get("sale_date") or inv.get("invoice_date")
        if not isinstance(date,str) or date<start.date().isoformat():
            stats["outside_period_or_missing_date"]+=1
            continue
        raw=inv.get("gross_price")
        if type(raw) is not int:
            stats["unverified_amount_format"]+=1
            continue
        stats["in_scope"]+=1
        ext=str(inv.get("external_id") or "")
        if re.fullmatch(r"[0-9]+",ext):
            stats["external_id_present"]+=1
            if ext in orders and raw==orders[ext][0] and date in orders[ext][1]:
                stats["external_id_amount_date_match"]+=1
                claimed[ext].add(uid)
            else:
                stats["external_id_unverified"]+=1
            continue
        stats["external_id_absent"]+=1
        name=" ".join(filter(None,[inv.get("client_first_name"),inv.get("client_last_name")]))
        candidates=set()
        for identity in identities(name,inv.get("client_company_name"),inv.get("client_street"),inv.get("client_post_code"),inv.get("client_city")):
            candidates.update(by_signature.get((date,raw,identity),set()))
        if len(candidates)==1:
            stats["unique_identity_date_amount_candidate"]+=1
            claimed[next(iter(candidates))].add(uid)
        elif candidates:
            stats["ambiguous_candidate"]+=1
        else:
            stats["no_candidate"]+=1
    stats["orders_with_multiple_invoice_candidates"]=sum(len(v)>1 for v in claimed.values())
    for k,v in sorted(stats.items()):
        print("HISTORY RESULT",k,"=",v,flush=True)
    print("HISTORY READ ONLY; NO IMPORT, DOCUMENTS OR SHOPIFY CHANGES",flush=True)

if __name__=="__main__":
    try:
        main()
    except (ValueError,TypeError,KeyError,RuntimeError,requests.RequestException) as exc:
        print("HISTORY STOP:",type(exc).__name__,flush=True)
        if type(exc) is RuntimeError:
            print(str(exc),flush=True)
        sys.exit(1)
