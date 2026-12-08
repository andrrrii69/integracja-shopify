"""Read-only comparison of Shopify sales history with order totals."""
from collections import Counter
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
      totalAmount { shopMoney { amount currencyCode } }
      totalTaxAmount { shopMoney { amount currencyCode } }
     }
    }
   }
  }
 }
}"""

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
