"""Read-only diagnostic of exact gross/net/VAT amounts for unchanged PLN orders.
Does not create documents, mutate Shopify, or alter the existing preview worker.
Unit splitting is a candidate representation, not a verified mapping for legacy invoices.
"""
import os
import sys
import unittest
from decimal import Decimal
import corrections as c
import shopify_auth

QUERY=c.QUERY.replace("taxLines { rate }","taxLines { rate priceSet { shopMoney { amount currencyCode } } }")

def allocate(total, count):
    if type(total) is not int or total<0 or type(count) is not int or count<=0:
        raise c.ReviewRequired("Invalid amount or quantity")
    base, rest=divmod(total,count)
    return [base+int(i<rest) for i in range(count)]

def split_line(key,name,gross,tax,qty,rate,flat_rate):
    if tax>gross or tax<0 or gross<0:
        raise c.ReviewRequired("Invalid source VAT or gross")
    if qty>2000:
        raise c.ReviewRequired("Too many units")
    rows=[]
    for i,(g,t) in enumerate(zip(allocate(gross,qty),allocate(tax,qty)),1):
        net=g-t
        if net<0 or abs(Decimal(t)-Decimal(net)*rate)>Decimal("1"):
            raise c.ReviewRequired("Unit VAT allocation requires review")
        if g==0:
            continue
        rows.append({"key":key+":unit:"+str(i),"name":name,"quantity":1,
            "tax_symbol":str(int(rate*100)),"unit_net_price":net,
            "net_price":net,"tax_price":t,"gross_price":g,
            "flat_rate_tax_symbol":flat_rate})
    return rows

def preview(order,flat_rate):
    if order.get("cancelledAt") or order.get("displayFinancialStatus") in (
        "REFUNDED","PARTIALLY_REFUNDED","VOIDED"):
        raise c.ReviewRequired("Refund or cancellation needs historical allocation")
    total=c.money(c.shop_amount(order["currentTotalPriceSet"]))
    tax_total=c.money(c.shop_amount(order["currentTotalTaxSet"]))
    rows=[]
    multi=0
    for field,prefix in (("lineItems","product"),("shippingLines","shipping")):
        if order[field]["pageInfo"]["hasNextPage"]:
            raise c.ReviewRequired("Order needs pagination")
        for line in order[field]["nodes"]:
            if prefix=="product":
                qty=line["currentQuantity"]
                if qty!=line["quantity"]:
                    raise c.ReviewRequired("Changed product quantity needs historical allocation")
                if line["isGiftCard"]:
                    raise c.ReviewRequired("Gift card")
                if qty==0:
                    continue
                amount=c.exact_product_amount(line)
                name=line["title"]
            else:
                if line["isRemoved"]:
                    raise c.ReviewRequired("Removed shipping needs historical allocation")
                qty=1
                amount=c.shop_amount(line["currentDiscountedPriceSet"])
                name="Wysyłka - "+line["title"]
            rate=sum((Decimal(str(t["rate"])) for t in line["taxLines"]),Decimal(0))
            tax=c.money(sum((c.shop_amount(t["priceSet"]) for t in line["taxLines"]),Decimal(0)))
            if amount==0 and tax==0:
                continue
            if rate not in (Decimal("0.23"),Decimal("0.08"),Decimal("0.05")):
                raise c.ReviewRequired("Unsupported VAT rate")
            gross=c.money(amount) if order["taxesIncluded"] else c.money(amount)+tax
            key=prefix+":"+line["id"].rsplit("/",1)[-1]
            rows.extend(split_line(key,name,gross,tax,qty,rate,flat_rate))
            multi+=int(qty>1)
    if len(rows)>2000:
        raise c.ReviewRequired("Too many invoice rows")
    if len({r["key"] for r in rows})!=len(rows):
        raise c.ReviewRequired("Duplicate line identity")
    if sum(r["gross_price"] for r in rows)!=total:
        raise c.ReviewRequired("Gross does not reconcile with Shopify")
    if sum(r["tax_price"] for r in rows)!=tax_total:
        raise c.ReviewRequired("VAT does not reconcile with Shopify")
    if sum(r["net_price"] for r in rows)!=total-tax_total:
        raise c.ReviewRequired("Net does not reconcile with Shopify")
    return rows,multi

def check():
    data=shopify_auth.graphql("""query RecentOrders {
        orders(first: 20, sortKey: CREATED_AT, reverse: true) { nodes { id } }
    }""")
    ids=[r["id"] for r in data["orders"]["nodes"]]
    if not ids:
        raise c.ReviewRequired("No orders available")
    matched=0
    multi=0
    reasons={}
    for oid in ids:
        data=shopify_auth.graphql(QUERY,{"id":oid})
        if not data.get("order"):
            raise c.ReviewRequired("Order unavailable")
        try:
            rows,split=preview(data["order"],os.getenv("INFAKT_FLAT_RATE_TAX_SYMBOL","5.5"))
            matched+=1
            multi+=split
        except c.ReviewRequired as e:
            reason=str(e)
            reasons[reason]=reasons.get(reason,0)+1
    print("EXACT SHOPIFY ORDERS CHECKED:",len(ids),flush=True)
    print("EXACT SHOPIFY GROSS NET VAT MATCHED:",matched,flush=True)
    print("EXACT SHOPIFY REVIEW:",len(ids)-matched,flush=True)
    print("EXACT SHOPIFY MULTI-UNIT LINES:",multi,flush=True)
    for reason,count in sorted(reasons.items()):
        print("EXACT SHOPIFY REVIEW REASON:",reason,"COUNT:",count,flush=True)
    print("READ ONLY; NO DOCUMENTS OR SHOPIFY CHANGES",flush=True)

class ExactPreviewTests(unittest.TestCase):
    def test_allocation(self):
        self.assertEqual(allocate(231,2),[116,115])
    def test_probe_amount(self):
        r=split_line("product:1","Test",1500,280,1,Decimal(".23"),"5.5")[0]
        self.assertEqual((r["unit_net_price"],r["tax_price"],r["gross_price"]),(1220,280,1500))
    def test_split_preserves_totals(self):
        rows=split_line("product:1","Test",230,43,2,Decimal(".23"),"5.5")
        self.assertEqual(sum(r["gross_price"] for r in rows),230)
        self.assertEqual(sum(r["tax_price"] for r in rows),43)
        self.assertEqual(sum(r["net_price"] for r in rows),187)
        self.assertEqual(len({r["key"] for r in rows}),2)
    def test_invalid_tax(self):
        with self.assertRaises(c.ReviewRequired):
            split_line("product:1","Test",100,110,1,Decimal(".23"),"5.5")
    def test_refund_rejected(self):
        with self.assertRaises(c.ReviewRequired):
            preview({"displayFinancialStatus":"PARTIALLY_REFUNDED"},"5.5")

if __name__=="__main__":
    if sys.argv[1:]!=["--check"]:
        raise SystemExit("Use --check for read-only Shopify diagnostic")
    check()
