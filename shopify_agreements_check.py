"""Read-only comparison of Shopify sales history with order totals."""
from collections import Counter, defaultdict
from decimal import Decimal
from corrections import fetch_order, exact_service_rows, ReviewRequired
import shopify_auth
from shopify_changes_check import search, cents

QUERY="""query SalesHistory($id: ID!) {
 order(id:$id) {
  originalTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalTaxSet { shopMoney { amount currencyCode } }
  netPaymentSet { shopMoney { amount currencyCode } }
  agreements(first:30) {
   pageInfo { hasNextPage }
   nodes {
    id reason happenedAt
    sales(first:50) {
     pageInfo { hasNextPage }
     nodes {
      id actionType lineType quantity
      taxes { taxLine { rate } amount { shopMoney { amount currencyCode } } }
      ... on ProductSale { lineItem { id } }
      ... on ShippingLineSale { shippingLine { id } }
      totalAmount { shopMoney { amount currencyCode } }
      totalTaxAmount { shopMoney { amount currencyCode } }
     }
    }
   }
  }
 }
}"""


def line_diagnostic(sales, order):
    """Build only a candidate, never issue documents or allocate unknown adjustments."""
    result=Counter()
    groups=defaultdict(lambda: {"gross":0,"tax":0,"qty":0,"rates":set()})
    shipping_ids={s["shippingLine"]["id"] for s in sales
                  if s["lineType"]=="SHIPPING" and s.get("shippingLine") and s["shippingLine"].get("id")}
    unknown_gross=unknown_tax=0
    unsupported=False
    for s in sales:
        kind,action=s["lineType"],s["actionType"]
        gross,tax=cents(s,"totalAmount"),cents(s,"totalTaxAmount")
        if kind=="ADJUSTMENT":
            result["adjustment_records"]+=1
            result["nonzero_adjustment_records"]+=int(gross!=0 or tax!=0)
            unknown_gross+=gross
            unknown_tax+=tax
            continue
        if kind=="PRODUCT" and s.get("lineItem"):
            key=("product",s["lineItem"]["id"])
        elif kind=="SHIPPING":
            ship=s.get("shippingLine")
            if ship and ship.get("id"):
                key=("shipping",ship["id"])
            elif len(shipping_ids)==1:
                key=("shipping",next(iter(shipping_ids)))
                result["shipping_return_single_line_mapping"]+=1
            else:
                result["unmapped_shipping"]+=1
                unsupported=True
                continue
        else:
            result["unsupported_sale_type"]+=1
            unsupported=True
            continue
        if action not in ("ORDER","RETURN") or (action=="ORDER" and gross<0) or (action=="RETURN" and gross>0):
            result["unsupported_action_or_sign"]+=1
            unsupported=True
            continue
        bucket=groups[key]
        bucket["gross"]+=gross
        bucket["tax"]+=tax
        if kind=="PRODUCT":
            if type(s["quantity"]) is not int:
                unsupported=True
                result["missing_quantity"]+=1
                continue
            bucket["qty"]+=(1 if action=="ORDER" else -1)*abs(s["quantity"])
        if tax or gross:
            rates={Decimal(str(t["taxLine"]["rate"])) for t in s["taxes"]}
            if sum(cents(t,"amount") for t in s["taxes"])!=tax:
                result["sale_tax_breakdown_mismatch"]+=1
                unsupported=True
            bucket["rates"].update(rates)
    result["net_unallocated_adjustment"]+=int(unknown_gross!=0 or unknown_tax!=0)
    if order["lineItems"]["pageInfo"]["hasNextPage"]:
        result["line_pagination_required"]+=1
        return result
    expected={l["id"]:l["currentQuantity"] for l in order["lineItems"]["nodes"]}
    actual={key[1]:v["qty"] for key,v in groups.items() if key[0]=="product"}
    qty_ok=all(expected.get(k,0)==actual.get(k,0) for k in expected.keys()|actual.keys())
    result["product_quantities_match"]+=int(qty_ok)
    target_gross=cents(order,"currentTotalPriceSet")
    target_tax=cents(order,"currentTotalTaxSet")
    gross_ok=sum(v["gross"] for v in groups.values())==target_gross
    tax_ok=sum(v["tax"] for v in groups.values())==target_tax
    result["mapped_gross_and_tax_match"]+=int(gross_ok and tax_ok and not unsupported)
    if unsupported or not qty_ok or not gross_ok or not tax_ok or unknown_gross or unknown_tax:
        result["line_candidate_review"]+=1
        return result
    rows=[]
    for (kind,key),v in groups.items():
        qty=v["qty"] if kind=="product" else 1
        if v["gross"]==0 and v["tax"]==0 and qty>=0:
            continue
        if qty<=0 or len(v["rates"])!=1 or next(iter(v["rates"])) not in (Decimal("0.23"),Decimal("0.08"),Decimal("0.05")):
            result["line_candidate_review"]+=1
            result["invalid_remaining_quantity_or_rate"]+=1
            return result
        try:
            rows.extend(exact_service_rows(kind+":"+key,kind,qty,v["gross"],v["tax"],next(iter(v["rates"])),"5.5"))
        except ReviewRequired:
            result["line_candidate_review"]+=1
            result["service_representation_review"]+=1
            return result
    if sum(r["gross_price"] for r in rows)!=target_gross or sum(r["tax_price"] for r in rows)!=target_tax:
        result["line_candidate_review"]+=1
    else:
        result["line_candidate_matches"]+=1
    return result


def main():
    cohorts={"CANCELLED":search("status:cancelled"),
             "FULL_REFUND":search("financial_status:refunded"),
             "PARTIAL_REFUND":search("financial_status:partially_refunded"),
             "EDITED":search(edited=True)}
    stats=Counter()
    for label,ids in cohorts.items():
        print("AGREEMENTS SAMPLE",label,len(ids),flush=True)
    for gid in sorted(set().union(*map(set,cohorts.values()))):
        order=shopify_auth.graphql(QUERY,{"id":gid})["order"]
        labels=[label for label,ids in cohorts.items() if gid in ids]
        local=Counter(orders=1)
        if not order:
            local["unavailable"]+=1
        else:
            conn=order["agreements"]
            agreements=conn["nodes"]
            if conn["pageInfo"]["hasNextPage"] or any(a["sales"]["pageInfo"]["hasNextPage"] for a in agreements):
                local["pagination_required"]+=1
            elif not agreements:
                local["missing_history"]+=1
            else:
                sales=[s for a in agreements for s in a["sales"]["nodes"]]
                if len({s["id"] for s in sales})!=len(sales):
                    local["duplicate_sale_ids"]+=1
                else:
                    gross=sum(cents(s,"totalAmount") for s in sales)
                    tax=sum(cents(s,"totalTaxAmount") for s in sales)
                    local["history_complete"]+=1
                    local["gross_matches_current"]+=int(gross==cents(order,"currentTotalPriceSet"))
                    local["tax_matches_current"]+=int(tax==cents(order,"currentTotalTaxSet"))
                    local["gross_and_tax_match"]+=int(gross==cents(order,"currentTotalPriceSet") and tax==cents(order,"currentTotalTaxSet"))
                    local["gross_matches_net_payment"]+=int(gross==cents(order,"netPaymentSet"))
                    detail=fetch_order(gid.rsplit("/",1)[-1])
                    local.update(line_diagnostic(sales,detail))
                    for a in agreements:
                        local["reason_"+a["reason"]]+=1
                    for s in sales:
                        local["sale_"+s["lineType"]+"_"+s["actionType"]]+=1
        for label in labels:
            for k,v in local.items():
                stats[(label,k)]+=v
    for (label,k),v in sorted(stats.items()):
        print("AGREEMENTS RESULT",label,k,"=",v,flush=True)
    print("AGREEMENTS READ ONLY; NO DOCUMENTS OR SHOPIFY CHANGES",flush=True)

if __name__=="__main__":
    main()
