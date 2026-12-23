"""Fiscal readiness guard. Production GET only; no POST, no invoice or order changes.
Reconstruct remote history and compare it with staged effective invoice state.
A new or changed remote correction requires review; never infer missing history.
"""
import argparse
import getpass
import os
import sqlite3
import time
import warnings
from collections import Counter, defaultdict
from pathlib import Path
import requests
from staged_registry import load
from historical_baselines import service, signature, replay_one, NeedsReview
from historical_balances_check import amounts
from historical_corrections_check import uid, number
from invoice_ledger import canonical

BASE="https://api.infakt.pl/api/v3"
ROOT=Path("/var/data")
STATUSES={"issued","paid","sent","printed"}
class FiscalReview(ValueError):
    pass

def require(ok,reason):
    if not ok:
        raise FiscalReview(reason)

class ReadAPI:
    def __init__(self,key):
        require(bool(key),"empty_key")
        self.session=requests.Session()
        self.session.headers.update({"X-inFakt-ApiKey":key,"Accept":"application/json"})
    def get(self,path,params=None):
        for attempt in range(4):
            time.sleep(.25)
            response=self.session.get(BASE+path,params=params,timeout=25,allow_redirects=False)
            if response.status_code==429 and attempt<3:
                try:
                    delay=min(60,max(2,int(response.headers.get("Retry-After","5"))))
                except ValueError:
                    delay=5
                time.sleep(delay)
                continue
            if response.status_code!=200:
                raise RuntimeError("GET HTTP "+str(response.status_code))
            return response.json()
        raise RuntimeError("Read retry limit")
    def scan(self,path,params=None):
        seen=set()
        for _ in range(2500):
            result=self.get(path,dict(params or {},limit=10,offset=len(seen)))
            items=result if isinstance(result,list) else result.get("entities",result.get("items"))
            require(isinstance(items,list),"list_format")
            if not items:
                return
            ids=[uid(x["uuid"]) for x in items]
            require(len(set(ids))==len(ids) and not seen.intersection(ids),"repeated_page")
            seen.update(ids)
            yield from items
        raise RuntimeError("Incomplete pagination")

def correction_index(api):
    by_ref=defaultdict(list)
    by_number=defaultdict(list)
    for r in api.scan("/corrective_invoices.json"):
        u=uid(r["uuid"])
        if not number(r.get("number")) or not number(r.get("corrected_invoice_number")):
            r=api.get("/corrective_invoices/"+u+".json")
            require(uid(r["uuid"])==u,"correction_index_uuid")
        n=number(r.get("number"))
        ref=number(r.get("corrected_invoice_number"))
        require(bool(n and ref),"correction_reference_missing")
        by_ref[ref].append((u,n,ref))
        by_number[n].append(u)
    return by_ref,by_number

def history_for(index,original_number):
    by_ref,by_number=index
    require(original_number not in by_number,"original_number_is_correction")
    pending=[original_number]
    visited=set()
    found={}
    while pending:
        ref=pending.pop()
        require(ref not in visited,"correction_reference_cycle")
        visited.add(ref)
        for u,n,parent in by_ref.get(ref,[]):
            require(u not in found and len(by_number[n])==1,"ambiguous_correction_number")
            found[u]=(n,parent)
            pending.append(n)
    return found

def verify_effective(api,index,record):
    inv_uuid=uid(record["invoice_uuid"])
    inv=api.get("/invoices/"+inv_uuid+".json")
    n=number(record["invoice_number"])
    require(uid(inv["uuid"])==inv_uuid and number(inv.get("number"))==n and bool(n),"original_identity")
    require(inv.get("currency")=="PLN" and bool(inv.get("client_id")) and inv.get("status") in STATUSES,"original_metadata")
    current=[service(s) for s in inv["services"]]
    require(tuple(sum(r[k] for r in current) for k in ("gross_price","net_price","tax_price"))==amounts(inv),"original_totals")
    require(all(r.get("flat_rate_tax_symbol")=="5.5" for r in current),"original_flat_rate")
    indexed=history_for(index,n)
    require(set(indexed)==set(record["indexed_correction_uuids"]),"remote_history_changed")
    docs={}
    for u,(cn,ref) in indexed.items():
        doc=api.get("/corrective_invoices/"+u+".json")
        require(uid(doc["uuid"])==u and number(doc.get("number"))==cn and number(doc.get("corrected_invoice_number"))==ref,"correction_identity")
        require(doc.get("client_id")==inv["client_id"] and doc.get("currency")=="PLN" and doc.get("status") in STATUSES,"correction_metadata")
        require(all(str(s.get("flat_rate_tax_symbol"))=="5.5" for s in doc["services"]),"correction_flat_rate")
        docs[u]=doc
    applied={n}
    payment_ids=record.get("correction_payment_transaction_ids",[])
    ordered=record["indexed_correction_uuids"]
    # Journal-owned positive corrections have a verified sequence even when
    # their changes touch different lines and both reference the original.
    if payment_ids and len(payment_ids)==len(ordered):
        require(len(set(payment_ids))==len(payment_ids) and len(ordered)==len(docs),
                "duplicate_correction_payment")
        for u in ordered:
            doc=docs[u]
            require(number(doc["corrected_invoice_number"]) in applied,"correction_sequence_parent")
            gross=amounts(doc)[0]
            require(doc.get("status")=="paid" and bool(doc.get("paid_date")) and gross>0
                    and doc.get("paid_price")==gross and doc.get("left_to_pay")==0,
                    "correction_payment_history_changed")
            current=replay_one(current,doc)
            applied.add(number(doc["number"]))
    else:
        while docs:
            options=[]
            for u,doc in docs.items():
                if number(doc["corrected_invoice_number"]) in applied:
                    try:
                        options.append((u,replay_one(current,doc)))
                    except (ValueError,TypeError,KeyError,ArithmeticError,RuntimeError):
                        pass
            require(len(options)==1,"ambiguous_correction_sequence")
            u,current=options[0]
            applied.add(number(docs.pop(u)["number"]))
    canonical(record["invoice_rows"])
    require(Counter(map(signature,current))==Counter(map(signature,record["invoice_rows"])),"effective_invoice_changed")
    return inv

def check_live():
    require(ROOT.is_mount() and os.getenv("CORRECTIONS_MODE")=="preview" and os.getenv("INFAKT_HOST")=="api.sandbox-infakt.pl","preview_only")
    records,links=load()
    with warnings.catch_warnings():
        warnings.simplefilter("error",getpass.GetPassWarning)
        key=getpass.getpass("Production inFakt key (hidden; GET only): ").strip()
    api=ReadAPI(key)
    index=correction_index(api)
    # Verify every staged order with prior corrections and two ordinary invoices.
    # This is a sample/readiness check, NOT approval of other historical links.
    selected=[(oid,r) for oid,r in sorted(records.items()) if r["indexed_correction_uuids"]]
    selected+= [(oid,r) for oid,r in sorted(records.items()) if not r["indexed_correction_uuids"]][:2]
    stats=Counter()
    for oid,r in selected:
        try:
            verify_effective(api,index,r)
            stats["verified"]+=1
            if r["indexed_correction_uuids"]:
                stats["verified_with_prior_corrections"]+=1
        except (FiscalReview,NeedsReview,KeyError,TypeError,ArithmeticError) as e:
            stats["review"]+=1
            print("FISCAL REVIEW",oid,str(e) if isinstance(e,(FiscalReview,NeedsReview)) else type(e).__name__,flush=True)
    print("FISCAL SAMPLE:",len(selected))
    for k,v in sorted(stats.items()):
        print("FISCAL RESULT",k,"=",v)
    print("PRODUCTION GET ONLY; NO DOCUMENTS, EMAILS OR ORDER WRITES")

def self_test():
    import unittest
    from unittest.mock import Mock
    from uuid import uuid4
    def line(q):
        return {"key":"product:1","name":"TEST","quantity":q,"unit_net_price":100,
                "net_price":100*q,"tax_price":23*q,"gross_price":123*q,"tax_symbol":"23","flat_rate_tax_symbol":"5.5"}
    class Tests(unittest.TestCase):
        def setUp(self):
            self.u=str(uuid4())
            self.c=str(uuid4())
            self.inv={"uuid":self.u,"number":"1/TEST","client_id":42,"currency":"PLN","status":"issued",
                      "gross_price":246,"net_price":200,"tax_price":46,"services":[line(2)]}
            self.doc={"uuid":self.c,"number":"1/KOR/TEST","corrected_invoice_number":"1/TEST","client_id":42,
                      "currency":"PLN","status":"issued","gross_price":-123,"net_price":-100,"tax_price":-23,
                      "services":[dict(line(2),group="1",correction=False),dict(line(1),group="1",correction=True)]}
            self.api=Mock()
            self.api.get.side_effect=lambda path: self.doc if path.startswith("/corrective_") else self.inv
            self.index=({"1/TEST":[(self.c,"1/KOR/TEST","1/TEST")]},{"1/KOR/TEST":[self.c]})
            self.record={"invoice_uuid":self.u,"invoice_number":"1/TEST","invoice_rows":[line(1)],"indexed_correction_uuids":[self.c]}
        def test_verified(self):
            self.assertEqual(verify_effective(self.api,self.index,self.record)["uuid"],self.u)
        def test_new_remote_correction_blocks(self):
            self.record["indexed_correction_uuids"]=[]
            with self.assertRaisesRegex(FiscalReview,"remote_history_changed"):
                verify_effective(self.api,self.index,self.record)
        def test_flat_rate_missing_blocks(self):
            self.doc["services"][1]["flat_rate_tax_symbol"]=None
            with self.assertRaisesRegex(FiscalReview,"correction_flat_rate"):
                verify_effective(self.api,self.index,self.record)
        def test_changed_effective_state_blocks(self):
            self.record["invoice_rows"]=[line(2)]
            with self.assertRaisesRegex(FiscalReview,"effective_invoice_changed"):
                verify_effective(self.api,self.index,self.record)
        def test_wrong_client_blocks(self):
            self.doc["client_id"]=43
            with self.assertRaisesRegex(FiscalReview,"correction_metadata"):
                verify_effective(self.api,self.index,self.record)
        def test_number_collision_blocks(self):
            self.index[1]["1/KOR/TEST"].append(str(uuid4()))
            with self.assertRaisesRegex(FiscalReview,"ambiguous_correction_number"):
                verify_effective(self.api,self.index,self.record)
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests))
    if not result.wasSuccessful():
        raise SystemExit(1)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-test",action="store_true")
    g.add_argument("--check",action="store_true")
    a=p.parse_args()
    if a.self_test:
        self_test()
    else:
        check_live()
