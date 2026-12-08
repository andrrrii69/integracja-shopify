"""Read-only local operational status, with a Shopify gap inventory.
No invoice creation, no subscription changes, no customer details.
"""
import sqlite3
import json
from datetime import datetime, timezone
from collections import Counter
import shopify_auth

def read(name):
    return sqlite3.connect("file:/var/data/"+name+"?mode=ro",uri=True)

def main():
    with read("historical_links.sqlite3") as db:
        sha,shop,start,end=db.execute("SELECT snapshot_sha,shop,window_start,window_end FROM audit_metadata WHERE id=1").fetchone()
        assert shop==shopify_auth.shop_domain()
        links=dict(db.execute("SELECT order_id,status FROM historical_links"))
    with read("historical_baselines.sqlite3") as db:
        baselines=dict(db.execute("SELECT order_id,status FROM baseline_candidates WHERE snapshot_sha=?",(sha,)))
        print("BASELINES:",dict(Counter(baselines.values())))
    with read("corrections.sqlite3") as db:
        print("EVENTS:",db.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0])
        print("PREVIEW RESULTS:",db.execute("SELECT category,COUNT(*) FROM queue_preview_results GROUP BY category").fetchall())
        print("UNPREVIEWED:",db.execute("SELECT COUNT(*) FROM correction_events e LEFT JOIN queue_preview_results p ON e.topic=p.topic AND e.event_id=p.event_id WHERE e.status='pending' AND p.event_id IS NULL").fetchone()[0])
    try:
        with read("preview_worker.sqlite3") as db:
            row=db.execute("SELECT checked_at,status,detail FROM worker_status WHERE id=1").fetchone()
            if row:
                print("WORKER:",row[1],"heartbeat_age_seconds:",int((datetime.now(timezone.utc)-datetime.fromisoformat(row[0])).total_seconds()))
                print("WORKER DETAIL:",row[2])
    except sqlite3.Error:
        print("WORKER: no heartbeat yet")
    cursor=None
    seen=set()
    gap=0
    boundary=datetime.fromisoformat(end)
    for _ in range(100):
        conn=shopify_auth.graphql("""query NewOrders($q:String!,$cursor:String){
          orders(first:100,query:$q,after:$cursor,sortKey:CREATED_AT){
           pageInfo{hasNextPage endCursor} nodes{id createdAt}
          }}""",{"q":"created_at:>='"+end+"'","cursor":cursor})["orders"]
        for o in conn["nodes"]:
            oid=o["id"].rsplit("/",1)[-1]
            if oid in seen:
                raise RuntimeError("Duplicate pagination")
            seen.add(oid)
            if datetime.fromisoformat(o["createdAt"].replace("Z","+00:00"))>boundary and oid not in links:
                gap+=1
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor=conn["pageInfo"]["endCursor"]
    else:
        raise RuntimeError("Incomplete pagination")
    print("ORDERS AFTER HISTORICAL AUDIT WITHOUT STAGED LINK:",gap)
    print("READ ONLY; NO REMOTE WRITES")

if __name__=="__main__":
    main()
