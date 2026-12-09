"""Conservative Shopify/inFakt correction preview. Never issues a real document."""
import os
import json
import sqlite3
import re
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
import sys
import shopify_auth

TOPICS = {"orders/create", "orders/cancelled", "orders/edited", "refunds/create", "orders/updated", "orders/paid"}
FIELDS = ("name", "tax_symbol", "quantity", "unit_net_price", "unit", "flat_rate_tax_symbol", "net_price", "tax_price", "gross_price")
QUERY = """query CurrentOrder($id: ID!) {
 order(id: $id) {
 id cancelledAt displayFinancialStatus taxesIncluded
 currentTotalPriceSet { shopMoney { amount currencyCode } }
 currentSubtotalPriceSet { shopMoney { amount currencyCode } }
 currentShippingPriceSet { shopMoney { amount currencyCode } }
 currentTotalTaxSet { shopMoney { amount currencyCode } }
 currentTotalDiscountsSet { shopMoney { amount currencyCode } }
 lineItems(first: 250) { pageInfo { hasNextPage } nodes {
 id title quantity currentQuantity isGiftCard taxable
 originalTotalSet { shopMoney { amount currencyCode } }
 discountAllocations { allocatedAmountSet { shopMoney { amount currencyCode } } }
 discountedUnitPriceAfterAllDiscountsSet { shopMoney { amount currencyCode } }
 taxLines { rate priceSet { shopMoney { amount currencyCode } } }
 } }
 shippingLines(first: 250) { pageInfo { hasNextPage } nodes {
 id title isRemoved currentDiscountedPriceSet { shopMoney { amount currencyCode } }
 taxLines { rate priceSet { shopMoney { amount currencyCode } } }
 } }
 }
}"""

class ReviewRequired(ValueError):
    pass

def mode():
    value = os.getenv("CORRECTIONS_MODE", "off")
    if value not in ("off", "preview"):
        raise RuntimeError("Only off and preview are supported")
    return value

def connect():
    path = os.environ.get("CORRECTIONS_DB_PATH", "")
    if not os.path.isabs(path) or path.startswith(("/tmp/", "/var/tmp/")):
        raise RuntimeError("CORRECTIONS_DB_PATH must be on a persistent mounted volume")
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS correction_baselines (order_id TEXT PRIMARY KEY, invoice_uuid TEXT NOT NULL, services TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS correction_events (
       topic TEXT NOT NULL, event_id TEXT NOT NULL, order_id TEXT NOT NULL,
       status TEXT NOT NULL DEFAULT 'pending', result TEXT,
       PRIMARY KEY(topic, event_id))""")
    db.commit()
    return db

def record_baseline(order_id, uuid, services):
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO correction_baselines VALUES (?,?,?)",
                   (str(order_id), uuid, json.dumps(services, ensure_ascii=False)))

def order_id_for(topic, body):
    if not isinstance(body, dict):
        raise ReviewRequired("Expected JSON object")
    if topic == "refunds/create":
        value = body.get("order_id")
    elif topic == "orders/edited":
        edit = body.get("order_edit")
        if edit is not None and not isinstance(edit, dict):
            raise ReviewRequired("Invalid order edit")
        value = (edit if edit is not None else body).get("order_id")
    else:
        value = body.get("id")
    if not re.fullmatch(r"[0-9]+", str(value or "")):
        raise ReviewRequired("Missing order ID")
    return str(value)

def enqueue(topic, event_id, body):
    if topic not in TOPICS or not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", event_id):
        raise ReviewRequired("Missing/invalid topic or event ID")
    order_id = order_id_for(topic, body)
    db = connect()
    try:
        with db:
            db.execute("INSERT OR IGNORE INTO correction_events(topic,event_id,order_id) VALUES (?,?,?)",
                       (topic, event_id, order_id))
            saved = db.execute("SELECT order_id FROM correction_events WHERE topic=? AND event_id=?",
                               (topic, event_id)).fetchone()
            if not saved or saved[0] != order_id:
                raise ReviewRequired("Event ID conflicts with stored order")
    finally:
        db.close()


def money(amount):
    return int((Decimal(str(amount))*100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

def shop_amount(bag):
    item = bag["shopMoney"]
    if item["currencyCode"] != "PLN":
        raise ReviewRequired("Only PLN is supported")
    return Decimal(item["amount"])

def gross_cents(row):
    if all(k in row for k in ("net_price","tax_price","gross_price")):
        if row["net_price"] != row["unit_net_price"]*row["quantity"] or row["net_price"]+row["tax_price"] != row["gross_price"]:
            raise ReviewRequired("Inconsistent explicit totals")
        return row["gross_price"]
    rate = Decimal(row["tax_symbol"])/100 if row["tax_symbol"].isdigit() else Decimal(0)
    return int((Decimal(row["unit_net_price"])*row["quantity"]*(1+rate)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

def index(rows):
    result = {}
    for row in rows:
        key = row["key"]
        if key in result:
            raise ReviewRequired("Duplicate line key")
        result[key] = {k: row[k] for k in FIELDS if k in row}
        if type(row["quantity"]) is not int or row["quantity"] < 0 or type(row["unit_net_price"]) is not int:
            raise ReviewRequired("Invalid service quantity/price")
    return result

def exact_product_amount(line):
    """Exact total after allocations only if all original units are still present.
    Allocations also include removed/refunded units, so never prorate silently."""
    if line["currentQuantity"] != line["quantity"]:
        raise ReviewRequired("Changed product quantity: refund/edit allocation must be verified")
    return shop_amount(line["originalTotalSet"]) - sum(
        (shop_amount(a["allocatedAmountSet"]) for a in line["discountAllocations"]), Decimal(0))

def rounded_net_vat(net, rate):
    return int((Decimal(net)*rate).quantize(Decimal("1"),rounding=ROUND_HALF_UP))

def exact_service_rows(key, name, qty, gross, tax, rate, flat_rate, unit=None, *, preserve_totals=False):
    """Preserve Shopify gross AND VAT, and ensure net=quantity*unit_net.
    If quantity pricing cannot represent the exact net, split into individual units.
    With explicit invoice totals, quantity and unit net must still multiply
    to the provided net. Otherwise ordinary grouped net VAT must also agree."""
    if type(qty) is not int or qty <= 0 or gross < 0 or not 0 <= tax <= gross:
        raise ReviewRequired("Invalid quantity or line VAT")
    net = gross-tax
    if abs(Decimal(tax)-Decimal(net)*rate)>qty:
        raise ReviewRequired("VAT differs from nominal rate beyond rounding")
    def make(k,q,n,t,g):
        row={"key":k,"name":name,"quantity":q,"unit_net_price":n//q,
             "tax_symbol":str(int(rate*100)),"flat_rate_tax_symbol":flat_rate,
             "net_price":n,"tax_price":t,"gross_price":g}
        if unit:
            row["unit"]=unit
        gross_cents(row)
        return row
    if net%qty==0 and (preserve_totals or qty==1 or rounded_net_vat(net,rate)==tax):
        return [make(key,qty,net,tax,gross)]
    if qty>250:
        raise ReviewRequired("Too many units for safe split")
    # Distribute net and VAT in whole grosze; retain both original line totals.
    n0,nr=divmod(net,qty)
    t0,tr=divmod(tax,qty)
    result=[]
    for i in range(qty):
        n=n0+int(i<nr)
        t=t0+int(i<tr)
        if abs(Decimal(t)-Decimal(n)*rate)>1:
            raise ReviewRequired("Split VAT needs manual review")
        result.append(make(key+":unit:"+str(i+1),1,n,t,n+t))
    return result

def current_rows(order, before, flat_rate, diagnostics=None):
    """Conservative diagnostic: preserve exact original tax and gross.
    Refund/removed quantities require an independently verified refund allocation."""
    old=index(before)
    total=money(shop_amount(order["currentTotalPriceSet"]))
    if order["cancelledAt"]:
        if total!=0:
            raise ReviewRequired("Cancellation has nonzero current total; confirm settlement")
        return [],total
    if order.get("displayFinancialStatus") in ("REFUNDED","PARTIALLY_REFUNDED"):
        raise ReviewRequired("Refund allocation must be verified")
    target_tax=money(shop_amount(order["currentTotalTaxSet"]))
    rows=[]
    source_total=0
    source_tax=0
    split_count=0
    adjusted_count=0
    for field,prefix,price_field in (
        ("lineItems","product","discountedUnitPriceAfterAllDiscountsSet"),
        ("shippingLines","shipping","currentDiscountedPriceSet")):
        if order[field]["pageInfo"]["hasNextPage"]:
            raise ReviewRequired("Order needs pagination")
        for line in order[field]["nodes"]:
            if prefix=="product":
                if line["currentQuantity"]!=line["quantity"]:
                    raise ReviewRequired("Changed product quantity: refund/edit allocation must be verified")
                qty=line["currentQuantity"]
            else:
                if line["isRemoved"]:
                    raise ReviewRequired("Removed shipping: allocation must be verified")
                qty=1
            if not qty:
                continue
            if line.get("isGiftCard"):
                raise ReviewRequired("Gift card")
            if not line.get("id"):
                raise ReviewRequired("Missing line identifier")
            key=prefix+":"+line["id"].rsplit("/",1)[-1]
            amount=exact_product_amount(line) if prefix=="product" else shop_amount(line[price_field])
            tax=money(sum((shop_amount(x["priceSet"]) for x in line["taxLines"]),Decimal(0)))
            gross=money(amount)+(0 if order["taxesIncluded"] else tax)
            if gross==0 and tax==0:
                continue
            rate=sum((Decimal(str(x["rate"])) for x in line["taxLines"]),Decimal(0))
            if rate not in (Decimal("0.23"),Decimal("0.08"),Decimal("0.05")):
                raise ReviewRequired("Unverified VAT rate")
            name=line["title"] if prefix=="product" else "Wysyłka - "+line["title"]
            pieces=exact_service_rows(key,name,qty,gross,tax,rate,flat_rate,old.get(key,{}).get("unit"))
            if len(pieces)>1:
                split_count+=1
            if any(int((Decimal(r["net_price"])*rate).quantize(Decimal("1"),rounding=ROUND_HALF_UP))!=r["tax_price"] for r in pieces):
                adjusted_count+=1
            rows.extend(pieces)
            source_total+=gross
            source_tax+=tax
    represented_total=sum(gross_cents(r) for r in rows)
    represented_tax=sum(r["tax_price"] for r in rows)
    if diagnostics is not None:
        diagnostics.update({"source_delta":source_total-total,"tax_delta":source_tax-target_tax,
                            "represented_delta":represented_total-total,"split_lines":split_count,
                            "explicit_rounding_lines":adjusted_count})
    if source_total!=total or represented_total!=total:
        raise ReviewRequired("Shopify line allocations do not reconcile to order total")
    if source_tax!=target_tax or represented_tax!=target_tax:
        raise ReviewRequired("Shopify line VAT does not reconcile to order VAT")
    return rows,total

def zero_service(row):
    result=dict(row,quantity=0)
    for k in ("net_price","tax_price","gross_price"):
        if k in result:
            result[k]=0
    return result


def plan(original, before, after):
    """A proposal based on the verified effective invoice state, not an API write."""
    for name in ("uuid", "number", "invoice_date", "client_id"):
        if not original.get(name):
            raise ReviewRequired("Missing invoice "+name)
    b, a = index(before), index(after)
    services = []
    for key in sorted(b.keys() | a.keys()):
        old, new = b.get(key), a.get(key)
        if old is None:
            old = zero_service(new)
        if new is None:
            new = zero_service(old)
        if old == new:
            continue
        group = str(len(services)//2 + 1)
        services.extend([dict(old, group=group, correction=False), dict(new, group=group, correction=True)])
    if not services:
        return None
    return {"corrective_invoice": {
        "corrected_invoice_number":original["number"],
        "invoice_date":datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat(),
        "client_id":original["client_id"], "correction_reason":"other",
        "currency":original.get("currency","PLN"), "payment_method":"payu",
        "sale_date":original.get("sale_date") or original["invoice_date"], "services":services
    }}

def fetch_order(order_id):
    if not re.fullmatch(r"[0-9]+", str(order_id)):
        raise ReviewRequired("Invalid order ID")
    data = shopify_auth.graphql(QUERY, {"id":"gid://shopify/Order/"+str(order_id)})
    if not data.get("order"):
        raise ReviewRequired("Shopify order unavailable")
    return data["order"]

def check_shopify_order_values():
    """Read-only sample check; no customer details, IDs, documents or writes."""
    data = shopify_auth.graphql("""query RecentOrders {
        orders(first: 20, sortKey: CREATED_AT, reverse: true) {
            nodes { id }
        }
    }""")
    ids = [row["id"].rsplit("/",1)[-1] for row in data["orders"]["nodes"]]
    if not ids:
        raise ReviewRequired("No orders available for check")
    counts = {"matched":0, "review":0, "cancelled":0, "refunded":0}
    reasons = {}
    breakdown = {}
    splits = 0
    adjustments = 0
    for oid in ids:
        order = fetch_order(oid)
        if order.get("cancelledAt"):
            counts["cancelled"] += 1
        if order.get("displayFinancialStatus") in ("REFUNDED","PARTIALLY_REFUNDED"):
            counts["refunded"] += 1
        diagnostic = {}
        try:
            current_rows(order, [], os.getenv("INFAKT_FLAT_RATE_TAX_SYMBOL","5.5"), diagnostic)
            counts["matched"] += 1
            splits += diagnostic.get("split_lines",0)
            adjustments += diagnostic.get("explicit_rounding_lines",0)
        except ReviewRequired as exc:
            counts["review"] += 1
            reason = str(exc)
            reasons[reason] = reasons.get(reason, 0) + 1
            if diagnostic:
                signature = tuple(diagnostic[k] for k in ("source_delta","tax_delta","represented_delta","split_lines","explicit_rounding_lines"))
                breakdown[signature] = breakdown.get(signature,0)+1
    print("SHOPIFY DETAIL QUERY OK; orders checked:",len(ids),flush=True)
    print("SHOPIFY TOTALS MATCHED:",counts["matched"],flush=True)
    print("SHOPIFY TOTALS REVIEW:",counts["review"],flush=True)
    print("SHOPIFY SAMPLE CANCELLED:",counts["cancelled"],flush=True)
    print("SHOPIFY SAMPLE REFUNDED:",counts["refunded"],flush=True)
    for reason,count in sorted(reasons.items()):
        print("REVIEW REASON:",reason,"COUNT:",count,flush=True)
    print("EXACT V3 SPLIT LINES:",splits,flush=True)
    print("EXACT V3 EXPLICIT ROUNDING LINES:",adjustments,flush=True)
    for (source, tax, represented, split, adjusted), count in sorted(breakdown.items()):
        print("EXACT V3 DELTA GROSZE: source=",source,"tax=",tax,"represented=",represented,
              "split_lines=",split,"explicit_rounding_lines=",adjusted,"orders=",count,flush=True)
    print("READ ONLY; NO DOCUMENTS OR SHOPIFY CHANGES",flush=True)


def process_one():
    """Preview worker. Never updates effective invoice state and never POSTs to inFakt.
    Historical, manually corrected or ambiguous invoices must be reviewed.
    """
    with connect() as db:
        event = db.execute("SELECT topic,event_id,order_id FROM correction_events WHERE status='pending' ORDER BY rowid LIMIT 1").fetchone()
        if event is None:
            return False
        topic, event_id, order_id = event
        baseline = db.execute("SELECT invoice_uuid,services FROM correction_baselines WHERE order_id=?", (order_id,)).fetchone()
        try:
            if baseline is None:
                raise ReviewRequired("No verified original line mapping; historical invoice needs review")
            uuid, serialized = baseline
            host = os.getenv("INFAKT_HOST","api.infakt.pl")
            if host not in ("api.infakt.pl", "api.sandbox-infakt.pl"):
                raise ReviewRequired("Invalid inFakt host")
            headers = {"X-inFakt-ApiKey":os.environ["INFAKT_API_KEY"], "Accept":"application/json"}
            response = requests.get(f"https://{host}/api/v3/invoices/{uuid}.json", headers=headers, timeout=20)
            response.raise_for_status()
            inv = response.json()
            if inv.get("uuid") != uuid or str(inv.get("external_id")) != order_id:
                raise ReviewRequired("Original invoice mismatch")
            # Deliberately do not infer prior corrections from local event history.
            # Preview is against original only; the operator must verify no external corrections.
            before = json.loads(serialized)
            expected = sum(gross_cents(x) for x in before)
            if int(inv.get("gross_price", -1)) != expected:
                raise ReviewRequired("Original gross amount differs from snapshot")
            actual = inv.get("services")
            if not isinstance(actual, list) or len(actual) != len(before):
                raise ReviewRequired("Cannot verify original services")
            def signature(row):
                return (row.get("name"), str(row.get("tax_symbol")), Decimal(str(row.get("quantity"))),
                        Decimal(str(row.get("unit_net_price"))))
            if sorted(map(signature, actual)) != sorted(map(signature, before)):
                raise ReviewRequired("Original invoice line values differ")
            after, total = current_rows(fetch_order(order_id), before, os.getenv("INFAKT_FLAT_RATE_TAX_SYMBOL","5.5"))
            result = {"original_gross_grosze":expected,"target_gross_grosze":total,
                      "delta_grosze":total-expected,
                      "proposal":plan(inv,before,after),
                      "warning":"Preview versus original only; verify prior corrections and buyer details before issuance"}
            status = "preview"
        except ReviewRequired as exc:
            status, result = "review", {"reason":str(exc)}
        except (requests.RequestException, KeyError, ValueError, TypeError):
            # Leave pending so a transient issue does not silently drop the event.
            raise
        db.execute("UPDATE correction_events SET status=?, result=? WHERE topic=? AND event_id=?",
                   (status,json.dumps(result,ensure_ascii=False),topic,event_id))
        return True

if __name__ == "__main__":
    if sys.argv[1:] == ["--check-shopify"]:
        check_shopify_order_values()
        sys.exit(0)
    if mode() != "preview":
        raise SystemExit("Set CORRECTIONS_MODE=preview")
    while process_one():
        pass

