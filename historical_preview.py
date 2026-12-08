"""Read-only correction proposals against staged historical baselines.
No remote fiscal writes, no live ledger updates, no inFakt credentials.
This is a Shopify-side preview; fresh inFakt verification is mandatory before issuance.
"""
import argparse
import json
import sqlite3
from collections import Counter
from datetime import datetime
from decimal import Decimal
import shopify_auth
from historical_baselines import QUERY, shop_state, NeedsReview
from corrections import exact_service_rows, ReviewRequired, fetch_order

LIST="""query UpdatedOrders($q:String!, $cursor:String) {
 orders(first:100,query:$q,sortKey:UPDATED_AT,reverse:true,after:$cursor) {
  pageInfo { hasNextPage endCursor }
  nodes { id updatedAt }
 }
}"""
def require(ok,reason):
    if not ok:
        raise NeedsReview(reason)

def index(rows):
    out={r["key"]:r for r in rows}
    require(len(out)==len(rows),"duplicate_key")
    return out

def financial(r):
    return tuple(r[k] for k in ("name","tax_symbol","quantity","gross_price","tax_price")) if r else None

def totals(rows):
    return tuple(sum(r[k] for r in rows) for k in ("gross_price","tax_price"))

def proposal(payload,shop_rows,sale_ids):
    old=index(payload["shopify_rows"])
    before=index(payload["invoice_rows"])
    target=index(shop_rows)
    old_ids=set(payload["sale_ids"])
    new_ids=set(sale_ids)
    require(len(new_ids)==len(sale_ids) and old_ids.issubset(new_ids),"sale_history_missing")
    require(old.keys()==before.keys(),"baseline_mapping_mismatch")
    changed=[k for k in sorted(old.keys()|target.keys()) if financial(old.get(k))!=financial(target.get(k))]
    if not changed:
        return {"category":"no_change","changed_lines":0}
    require(old_ids!=new_ids,"amount_changed_without_new_sales")
    after=dict(before)
    for k in changed:
        prior=old.get(k)
        actual=before.get(k)
        desired=target.get(k)
        # Full line removal reverses the actually invoiced amount, including old rounding.
        if desired is None:
            after.pop(k)
            continue
        if prior:
            require(financial(prior)==financial(actual),"changed_line_has_historical_rounding")
            require(prior["name"]==desired["name"] and prior["tax_symbol"]==desired["tax_symbol"],"changed_name_or_tax_rate")
        rate=Decimal(desired["tax_symbol"])/100
        pieces=exact_service_rows(k,desired["name"],desired["quantity"],desired["gross_price"],
                                  desired["tax_price"],rate,
                                  (actual or {}).get("flat_rate_tax_symbol","5.5"),(actual or {}).get("unit"))
        require(len(pieces)==1 and pieces[0]["key"]==k,"split_line_review")
        after[k]=pieces[0]
    prev_g,prev_t=totals(before.values())
    next_g,next_t=totals(after.values())
    return {"category":"proposal","changed_lines":len(changed),
            "gross_delta_grosze":next_g-prev_g,"vat_delta_grosze":next_t-prev_t,
            "shopify_gross_delta_grosze":totals(target.values())[0]-totals(old.values())[0],
            "before":[before[k] for k in changed if k in before],
            "after":[after[k] for k in changed if k in after]}

def run():
    with sqlite3.connect("file:/var/data/historical_baselines.sqlite3?mode=ro",uri=True) as db:
        audits=db.execute("SELECT snapshot_sha,expected_count,completed FROM baseline_audits").fetchall()
        require(len(audits)==1 and audits[0][2]==1,"baseline_audit_incomplete")
        sha,count,_=audits[0]
        all_rows=db.execute("SELECT order_id,status,payload FROM baseline_candidates WHERE snapshot_sha=?",(sha,)).fetchall()
        require(len(all_rows)==count,"baseline_count_mismatch")
    with sqlite3.connect("file:/var/data/historical_links.sqlite3?mode=ro",uri=True) as db:
        require(db.execute("SELECT snapshot_sha,shop FROM audit_metadata WHERE id=1").fetchone()==(sha,shopify_auth.shop_domain()),"shop_or_audit_mismatch")
    records={oid:json.loads(p) for oid,status,p in all_rows if status=="baseline_candidate"}
    require(bool(records),"no_baselines")
    floor=min(datetime.fromisoformat(x["shopify_updated_at"].replace("Z","+00:00")) for x in records.values())
    # Query only orders updated since the oldest staged Shopify state; verify timestamps individually.
    q="updated_at:>='"+floor.isoformat()+"'"
    cursor=None
    seen=set()
    stats=Counter()
    for page in range(50):
        conn=shopify_auth.graphql(LIST,{"q":q,"cursor":cursor})["orders"]
        for item in conn["nodes"]:
            oid=item["id"].rsplit("/",1)[-1]
            require(oid not in seen,"repeated_order_pagination")
            seen.add(oid)
            if oid not in records:
                continue
            p=records[oid]
            ts=lambda x:datetime.fromisoformat(x.replace("Z","+00:00"))
            if ts(item["updatedAt"])<=ts(p["shopify_updated_at"]):
                continue
            stats["changed_since_stage"]+=1
            try:
                order=shopify_auth.graphql(QUERY,{"id":item["id"]})["order"]
                require(order and order["id"]==item["id"],"order_unavailable")
                expected,sales=shop_state(order)
                detail=fetch_order(oid)
                require(not detail["lineItems"]["pageInfo"]["hasNextPage"],"line_pagination")
                actual_qty={r["id"].rsplit("/",1)[-1]:r["currentQuantity"] for r in detail["lineItems"]["nodes"]}
                for row in expected:
                    if row["key"].startswith("product:"):
                        require(actual_qty.get(row["key"].split(":",1)[1])==row["quantity"],"current_quantity_mismatch")
                result=proposal(p,expected,sales)
                stats[result["category"]]+=1
                if result["category"]=="proposal":
                    print("PREVIEW ORDER",oid,"gross_delta_grosze=",result["gross_delta_grosze"],
                          "vat_delta_grosze=",result["vat_delta_grosze"],flush=True)
            except (NeedsReview,ReviewRequired,KeyError,TypeError,ArithmeticError) as exc:
                stats["review"]+=1
                print("PREVIEW REVIEW",oid,type(exc).__name__,str(exc) if isinstance(exc,(NeedsReview,ReviewRequired)) else "",flush=True)
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor=conn["pageInfo"]["endCursor"]
    else:
        raise RuntimeError("Order pagination incomplete")
    stats["baseline_candidates"]=len(records)
    stats["not_changed_since_stage"]=len(records)-stats["changed_since_stage"]
    for k,v in sorted(stats.items()):
        print("PREVIEW RESULT",k,"=",v,flush=True)
    print("SHOPIFY PREVIEW ONLY; INFAKT NOT REVALIDATED; NO DOCUMENTS OR LEDGER WRITES",flush=True)

def self_test():
    import unittest
    def shop(q,g,t):
        return {"key":"product:1","name":"TEST","tax_symbol":"23","quantity":q,"gross_price":g,"tax_price":t}
    def inv(q,g,t):
        return dict(shop(q,g,t),net_price=g-t,unit_net_price=(g-t)//q,flat_rate_tax_symbol="5.5")
    def base(actual,expected):
        return {"invoice_rows":[actual],"shopify_rows":[expected],"sale_ids":["a"]}
    class PreviewTests(unittest.TestCase):
        def test_no_rounding_only_correction(self):
            self.assertEqual(proposal(base(inv(1,124,23),shop(1,123,23)),[shop(1,123,23)],["a"])["category"],"no_change")
        def test_partial(self):
            self.assertEqual(proposal(base(inv(2,246,46),shop(2,246,46)),[shop(1,123,23)],["a","b"])["gross_delta_grosze"],-123)
        def test_full_reverses_real_invoice(self):
            self.assertEqual(proposal(base(inv(1,124,23),shop(1,123,23)),[],["a","b"])["gross_delta_grosze"],-124)
        def test_increase(self):
            self.assertEqual(proposal(base(inv(1,123,23),shop(1,123,23)),[shop(2,246,46)],["a","b"])["gross_delta_grosze"],123)
        def test_changed_rounded_line_review(self):
            with self.assertRaises(NeedsReview):
                proposal(base(inv(2,248,46),shop(2,246,46)),[shop(1,123,23)],["a","b"])
        def test_missing_sale_history(self):
            with self.assertRaises(NeedsReview):
                proposal(base(inv(1,123,23),shop(1,123,23)),[],["b"])
        def test_change_without_sale_id(self):
            with self.assertRaises(NeedsReview):
                proposal(base(inv(1,123,23),shop(1,123,23)),[],["a"])
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(PreviewTests))
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("PREVIEW SELF TESTS OK",flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--self-test",action="store_true")
    args=p.parse_args()
    if args.self_test:
        self_test()
    else:
        run()
