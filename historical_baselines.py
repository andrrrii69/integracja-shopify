"""Read-only materialization of production invoice baselines into a separate registry.
No activation, remote writes or automatic retroactive corrections.
Each imported baseline still needs a fresh correction-history and Shopify check before use.
"""
import argparse
import getpass
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
import shopify_auth
from historical_corrections_check import uid, require, number
from historical_invoice_check import title_key, whole
from historical_balances_check import amounts

ROOT=Path("/var/data")
BASE="https://api.infakt.pl/api/v3"
QUERY="""query BaselineHistory($id:ID!) {
 order(id:$id) {
  id updatedAt displayFinancialStatus cancelledAt
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalTaxSet { shopMoney { amount currencyCode } }
  netPaymentSet { shopMoney { amount currencyCode } }
  agreements(first:30) {
   pageInfo { hasNextPage }
   nodes { id reason happenedAt sales(first:50) {
    pageInfo { hasNextPage }
    nodes { id actionType lineType quantity
     totalAmount { shopMoney { amount currencyCode } }
     totalTaxAmount { shopMoney { amount currencyCode } }
     taxes { taxLine { rate } amount { shopMoney { amount currencyCode } } }
     ... on ProductSale { lineItem { id title } }
     ... on ShippingLineSale { shippingLine { id title } }
    }
   } }
  }
 }
}"""
from corrections import money, shop_amount
from decimal import Decimal, ROUND_HALF_UP

class NeedsReview(ValueError):
    pass

def check(ok,code):
    if not ok:
        raise NeedsReview(code)

def service(s):
    out={k:s[k] for k in ("name","tax_symbol","unit","flat_rate_tax_symbol")
         if k in s and s[k] is not None}
    for k in ("quantity","unit_net_price","net_price","tax_price","gross_price"):
        out[k]=whole(s[k])
    check(isinstance(out.get("name"),str) and bool(out["name"].strip()),"service_name")
    check(str(out.get("tax_symbol")) in ("23","8","5"),"unsupported_vat")
    out["tax_symbol"]=str(out["tax_symbol"])
    if "flat_rate_tax_symbol" in out:
        out["flat_rate_tax_symbol"]=str(out["flat_rate_tax_symbol"])
    check(all(out[k]>=0 for k in ("quantity","unit_net_price","net_price","tax_price","gross_price")),"negative_service")
    check(out["quantity"]*out["unit_net_price"]==out["net_price"] and
          out["net_price"]+out["tax_price"]==out["gross_price"],"service_arithmetic")
    return out

def signature(s):
    return tuple(s[k] for k in ("name","tax_symbol","quantity","unit_net_price","net_price","tax_price","gross_price"))+(
        str(s.get("unit") or ""),str(s.get("flat_rate_tax_symbol") or ""))

def replay_one(state,doc):
    """Apply only unambiguous exact before/after groups.
    Unsupported response representations or partial-line corrections stay on review."""
    pairs=defaultdict(dict)
    for raw in doc["services"]:
        group=raw.get("group")
        side=raw.get("correction")
        check(group is not None and type(side) is bool,"correction_pair_fields")
        group=str(group)
        check(side not in pairs[group],"duplicate_pair_side")
        pairs[group][side]=service(raw)
    check(bool(pairs) and all(set(p)=={False,True} for p in pairs.values()),"incomplete_pairs")
    new=[dict(r) for r in state]
    additions=[]
    delta=[0,0,0]
    for pair in pairs.values():
        before,after=pair[False],pair[True]
        for i,k in enumerate(("gross_price","net_price","tax_price")):
            delta[i]+=after[k]-before[k]
        if before["quantity"]:
            hits=[i for i,r in enumerate(new) if signature(r)==signature(before)]
            check(len(hits)==1,"before_line_not_unique")
            new.pop(hits[0])
        if after["quantity"]:
            additions.append(after)
    check(tuple(delta)==amounts(doc),"correction_delta_mismatch")
    return new+additions

def shop_state(order):
    conn=order["agreements"]
    agreements=conn["nodes"]
    check(not conn["pageInfo"]["hasNextPage"] and bool(agreements),"agreement_pagination")
    check(all(not a["sales"]["pageInfo"]["hasNextPage"] for a in agreements),"sales_pagination")
    sales=[s for a in agreements for s in a["sales"]["nodes"]]
    check(len({s["id"] for s in sales})==len(sales),"duplicate_sale")
    groups={}
    adjustment=[0,0]
    # A ReturnShippingFee is a verified shipping charge, not a restocking
    # fee. Shopify can omit VAT on this fee, so keep the raw Shopify tax
    # reconciliation separate from the fiscal VAT derived from the exchanged
    # goods. The shop sells these goods at one rate; mixed rates require review.
    fee_vat_delta=0
    fee_context={s["id"]:a for a in agreements for s in a["sales"]["nodes"] if s["lineType"]=="FEE"}
    shipping={s["shippingLine"]["id"]:s["shippingLine"]["title"] for s in sales
              if s["lineType"]=="SHIPPING" and s.get("shippingLine")}
    for s in sales:
        g=money(shop_amount(s["totalAmount"]))
        t=money(shop_amount(s["totalTaxAmount"]))
        kind=s["lineType"]
        action=s["actionType"]
        if kind=="ADJUSTMENT":
            adjustment[0]+=g
            adjustment[1]+=t
            continue
        check(action in ("ORDER","RETURN") and (g>=0 if action=="ORDER" else g<=0),"sale_action")
        if kind=="PRODUCT" and s.get("lineItem"):
            item=s["lineItem"]
            key="product:"+item["id"].rsplit("/",1)[-1]
            name=item["title"]
            q=abs(whole(s["quantity"]))*(1 if action=="ORDER" else -1)
        elif kind=="SHIPPING":
            item=s.get("shippingLine")
            if not item:
                check(len(shipping)==1,"shipping_mapping")
                ident,name=next(iter(shipping.items()))
            else:
                ident,name=item["id"],item["title"]
            key="shipping:"+ident.rsplit("/",1)[-1]
            name="Wysyłka - "+name
            q=0
        elif kind=="FEE":
            fee=s.get("fee") or {}
            agreement=fee_context[s["id"]]
            exchanged=[x for x in agreement["sales"]["nodes"] if
                       x["lineType"]=="PRODUCT" and x["actionType"]=="ORDER"]
            returned=[x for x in agreement["sales"]["nodes"] if
                      x["lineType"]=="PRODUCT" and x["actionType"]=="RETURN"]
            # This fallback is explicitly limited to an exchange, with one
            # fee and both returned and newly sold products; the shop owner
            # confirmed this is always the new courier charge. Where fee
            # detail is accessible it must match the ReturnShippingFee type.
            policy=s.get("confirmed_exchange_shipping_policy") is True
            check(agreement["reason"]=="RETURN" and action=="ORDER" and g>0
                  and exchanged and returned,"unsupported_sale_type")
            if policy:
                check(not fee and sum(x["lineType"]=="FEE" for x in agreement["sales"]["nodes"])==1
                      and bool(re.fullmatch(r"gid://shopify/Sale/[0-9]+",s["id"])),
                      "exchange_shipping_policy_review")
            else:
                check(fee.get("__typename")=="ReturnShippingFee","unsupported_sale_type")
                check(bool(re.fullmatch(r"gid://shopify/Fee/[0-9]+",fee.get("id","")))
                      and money(shop_amount(fee["amountSet"]))==g
                      and fee.get("finalizedTaxAmountSet") is not None
                      and money(shop_amount(fee["finalizedTaxAmountSet"]))==t,"exchange_shipping_fee_mismatch")
            rates={Decimal(str(x["taxLine"]["rate"])) for product in exchanged+returned
                   for x in product["taxes"]}
            check(len(rates)==1 and rates.issubset({Decimal(".23"),Decimal(".08"),Decimal(".05")})
                  and all(product["taxes"] for product in exchanged+returned),"exchange_shipping_tax_rate")
            rate=next(iter(rates))
            expected=int((Decimal(g)*rate/(1+rate)).quantize(Decimal("1"),rounding=ROUND_HALF_UP))
            if t:
                check(abs(t-expected)<=1 and
                      {Decimal(str(x["taxLine"]["rate"])) for x in s["taxes"]}==rates
                      and sum(money(shop_amount(x["amount"])) for x in s["taxes"])==t,
                      "exchange_shipping_tax_mismatch")
                vat=t
            else:
                check(not s["taxes"],"exchange_shipping_tax_mismatch")
                vat=expected
            key="shipping:exchange:sale:"+s["id"].rsplit("/",1)[-1]
            check(key not in groups,"duplicate_exchange_shipping_fee")
            groups[key]={"key":key,"name":"Ponowna wysyłka - wymiana","quantity":1,
                         "gross_price":g,"tax_price":vat,"rates":rates}
            fee_vat_delta+=vat-t
            continue
        else:
            raise NeedsReview("unsupported_sale_type")
        row=groups.setdefault(key,{"key":key,"name":name,"quantity":0,"gross_price":0,"tax_price":0,"rates":set()})
        check(row["name"]==name,"changed_line_name")
        row["quantity"]+=q
        row["gross_price"]+=g
        row["tax_price"]+=t
        if g or t:
            rates={Decimal(str(x["taxLine"]["rate"])) for x in s["taxes"]}
            check(sum(money(shop_amount(x["amount"])) for x in s["taxes"])==t,"sale_tax_breakdown")
            row["rates"].update(rates)
    check(adjustment==[0,0],"unallocated_adjustment")
    result=[]
    for key,r in groups.items():
        check(r["quantity"]>=0 and 0<=r["tax_price"]<=r["gross_price"],"negative_remaining_line")
        if not r["gross_price"] and not r["tax_price"]:
            continue
        if key.startswith("shipping:"):
            r["quantity"]=1
        check(r["quantity"]>0 and len(r["rates"])==1,"remaining_quantity_or_rate")
        rate=next(iter(r.pop("rates")))
        check(rate in (Decimal(".23"),Decimal(".08"),Decimal(".05")),"unsupported_shop_vat")
        r["tax_symbol"]=str(int(rate*100))
        result.append(r)
    check(sum(r["gross_price"] for r in result)==money(shop_amount(order["currentTotalPriceSet"])) and
          sum(r["tax_price"] for r in result)-fee_vat_delta==money(shop_amount(order["currentTotalTaxSet"])),"shop_total_mismatch")
    return sorted(result,key=lambda r:r["key"]),sorted(s["id"] for s in sales)

def map_rows(actual,expected,allow_rounding):
    """Only one exact title/rate match per invoice and Shopify line.
    Duplicate titles (e.g. variants) require more evidence rather than arbitrary pairing."""
    a=defaultdict(list)
    b=defaultdict(list)
    for r in actual:
        if r["gross_price"] or r["tax_price"]:
            a[(title_key(r["name"]),r["tax_symbol"])].append(r)
        elif r["quantity"]:
            raise NeedsReview("zero_value_invoice_line")
    for r in expected:
        b[(title_key(r["name"]),r["tax_symbol"])].append(r)
    check(a.keys()==b.keys(),"line_names_or_vat")
    mapped=[]
    for k in a:
        check(len(a[k])==len(b[k])==1,"duplicate_title_or_rate")
        x,y=a[k][0],b[k][0]
        check(x["quantity"]==y["quantity"],"remaining_quantity_mismatch")
        g=abs(x["gross_price"]-y["gross_price"])
        t=abs(x["tax_price"]-y["tax_price"])
        check((g==t==0) or (allow_rounding and g<=3 and t<=2),"remaining_line_amount_mismatch")
        mapped.append(dict(x,key=y["key"]))
    return sorted(mapped,key=lambda r:r["key"])

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index",required=True,type=Path)
    p=parser.parse_args().index
    require(sys.stdin.isatty() and ROOT.is_mount(),"Interactive Shell and persistent disk required")
    require(p.parent.resolve()==ROOT and not p.is_symlink() and
            bool(re.fullmatch(r"historical-correction-index-[0-9a-f]{32}\.json",p.name)),"Invalid index path")
    data=json.loads(p.read_bytes())
    require(data["schema"]==1 and data["purpose"]=="unapproved_correction_index" and
            data["shop"]==shopify_auth.shop_domain(),"Wrong index or shop")
    with sqlite3.connect("file:/var/data/historical_links.sqlite3?mode=ro",uri=True) as db:
        meta=db.execute("SELECT snapshot_sha,shop FROM audit_metadata WHERE id=1").fetchone()
        links=db.execute("SELECT order_id,invoice_uuid,status FROM historical_links WHERE invoice_uuid IS NOT NULL").fetchall()
    require(meta==(data["historical_snapshot_sha"],data["shop"]),"Audit hash mismatch")
    require(sorted(links)==sorted((x["order_id"],x["invoice_uuid"],x["link_status"]) for x in data["links"]),"Registry mismatch")
    selected=[x for x in data["links"] if x["category"] in ("no_correction_found","existing_corrections")]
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
            require(response.status_code==200,"GET HTTP "+str(response.status_code))
            return response.json()
        raise RuntimeError("Read retry limit")
    dbpath=ROOT/"historical_baselines.sqlite3"
    require(not dbpath.is_symlink(),"Unexpected database symlink")
    oldmask=os.umask(0o077)
    try:
        db=sqlite3.connect(dbpath,timeout=10)
    finally:
        os.umask(oldmask)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS baseline_candidates(
            order_id TEXT PRIMARY KEY, invoice_uuid TEXT UNIQUE NOT NULL, snapshot_sha TEXT NOT NULL,
            status TEXT NOT NULL, payload TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS baseline_audits(
            snapshot_sha TEXT PRIMARY KEY, source_index TEXT NOT NULL, expected_count INTEGER NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0)""")
        prior=db.execute("SELECT source_index,expected_count FROM baseline_audits WHERE snapshot_sha=?",(meta[0],)).fetchone()
        require(prior is None or prior==(p.name,len(selected)),"Different audit; refusing to overwrite")
        db.execute("INSERT OR IGNORE INTO baseline_audits VALUES(?,?,?,0)",(meta[0],p.name,len(selected)))
    stats=Counter()
    for i,link in enumerate(selected,1):
        oid=link["order_id"]
        inv_uuid=uid(link["invoice_uuid"])
        existing=db.execute("SELECT invoice_uuid,snapshot_sha,status FROM baseline_candidates WHERE order_id=?",(oid,)).fetchone()
        if existing:
            require(existing[:2]==(inv_uuid,meta[0]),"Conflicting local baseline")
            stats[existing[2]]+=1
            continue
        inv=get("/invoices/"+inv_uuid+".json")
        payload={"invoice_number":link["invoice_number"],"checked_at":datetime.now(ZoneInfo("Europe/Warsaw")).isoformat(),
                 "indexed_correction_uuids":[x["uuid"] for x in link["previous_correction_candidates"]]}
        status="review"
        try:
            check(uid(inv["uuid"])==inv_uuid and number(inv["number"])==link["invoice_number"] and
                  inv.get("currency")=="PLN" and inv.get("client_id"),"original_identity")
            check(inv.get("status") in ("issued","paid","sent","printed"),"original_status")
            actual=[service(s) for s in inv["services"] if whole(s["quantity"])>0]
            check(tuple(sum(r[k] for r in actual) for k in ("gross_price","net_price","tax_price"))==amounts(inv),"original_totals")
            pending=[]
            for c in link["previous_correction_candidates"]:
                d=get("/corrective_invoices/"+uid(c["uuid"])+".json")
                check(uid(d["uuid"])==uid(c["uuid"]) and number(d["number"])==c["number"] and
                      number(d["corrected_invoice_number"])==c["corrected_invoice_number"] and
                      d.get("currency")=="PLN" and d.get("client_id")==inv["client_id"],"correction_identity")
                check(d.get("status") in ("issued","paid","sent","printed"),"correction_status")
                pending.append(d)
            applied={link["invoice_number"]}
            while pending:
                options=[]
                for j,d in enumerate(pending):
                    if number(d["corrected_invoice_number"]) not in applied:
                        continue
                    try:
                        options.append((j,replay_one(actual,d)))
                    except (NeedsReview,KeyError,ValueError,TypeError,RuntimeError,ArithmeticError):
                        continue
                check(len(options)==1,"ambiguous_or_unreadable_correction_sequence")
                j,actual=options[0]
                applied.add(number(pending[j]["number"]))
                pending.pop(j)
            order=shopify_auth.graphql(QUERY,{"id":"gid://shopify/Order/"+oid})["order"]
            check(bool(order) and order["id"]=="gid://shopify/Order/"+oid,"order_identity")
            expected,sale_ids=shop_state(order)
            # Rounding tolerance is only for initial staging, never authorization.
            # Changed orders with no indexed correction remain on review if unequal.
            has_changes=any(a["reason"]!="ORDER" for a in order["agreements"]["nodes"])
            allow_rounding=(link["link_status"]=="rounding_candidate" and not has_changes) or bool(link["previous_correction_candidates"])
            mapped=map_rows(actual,expected,allow_rounding)
            payload.update({"invoice_rows":mapped,"shopify_rows":expected,"sale_ids":sale_ids,
                 "shopify_updated_at":order["updatedAt"],
                 "gross_delta":sum(r["gross_price"] for r in mapped)-sum(r["gross_price"] for r in expected),
                 "vat_delta":sum(r["tax_price"] for r in mapped)-sum(r["tax_price"] for r in expected)})
            status="baseline_candidate"
        except (ValueError,KeyError,TypeError,RuntimeError,ArithmeticError) as exc:
            if isinstance(exc,RuntimeError) and not isinstance(exc,NeedsReview):
                # Stop rather than mark remote API failures as accounting exceptions.
                raise
            payload["reason"]=str(exc) if isinstance(exc,NeedsReview) else type(exc).__name__
        with db:
            db.execute("INSERT INTO baseline_candidates VALUES(?,?,?,?,?)",(oid,inv_uuid,meta[0],status,json.dumps(payload,ensure_ascii=False,sort_keys=True)))
        stats[status]+=1
        if status=="review":
            stats["reason_"+payload["reason"]]+=1
        if i%50==0:
            print("BASELINE PROGRESS",i,"/",len(selected),flush=True)
    with db:
        require(db.execute("SELECT COUNT(*) FROM baseline_candidates WHERE snapshot_sha=?",(meta[0],)).fetchone()[0]==len(selected),"Incomplete baseline registry")
        require(db.execute("PRAGMA integrity_check").fetchone()[0]=="ok","Database integrity failure")
        db.execute("UPDATE baseline_audits SET completed=1 WHERE snapshot_sha=?",(meta[0],))
    for k,v in sorted(stats.items()):
        print("BASELINE RESULT",k,"=",v,flush=True)
    print("BASELINE SAVED:",dbpath,flush=True)
    print("NO ACTIVE IMPORT OR REMOTE WRITES; FRESH CORRECTION HISTORY REQUIRED",flush=True)
    db.close()

if __name__=="__main__":
    try:
        main()
    except (ValueError,TypeError,KeyError,RuntimeError,sqlite3.Error,requests.RequestException) as exc:
        print("BASELINE STOP:",type(exc).__name__,flush=True)
        if type(exc) is RuntimeError:
            print(str(exc),flush=True)
        sys.exit(1)
