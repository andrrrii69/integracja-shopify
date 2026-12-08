"""Read-only diagnostic of changed orders, without printing IDs or customer data."""
from collections import Counter
import shopify_auth
from corrections import fetch_order, current_rows, money, shop_amount, ReviewRequired

SEARCH="""query ChangedOrders($filter:String,$after:String) {
 orders(first:100,query:$filter,after:$after,sortKey:CREATED_AT,reverse:true) {
  pageInfo { hasNextPage endCursor }
  nodes { id edited cancelledAt displayFinancialStatus }
 }
}"""
ORDER="""query RefundOverview($id:ID!) {
 order(id:$id) {
  id edited cancelledAt taxesIncluded displayFinancialStatus
  originalTotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  totalRefundedSet { shopMoney { amount currencyCode } }
  netPaymentSet { shopMoney { amount currencyCode } }
  refundDiscrepancySet { shopMoney { amount currencyCode } }
  refunds { id }
 }
}"""
REFUND="""query RefundDetails($id:ID!) {
 refund(id:$id) {
  totalRefundedSet { shopMoney { amount currencyCode } }
  refundLineItems(first:50) {
   pageInfo { hasNextPage }
   nodes { quantity lineItem { id }
    subtotalSet { shopMoney { amount currencyCode } }
    totalTaxSet { shopMoney { amount currencyCode } }
   }
  }
  refundShippingLines(first:20) {
   pageInfo { hasNextPage }
   nodes { shippingLine { id }
    subtotalAmountSet { shopMoney { amount currencyCode } }
    taxAmountSet { shopMoney { amount currencyCode } }
   }
  }
  transactions(first:50) {
   pageInfo { hasNextPage }
   nodes { kind status amountSet { shopMoney { amount currencyCode } } }
  }
  orderAdjustments(first:20) { pageInfo { hasNextPage } nodes { id } }
 }
}"""
def cents(obj,field):
    return money(shop_amount(obj[field]))

def search(filter=None, edited=False):
    found=[]
    cursor=None
    for _ in range(5 if edited else 1):
        conn=shopify_auth.graphql(SEARCH,{"filter":filter,"after":cursor})["orders"]
        found.extend(n["id"] for n in conn["nodes"] if not edited or n["edited"])
        if len(found)>=10 or not conn["pageInfo"]["hasNextPage"]:
            break
        cursor=conn["pageInfo"]["endCursor"]
    return found[:10]

def main():
    cohorts={"CANCELLED":search("status:cancelled"),
             "FULL_REFUND":search("financial_status:refunded"),
             "PARTIAL_REFUND":search("financial_status:partially_refunded"),
             "EDITED":search(edited=True)}
    for label,ids in cohorts.items():
        print("CHANGES SAMPLE",label,len(ids),flush=True)
    stats=Counter()
    for gid in sorted(set().union(*map(set,cohorts.values()))):
        order=fetch_order(gid.rsplit("/",1)[-1])
        extra=shopify_auth.graphql(ORDER,{"id":gid})["order"]
        if not extra:
            raise ReviewRequired("Order unavailable")
        labels=[label for label,ids in cohorts.items() if gid in ids]
        local=Counter()
        local["orders"]+=1
        local["current_total_zero"]+=int(cents(extra,"currentTotalPriceSet")==0)
        local["net_payment_zero"]+=int(cents(extra,"netPaymentSet")==0)
        local["original_minus_current_equals_refund"]+=int(cents(extra,"originalTotalPriceSet")-cents(extra,"currentTotalPriceSet")==cents(extra,"totalRefundedSet"))
        local["refund_discrepancy_nonzero"]+=int(cents(extra,"refundDiscrepancySet")!=0)
        local["changed_product_quantity"]+=int(any(l["quantity"]!=l["currentQuantity"] for l in order["lineItems"]["nodes"]))
        local["removed_shipping"]+=int(any(l["isRemoved"] for l in order["shippingLines"]["nodes"]))
        local["has_refund_records"]+=int(bool(extra["refunds"]))
        try:
            current_rows(order,[],"5.5")
            local["current_preview_matches"]+=1
        except ReviewRequired as exc:
            local["preview_review: "+str(exc)]+=1
        if len(extra["refunds"])>20:
            local["too_many_refunds"]+=1
        else:
            for summary in extra["refunds"]:
                r=shopify_auth.graphql(REFUND,{"id":summary["id"]})["refund"]
                if not r:
                    raise ReviewRequired("Refund unavailable")
                local["refund_records"]+=1
                keys=("refundLineItems","refundShippingLines","transactions","orderAdjustments")
                if any(r[k]["pageInfo"]["hasNextPage"] for k in keys):
                    local["refund_pagination_required"]+=1
                    continue
                lines=r["refundLineItems"]["nodes"]
                shipping=r["refundShippingLines"]["nodes"]
                adjustments=r["orderAdjustments"]["nodes"]
                tx=r["transactions"]["nodes"]
                sub=sum(cents(x,"subtotalSet") for x in lines)+sum(cents(x,"subtotalAmountSet") for x in shipping)
                tax=sum(cents(x,"totalTaxSet") for x in lines)+sum(cents(x,"taxAmountSet") for x in shipping)
                total=cents(r,"totalRefundedSet")
                succeeded=sum(cents(x,"amountSet") for x in tx if x["kind"]=="REFUND" and x["status"]=="SUCCESS")
                local["refund_with_product"]+=int(bool(lines))
                local["refund_with_shipping"]+=int(bool(shipping))
                local["refund_with_adjustments"]+=int(bool(adjustments))
                local["refund_without_product_or_shipping"]+=int(not lines and not shipping)
                local["refund_has_non_success_transaction"]+=int(any(x["kind"]=="REFUND" and x["status"]!="SUCCESS" for x in tx))
                local["refund_success_transactions_match"]+=int(succeeded==total)
                local["refund_subtotal_equals_total"]+=int(sub==total)
                local["refund_subtotal_plus_tax_equals_total"]+=int(sub+tax==total)
        for label in labels:
            for k,v in local.items():
                stats[(label,k)]+=v
    for (label,k),v in sorted(stats.items()):
        print("CHANGES RESULT",label,k,"=",v,flush=True)
    print("CHANGES READ ONLY; NO DOCUMENTS OR SHOPIFY CHANGES",flush=True)

if __name__=="__main__":
    main()
