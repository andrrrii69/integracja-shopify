"""Shopify authentication for an app and store owned by the same organization."""
import os
import re
import time
import threading
import requests

_lock = threading.Lock()
_cached = None

def shop_domain():
    value = os.environ.get("SHOPIFY_SHOP_DOMAIN", "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", value):
        raise ValueError("SHOPIFY_SHOP_DOMAIN must be the store's myshopify.com hostname")
    return value

def token(force=False):
    global _cached
    shop = shop_domain()
    client_id = os.environ["SHOPIFY_CLIENT_ID"].strip()
    secret = os.environ["SHOPIFY_CLIENT_SECRET"].strip()
    if not client_id or not secret:
        raise RuntimeError("Empty Shopify credentials")
    with _lock:
        if not force and _cached and _cached[0:2] == (shop, client_id) and time.monotonic() < _cached[3]:
            return _cached[2]
        r = requests.post("https://"+shop+"/admin/oauth/access_token",
            data={"grant_type":"client_credentials","client_id":client_id,"client_secret":secret},
            timeout=15,allow_redirects=False)
        if r.status_code != 200:
            # Report only recognized error codes, never arbitrary response text.
            try:
                error = r.json().get("error")
            except (ValueError, AttributeError):
                error = None
            allowed = {"app_not_installed", "shop_not_permitted", "invalid_client",
                       "invalid_grant", "invalid_request", "unauthorized_client",
                       "unsupported_grant_type", "invalid_scope", "access_denied"}
            code = error if isinstance(error, str) and error in allowed else "unrecognized_error"
            raise RuntimeError("Shopify token HTTP "+str(r.status_code)+"; code="+code)
        data = r.json()
        access = data.get("access_token")
        lifetime = int(data.get("expires_in",0))
        if not access or lifetime<=60:
            raise RuntimeError("Invalid Shopify token response")
        _cached = (shop,client_id,access,time.monotonic()+lifetime-60)
        return access

def graphql(query,variables=None):
    url = "https://"+shop_domain()+"/admin/api/2026-10/graphql.json"
    # Retry only on explicit authentication rejection, and only for this read helper.
    if not query.lstrip().startswith("query "):
        raise ValueError("This helper supports read-only GraphQL queries")
    for attempt in range(2):
        r = requests.post(url,headers={"X-Shopify-Access-Token":token(force=bool(attempt))},
            json={"query":query,"variables":variables or {}},timeout=20,allow_redirects=False)
        if r.status_code==401 and not attempt:
            continue
        if r.status_code!=200:
            raise RuntimeError("Shopify GraphQL HTTP "+str(r.status_code))
        body=r.json()
        if body.get("errors") or not isinstance(body.get("data"),dict):
            raise RuntimeError("Shopify GraphQL error (details omitted)")
        return body["data"]
    raise RuntimeError("Shopify authentication failed")

def check():
    data=graphql("""query Check {
        currentAppInstallation { accessScopes { handle } }
        orders(first: 1) { nodes { id } }
    }""")
    scopes=sorted(s["handle"] for s in data["currentAppInstallation"]["accessScopes"])
    print("SHOPIFY AUTH OK",flush=True)
    print("SHOPIFY GRANTED SCOPES:",",".join(scopes),flush=True)
    print("SHOPIFY ORDERS READ OK; sample count:",len(data["orders"]["nodes"]),flush=True)
    if "read_all_orders" not in scopes:
        print("NOTICE: historical order access not confirmed",flush=True)
    return 0

if __name__=="__main__":
    try:
        # Never print tokens, response bodies, order identifiers or customer details.
        check()
    except (KeyError,ValueError,TypeError,RuntimeError,requests.RequestException) as exc:
        print("SHOPIFY CHECK FAILED:",type(exc).__name__,flush=True)
        if isinstance(exc,RuntimeError):
            print(str(exc),flush=True)
        raise SystemExit(1)
