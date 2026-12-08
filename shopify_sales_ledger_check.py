"""Read-only comparison of Shopify sales agreement ledger against order totals."""
from collections import Counter
import shopify_auth
from shopify_changes_check import search, cents

QUERY="""query SalesLedger($id:ID!,$after:String) {
 order(id:$id) {
  edited cancelledAt displayFinancialStatus
  originalTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalTaxSet { shopMoney { amount currencyCode } }
  totalRefundedSet { shopMoney { amount currencyCode } }
  netPaymentSet { shopMoney { amount currencyCode } }
  agreements(first:10,after:$after) {
   pageInfo { hasNextPage endCursor }
   nodes {
    id reason
    sales(first:50) {
     pageInfo { hasNextPage }
     nodes {
      id actionType lineType quantity
      totalAmount { shopMoney { amount currencyCode } }
      totalTaxAmount { shopMoney { amount currencyCode } }
      ... on ProductSale { lineItem { id } }
      ... on ShippingLineSale { shippingLine { id } }
     }
    }
   }
  }
 }
}"""

def inspect(gid):
    stats=Counter(orders=1)
    cursor=None
    seen_agreements=set()
    seen_sales=set()
    gross=tax=original=0
    reference=None
    while True:
        order=shopify_auth.graphql(QUERY,{"id":gid,"after":cursor})["order"]
        if not order:
            stats["unavailable"]+=1
            return stats
        current=tuple(cents(order,k) for k in ("originalTotalPriceSet","currentTotalPriceSet","currentTotalTaxSet","totalRefundedSet","netPaymentSet"))
        if reference is not None and current!=reference:
            stats["order_changed_during_read"]+=1
            return stats
        reference=current
        conn=order["agreements"]
        for a in conn["nodes"]:
            if a["id"] in seen_agreements or a["sales"]["pageInfo"]["hasNextPage"]:
                stats["incomplete_or_duplicate_agreement"]+=1
                return stats
            seen_agreements.add(a["id"])
            stats["agreement_"+a["reason"]]+=1
            for sale in a["sales"]["nodes"]:
                if sale["id"] in seen_sales:
                    stats["duplicate_sale"]+=1
                    return stats
                seen_sales.add(sale["id"])
                value=cents(sale,"totalAmount")
                vat=cents(sale,"totalTaxAmount")
                kind=sale["lineType"]
                action=sale["actionType"]
                stats["sale_"+kind+"_"+action+("_negative" if value<0 else "_positive" if value>0 else "_zero")]+=1
                if kind=="ADJUSTMENT":
                    stats["adjustment_nonzero"]+=int(value!=0)
                    stats["adjustment_tax_nonzero"]+=int(vat!=0)
                if kind=="PRODUCT" and not sale.get("lineItem"):
                    stats["missing_product_link"]+=1
                if kind=="SHIPPING" and not sale.get("shippingLine"):
                    stats["missing_shipping_link"]+=1
                gross+=value
                tax+=vat
                if a["reason"]=="ORDER":
                    original+=value
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor=conn["pageInfo"]["endCursor"]
        if not cursor or len(seen_agreements)>=100:
            stats["agreement_limit"]+=1
            return stats
    if not seen_agreements or not seen_sales:
        stats["empty_ledger"]+=1
        return stats
    orig,expected,expected_tax,refunded,paid=reference
    stats["complete_ledger"]+=1
    stats["gross_matches_current"]+=int(gross==expected)
    stats["vat_matches_current"]+=int(tax==expected_tax)
    stats["gross_and_vat_match"]+=int(gross==expected and tax==expected_tax)
    stats["original_matches"]+=int(original==orig)
    stats["ledger_matches_net_payment"]+=int(gross==paid)
    stats["gross_mismatch"]+=int(gross!=expected)
    stats["tax_mismatch"]+=int(tax!=expected_tax)
    stats["nonzero_gross_delta_abs_grosze"]+=abs(gross-expected)
    stats["nonzero_tax_delta_abs_grosze"]+=abs(tax-expected_tax)
    return stats

def main():
    cohorts={"CANCELLED":search("status:cancelled"),
             "FULL_REFUND":search("financial_status:refunded"),
             "PARTIAL_REFUND":search("financial_status:partially_refunded"),
             "EDITED":search(edited=True)}
    totals={label:Counter() for label in cohorts}
    for label,ids in cohorts.items():
        print("LEDGER SAMPLE",label,len(ids),flush=True)
    for gid in sorted(set().union(*map(set,cohorts.values()))):
        result=inspect(gid)
        for label,ids in cohorts.items():
            if gid in ids:
                totals[label].update(result)
    for label,stats in totals.items():
        for key,value in sorted(stats.items()):
            print("LEDGER RESULT",label,key,"=",value,flush=True)
    print("LEDGER READ ONLY; NO DOCUMENTS OR SHOPIFY CHANGES",flush=True)

if __name__=="__main__":
    main()
