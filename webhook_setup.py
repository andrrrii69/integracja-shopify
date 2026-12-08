"""Register only the five preview webhooks of this app; never change orders or invoices."""
import argparse
import hmac
import os
import sys
import sqlite3
from pathlib import Path
import requests
import shopify_auth

BASE="https://integracja-shopify-test.onrender.com/webhook/"
TOPICS={"ORDERS_CANCELLED":"orders/cancelled","ORDERS_EDITED":"orders/edited",
        "REFUNDS_CREATE":"refunds/create","ORDERS_UPDATED":"orders/updated","ORDERS_PAID":"orders/paid"}
LIST="""query PreviewSubscriptions($cursor:String) {
 webhookSubscriptions(first:100,after:$cursor) {
  pageInfo { hasNextPage endCursor }
  nodes { id topic uri filter includeFields format }
 }
}"""
CREATE="""mutation RegisterPreview($topic:WebhookSubscriptionTopic!,$input:WebhookSubscriptionInput!) {
 webhookSubscriptionCreate(topic:$topic,webhookSubscription:$input) {
  webhookSubscription { id topic uri filter includeFields format }
  userErrors { field message }
 }
}"""

def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def listing():
    cursor=None
    seen=set()
    rows=[]
    for _ in range(50):
        c=shopify_auth.graphql(LIST,{"cursor":cursor})["webhookSubscriptions"]
        for r in c["nodes"]:
            require(r["id"] not in seen,"Repeated subscription; stop")
            seen.add(r["id"])
            rows.append(r)
        if not c["pageInfo"]["hasNextPage"]:
            return rows
        cursor=c["pageInfo"]["endCursor"]
    raise RuntimeError("Subscription list incomplete")

def classify(rows):
    existing={}
    for topic,path in TOPICS.items():
        matches=[r for r in rows if r["topic"]==topic]
        require(len(matches)<=1,"Multiple subscriptions for "+topic+"; inspect manually")
        if matches:
            r=matches[0]
            require(r["uri"]==BASE+path and not r["filter"] and not r["includeFields"]
                    and r["format"]=="JSON","Existing different subscription for "+topic+"; no changes made")
            existing[topic]=r["id"]
    require(not any(r["topic"]=="ORDERS_CREATE" for r in rows),
            "This app already subscribes to ORDERS_CREATE; inspect before proceeding")
    return existing

def create(topic):
    # No automatic retry of mutations. If outcome is uncertain, list again.
    r=requests.post("https://"+shopify_auth.shop_domain()+"/admin/api/2026-10/graphql.json",
        headers={"X-Shopify-Access-Token":shopify_auth.token()},
        json={"query":CREATE,"variables":{"topic":topic,"input":{"uri":BASE+TOPICS[topic],"format":"JSON"}}},
        timeout=20,allow_redirects=False)
    require(r.status_code==200,"Subscription mutation HTTP "+str(r.status_code))
    body=r.json()
    require(not body.get("errors"),"GraphQL mutation error; inspect with --check")
    out=body["data"]["webhookSubscriptionCreate"]
    if out["userErrors"]:
        # Field paths only; do not dump arbitrary response data.
        print("WEBHOOK API REJECTED",topic,"fields:",[e.get("field") for e in out["userErrors"]],flush=True)
        raise RuntimeError("Subscription rejected; inspect app permissions/configuration")
    sub=out["webhookSubscription"]
    require(sub and classify([sub]).get(topic)==sub["id"],"Unexpected subscription response")
    print("WEBHOOK CREATED",topic,flush=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check",action="store_true")
    group.add_argument("--register-preview",action="store_true")
    args=parser.parse_args()
    require(os.getenv("CORRECTIONS_MODE")=="preview","Preview mode required")
    require(os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl","Sandbox required")
    a=os.getenv("SHOPIFY_CLIENT_SECRET","")
    b=os.getenv("SHOPIFY_WEBHOOK_SECRET","")
    require(bool(a and b and hmac.compare_digest(a,b)),"Secret mismatch")
    require(Path("/var/data").is_mount() and os.getenv("CORRECTIONS_DB_PATH")=="/var/data/corrections.sqlite3",
            "Persistent queue configuration required")
    with sqlite3.connect("file:/var/data/corrections.sqlite3?mode=ro",uri=True) as db:
        require(db.execute("PRAGMA quick_check").fetchone()[0]=="ok","Queue database invalid")
        db.execute("SELECT COUNT(*) FROM correction_events").fetchone()
    shopify_auth.check()
    existing=classify(listing())
    for topic in TOPICS:
        print("WEBHOOK",topic,"EXISTS" if topic in existing else "MISSING",flush=True)
    if args.check:
        print("WEBHOOK CHECK ONLY; NO SUBSCRIPTION CHANGES",flush=True)
        return
    # Public receiver must reject unsigned requests for all five paths.
    for path in TOPICS.values():
        r=requests.post(BASE+path,json={},timeout=15,allow_redirects=False)
        require(r.status_code==401,"Public unsigned-request check failed for "+path)
    print("PUBLIC RECEIVER UNSIGNED REQUESTS REJECTED",flush=True)
    for topic in TOPICS:
        existing=classify(listing())
        if topic not in existing:
            create(topic)
    final=classify(listing())
    require(set(final)==set(TOPICS),"Incomplete subscription registration")
    print("WEBHOOK REGISTRATION OK:",len(final),"/",len(TOPICS),flush=True)
    print("PREVIEW ONLY; NO ORDER OR INVOICE WRITES",flush=True)

if __name__=="__main__":
    try:
        main()
    except (RuntimeError,ValueError,TypeError,KeyError,sqlite3.Error,requests.RequestException) as exc:
        print("WEBHOOK STOP:",type(exc).__name__,str(exc) if type(exc) is RuntimeError else "",flush=True)
        print("CHECK EXISTING SUBSCRIPTIONS BEFORE RETRY; NO AUTOMATIC DELETION",flush=True)
        sys.exit(1)
