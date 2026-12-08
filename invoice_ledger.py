"""Durable operation ledger prototype. No network access or document issuance.

Only an independently verified invoice baseline can seed a new order.
An operation is reserved before any future external write. A pending operation
survives restarts and blocks further writes until explicitly reconciled.
Never retry an uncertain POST merely because a timeout or crash occurred.
"""
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager

class LedgerConflict(RuntimeError):
    pass

def canonical(rows):
    if not isinstance(rows,list):
        raise ValueError("Expected service rows")
    keys=set()
    for row in rows:
        key=row.get("key")
        if not isinstance(key,str) or not key or key in keys:
            raise ValueError("Missing or duplicate line key")
        keys.add(key)
        for field in ("quantity","unit_net_price","net_price","tax_price","gross_price"):
            if type(row.get(field)) is not int or row[field]<0:
                raise ValueError("Invalid service value: "+field)
        if row["quantity"]<=0 or row["quantity"]*row["unit_net_price"]!=row["net_price"] or row["net_price"]+row["tax_price"]!=row["gross_price"]:
            raise ValueError("Inconsistent line values")
    encoded=json.dumps(sorted(rows,key=lambda x:x["key"]),sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
    return encoded,hashlib.sha256(encoded.encode()).hexdigest()

def verified_uuid(value):
    return str(uuid.UUID(str(value)))

class Ledger:
    def __init__(self,path):
        if not os.path.isabs(path) or not os.path.isdir(os.path.dirname(path)):
            raise ValueError("Absolute ledger path with an existing directory required")
        self.path=path
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS invoice_state(
                order_id TEXT PRIMARY KEY, invoice_uuid TEXT UNIQUE NOT NULL,
                revision INTEGER NOT NULL, state_hash TEXT NOT NULL, rows_json TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS invoice_operations(
                operation_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES invoice_state(order_id),
                base_revision INTEGER NOT NULL, target_hash TEXT NOT NULL, target_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('reserved','verified')),
                correction_uuid TEXT UNIQUE, UNIQUE(order_id,base_revision)
            )""")
    @contextmanager
    def transaction(self):
        db=sqlite3.connect(self.path,timeout=10,isolation_level=None)
        db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def seed_verified(self,order_id,invoice_uuid,rows):
        order_id=str(order_id)
        if not order_id.isdecimal():
            raise ValueError("Invalid Shopify order ID")
        invoice_uuid=verified_uuid(invoice_uuid)
        encoded,fingerprint=canonical(rows)
        with self.transaction() as db:
            old=db.execute("SELECT * FROM invoice_state WHERE order_id=?",(order_id,)).fetchone()
            if old:
                if old["revision"]==0 and old["invoice_uuid"]==invoice_uuid and old["state_hash"]==fingerprint:
                    return False
                raise LedgerConflict("Order already mapped; cannot replace verified history")
            try:
                db.execute("INSERT INTO invoice_state VALUES(?,?,0,?,?)",(order_id,invoice_uuid,fingerprint,encoded))
            except sqlite3.IntegrityError as exc:
                raise LedgerConflict("Invoice already mapped") from exc
        return True

    def reserve(self,order_id,expected_revision,target_rows):
        encoded,fingerprint=canonical(target_rows)
        order_id=str(order_id)
        with self.transaction() as db:
            state=db.execute("SELECT * FROM invoice_state WHERE order_id=?",(order_id,)).fetchone()
            if not state or state["revision"]!=expected_revision:
                raise LedgerConflict("Unknown order or stale revision")
            pending=db.execute("SELECT operation_id FROM invoice_operations WHERE order_id=? AND status='reserved'",(order_id,)).fetchone()
            if pending:
                raise LedgerConflict("Unresolved operation; reconcile externally before any write")
            if fingerprint==state["state_hash"]:
                return None
            op=str(uuid.uuid4())
            db.execute("INSERT INTO invoice_operations VALUES(?,?,?,?,?,'reserved',NULL)",(op,order_id,expected_revision,fingerprint,encoded))
            return op

    def confirm_verified(self,operation_id,correction_uuid,verified_rows):
        """Caller MUST first verify the remote correction and its effective state.
        This storage layer does not verify inFakt responses itself."""
        correction_uuid=verified_uuid(correction_uuid)
        _,fingerprint=canonical(verified_rows)
        with self.transaction() as db:
            op=db.execute("SELECT * FROM invoice_operations WHERE operation_id=?",(operation_id,)).fetchone()
            if not op or op["target_hash"]!=fingerprint:
                raise LedgerConflict("Verification does not match reserved target")
            if op["status"]=="verified":
                if op["correction_uuid"]==correction_uuid:
                    return False
                raise LedgerConflict("Operation already linked to another correction")
            state=db.execute("SELECT * FROM invoice_state WHERE order_id=?",(op["order_id"],)).fetchone()
            if state["revision"]!=op["base_revision"] or state["invoice_uuid"]==correction_uuid:
                raise LedgerConflict("Invalid original/revision")
            if db.execute("SELECT 1 FROM invoice_state WHERE invoice_uuid=?",(correction_uuid,)).fetchone():
                raise LedgerConflict("Correction UUID is an original invoice")
            try:
                db.execute("UPDATE invoice_operations SET status='verified',correction_uuid=? WHERE operation_id=?",(correction_uuid,operation_id))
                db.execute("UPDATE invoice_state SET revision=revision+1,state_hash=?,rows_json=? WHERE order_id=?",(fingerprint,op["target_json"],op["order_id"]))
            except sqlite3.IntegrityError as exc:
                raise LedgerConflict("Duplicate correction UUID") from exc
        return True

    def state(self,order_id):
        with self.transaction() as db:
            row=db.execute("SELECT * FROM invoice_state WHERE order_id=?",(str(order_id),)).fetchone()
            return dict(row) if row else None

if __name__=="__main__":
    import tempfile
    import unittest
    from concurrent.futures import ThreadPoolExecutor

    def rows(q):
        return [] if q==0 else [{"key":"product:1","name":"TEST","quantity":q,"unit_net_price":100,
                                  "net_price":q*100,"tax_price":q*23,"gross_price":q*123}]
    class LedgerTests(unittest.TestCase):
        def setUp(self):
            self.tmp=tempfile.TemporaryDirectory()
            self.addCleanup(self.tmp.cleanup)
            self.path=os.path.join(self.tmp.name,"ledger.sqlite")
            self.l=Ledger(self.path)
            self.original=str(uuid.uuid4())
            self.l.seed_verified("123",self.original,rows(3))
        def test_same_state(self):
            self.assertIsNone(self.l.reserve("123",0,rows(3)))
        def test_unknown_order(self):
            with self.assertRaises(LedgerConflict):
                self.l.reserve("456",0,rows(1))
        def test_restart_blocks_uncertain_operation(self):
            self.l.reserve("123",0,rows(2))
            with self.assertRaises(LedgerConflict):
                Ledger(self.path).reserve("123",0,rows(2))
        def test_concurrent_reservations(self):
            def attempt(i):
                try:
                    return bool(Ledger(self.path).reserve("123",0,rows(2)))
                except LedgerConflict:
                    return False
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual(sum(pool.map(attempt,range(8))),1)
        def test_mismatch_blocks(self):
            op=self.l.reserve("123",0,rows(2))
            with self.assertRaises(LedgerConflict):
                self.l.confirm_verified(op,str(uuid.uuid4()),rows(1))
            self.assertEqual(self.l.state("123")["revision"],0)
        def test_multiple_corrections_and_replay(self):
            op=self.l.reserve("123",0,rows(2))
            uid=str(uuid.uuid4())
            self.assertTrue(self.l.confirm_verified(op,uid,rows(2)))
            self.assertFalse(self.l.confirm_verified(op,uid,rows(2)))
            with self.assertRaises(LedgerConflict):
                self.l.reserve("123",0,rows(2))
            op2=self.l.reserve("123",1,rows(0))
            with self.assertRaises(LedgerConflict):
                self.l.confirm_verified(op2,uid,rows(0))
            self.assertTrue(self.l.confirm_verified(op2,str(uuid.uuid4()),rows(0)))
            self.assertEqual(Ledger(self.path).state("123")["revision"],2)
        def test_duplicate_original(self):
            with self.assertRaises(LedgerConflict):
                self.l.seed_verified("456",self.original,rows(3))
    unittest.main()
