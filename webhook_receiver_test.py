"""Local HTTP receiver tests. No network calls, no real order IDs or credentials."""
import os
import tempfile
import unittest
import sqlite3
import json
import hmac
import hashlib
import base64
from pathlib import Path
from unittest.mock import patch

def run():
    # Keep temporary databases separate from all real data.
    root=Path("/var/data")
    if not root.is_mount():
        raise RuntimeError("Persistent disk is not mounted")
    with tempfile.TemporaryDirectory(prefix="webhook-tests-",dir=root) as tmp:
        with patch.dict(os.environ,{"DB_PATH":tmp+"/legacy.sqlite3",
            "CORRECTIONS_DB_PATH":tmp+"/queue.sqlite3",
            "CORRECTIONS_MODE":"preview","SHOPIFY_WEBHOOK_SECRET":"synthetic-test-secret",
            "SHOPIFY_SHOP_DOMAIN":"synthetic-test.myshopify.com",
            "INFAKT_HOST":"api.sandbox-infakt.pl","INFAKT_API_KEY":""}):
            import app
            import corrections
            class ReceiverTests(unittest.TestCase):
                def setUp(self):
                    self.client=app.app.test_client()
                    db=corrections.connect()
                    try:
                        with db:
                            db.execute("DELETE FROM correction_events")
                    finally:
                        db.close()
                def send(self,topic="refunds/create",body=None,event="test-event",shop="synthetic-test.myshopify.com",bad=False,header_topic=None):
                    raw=json.dumps({"order_id":900000000000001} if body is None else body).encode()
                    sig=base64.b64encode(hmac.new(b"synthetic-test-secret",raw,hashlib.sha256).digest()).decode()
                    return self.client.post("/webhook/"+topic,data=raw,content_type="application/json",
                        headers={"X-Shopify-Hmac-Sha256":"invalid" if bad else sig,
                                 "X-Shopify-Event-Id":event,"X-Shopify-Shop-Domain":shop,
                                 "X-Shopify-Topic":header_topic or topic})
                def count(self):
                    with sqlite3.connect(tmp+"/queue.sqlite3") as db:
                        return db.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0]
                def test_valid_topics(self):
                    for topic in sorted(corrections.TOPICS):
                        body={"order_id":900000000000001} if topic=="refunds/create" else (
                            {"order_edit":{"order_id":900000000000001}} if topic=="orders/edited" else {"id":900000000000001})
                        self.assertEqual(self.send(topic,body).status_code,200)
                    self.assertEqual(self.count(),5)
                def test_duplicate(self):
                    self.assertEqual(self.send().status_code,200)
                    self.assertEqual(self.send().status_code,200)
                    self.assertEqual(self.count(),1)
                def test_conflicting_order(self):
                    self.assertEqual(self.send().status_code,200)
                    self.assertEqual(self.send(body={"order_id":900000000000002}).status_code,400)
                    self.assertEqual(self.count(),1)
                def test_bad_hmac(self):
                    self.assertEqual(self.send(bad=True).status_code,401)
                    self.assertEqual(self.count(),0)
                def test_wrong_shop(self):
                    self.assertEqual(self.send(shop="wrong.myshopify.com").status_code,403)
                    self.assertEqual(self.count(),0)
                def test_wrong_topic(self):
                    self.assertEqual(self.send(header_topic="orders/paid").status_code,400)
                    self.assertEqual(self.count(),0)
                def test_bad_body(self):
                    self.assertEqual(self.send(body=[]).status_code,400)
                    self.assertEqual(self.send(body={}).status_code,400)
                    self.assertEqual(self.count(),0)
                def test_missing_event(self):
                    self.assertEqual(self.send(event="").status_code,400)
                    self.assertEqual(self.count(),0)
                def test_disabled(self):
                    with patch.dict(os.environ,{"CORRECTIONS_MODE":"off"}):
                        self.assertEqual(self.send().status_code,503)
                    self.assertEqual(self.count(),0)
                def test_invoice_block(self):
                    with patch.object(app,"create_invoice",side_effect=AssertionError("Invoice write forbidden")):
                        self.assertEqual(self.send("orders/create",{"id":900000000000001}).status_code,503)
                    self.assertEqual(self.count(),0)
                def test_db_failure(self):
                    with patch.object(corrections,"connect",side_effect=sqlite3.OperationalError("synthetic failure")):
                        self.assertEqual(self.send().status_code,503)
                    self.assertEqual(self.count(),0)
            with patch("requests.sessions.Session.request",side_effect=AssertionError("Network forbidden in receiver tests")):
                result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(ReceiverTests))
            if not result.wasSuccessful():
                raise SystemExit(1)
    print("WEBHOOK RECEIVER TESTS OK; NO LIVE QUEUE OR REMOTE WRITES",flush=True)

if __name__=="__main__":
    run()
