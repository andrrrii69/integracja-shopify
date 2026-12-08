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

TOPICS = {"orders/cancelled", "orders/edited", "refunds/create", "orders/updated", "orders/paid"}
FIELDS = ("name", "tax_symbol", "quantity", "unit_net_price", "unit", "flat_rate_tax_symbol")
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
 taxLines { rate }
 } }
 shippingLines(first: 250) { pageInfo { hasNextPage } nodes {
 id title isRemoved currentDiscountedPriceSet { shopMoney { amount currencyCode } }
 taxLines { rate }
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
    if topic == "refunds/create":
        value = body.get("order_id")
    elif topic == "orders/edited":
        value = (body.get("order_edit") or body).get("order_id")
    else:
        value = body.get("id")
    if not re.fullmatch(r"[0-9]+", str(value or "")):
        raise ReviewRequired("Missing order ID")
    return str(value)

def enqueue(topic, event_id, body):
    if topic not in TOPICS or not event_id:
        raise ReviewRequired("Missing/invalid topic or event ID")
    order_id = order_id_for(topic, body)
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO correction_events(topic,event_id,order_id) VALUES (?,?,?)",
                   (topic, event_id, order_id))

def money(amount):
    return int((Decimal(str(amount))*100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

def shop_amount(bag):
    item = bag["shopMoney"]
    if item["currencyCode"] != "PLN":
        raise ReviewRequired("Only PLN is supported")
    return Decimal(item["amount"])

def gross_cents(row):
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

def current_rows(order, before, flat_rate, diagnostics=None):
    """Use cumulative quantities from GraphQL, not independent refund deltas."""
    old = index(before)
    total = money(shop_amount(order["currentTotalPriceSet"]))
    if order["cancelledAt"]:
        if total != 0:
            raise ReviewRequired("Cancellation has nonzero current total; confirm settlement")
        return [], total
    rows = []
    exact_total = Decimal(0)
    line_rounding = []
    for field, prefix, price_field in (
        ("lineItems","product","discountedUnitPriceAfterAllDiscountsSet"),
        ("shippingLines","shipping","currentDiscountedPriceSet")):
        if order[field]["pageInfo"]["hasNextPage"]:
            raise ReviewRequired("Order needs pagination")
        for line in order[field]["nodes"]:
            qty = line["currentQuantity"] if prefix == "product" else int(not line["isRemoved"])
            if not qty:
                continue
            if line.get("isGiftCard"):
                raise ReviewRequired("Gift card")
            if not line.get("id"):
                raise ReviewRequired("Missing line identifier")
            key = prefix + ":" + line["id"].rsplit("/",1)[-1]
            line_amount = exact_product_amount(line) if prefix == "product" else shop_amount(line[price_field])
            amount = line_amount / qty
            if amount == 0:
                continue
            if amount < 0:
                raise ReviewRequired("Negative line price")
            rate = sum((Decimal(str(x["rate"])) for x in line["taxLines"]), Decimal(0))
            if rate not in (Decimal("0.23"), Decimal("0.08"), Decimal("0.05")):
                raise ReviewRequired("Unverified VAT rate")
            net = money(amount/(1+rate) if order["taxesIncluded"] else amount)
            symbol = str(int(rate*100))
            row = {"key":key, "name":line["title"] if prefix=="product" else "Wysyłka - "+line["title"],
                   "quantity":qty, "unit_net_price":net, "tax_symbol":symbol,
                   "flat_rate_tax_symbol":flat_rate}
            if key in old and old[key].get("unit"):
                row["unit"] = old[key]["unit"]
            expected_gross = money(line_amount if order["taxesIncluded"] else line_amount*(1+rate))
            exact_total += Decimal(expected_gross)
            line_rounding.append(gross_cents(row)-expected_gross)
            rows.append(row)
    represented_total = sum(gross_cents(r) for r in rows)
    if diagnostics is not None:
        diagnostics.update({
            "source_delta": int(exact_total)-total,
            "net_rounding_delta": represented_total-int(exact_total),
            "line_rounding_count":sum(d != 0 for d in line_rounding),
            "largest_line_rounding":max(map(abs,line_rounding),default=0),
        })
    if int(exact_total) != total:
        raise ReviewRequired("Shopify line allocations do not reconcile to order total")
    if represented_total != total or any(line_rounding):
        raise ReviewRequired("Net unit price rounding differs from exact line gross")
    return rows, total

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
            old = dict(new, quantity=0)
        if new is None:
            new = dict(old, quantity=0)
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
        except ReviewRequired as exc:
            counts["review"] += 1
            reason = str(exc)
            reasons[reason] = reasons.get(reason, 0) + 1
            if diagnostic:
                signature = tuple(diagnostic[k] for k in ("source_delta","net_rounding_delta","line_rounding_count","largest_line_rounding"))
                breakdown[signature] = breakdown.get(signature,0)+1
    print("SHOPIFY DETAIL QUERY OK; orders checked:",len(ids),flush=True)
    print("SHOPIFY TOTALS MATCHED:",counts["matched"],flush=True)
    print("SHOPIFY TOTALS REVIEW:",counts["review"],flush=True)
    print("SHOPIFY SAMPLE CANCELLED:",counts["cancelled"],flush=True)
    print("SHOPIFY SAMPLE REFUNDED:",counts["refunded"],flush=True)
    for reason,count in sorted(reasons.items()):
        print("REVIEW REASON:",reason,"COUNT:",count,flush=True)
    for (source, rounding, affected, largest), count in sorted(breakdown.items()):
        print("DELTA GROsze: source=",source,"net_rounding=",rounding,"affected_lines=",affected,"max_line_delta=",largest,"orders=",count,flush=True)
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
