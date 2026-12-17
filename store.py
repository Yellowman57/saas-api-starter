"""Persistence, migrations and local-only credential administration."""
import argparse
import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager

SCHEMA = """
CREATE TABLE tenants (
    name TEXT PRIMARY KEY, quota INTEGER NOT NULL CHECK(quota > 0)
);
CREATE TABLE credentials (
    digest TEXT PRIMARY KEY, tenant TEXT NOT NULL REFERENCES tenants(name),
    role TEXT NOT NULL CHECK(role IN ('reader','writer')), expires INTEGER NOT NULL
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant TEXT NOT NULL REFERENCES tenants(name),
    name TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    created INTEGER NOT NULL, UNIQUE(tenant,name)
);
CREATE INDEX by_tenant ON projects(tenant,id);
CREATE TABLE replays (
    tenant TEXT NOT NULL REFERENCES tenants(name), token TEXT NOT NULL,
    body TEXT NOT NULL, response TEXT NOT NULL, expires INTEGER NOT NULL,
    PRIMARY KEY(tenant,token)
);
CREATE INDEX expiry ON replays(expires);
CREATE TABLE audit (
    seq INTEGER PRIMARY KEY, tenant TEXT NOT NULL REFERENCES tenants(name),
    actor TEXT NOT NULL, action TEXT NOT NULL, resource TEXT NOT NULL,
    ts INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX history ON audit(tenant,seq);
CREATE TABLE usage (
    tenant TEXT PRIMARY KEY REFERENCES tenants(name), minute INTEGER, hits INTEGER
);
"""


def connect():
    db = sqlite3.connect(os.getenv("DB_PATH", "service.db"), timeout=3, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def transaction(write=True):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def migrate():
    with closing(connect()) as db:
        db.execute("PRAGMA journal_mode=WAL")
    with transaction() as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in SCHEMA.strip().rstrip(";").split(";"):
                db.execute(statement)
            db.execute("PRAGMA user_version=1")
        elif version != 1:
            raise RuntimeError("Unsupported schema version")


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def audit(db, tenant, actor, action, resource):
    db.execute("INSERT INTO audit(tenant,actor,action,resource) VALUES(?,?,?,?)",
               (tenant, actor, action, resource))


def issue(tenant, role, days=90, quota=1000):
    if not tenant.strip() or len(tenant) > 80 or not 1 <= days <= 365 or quota < 1:
        raise ValueError("Invalid tenant, lifetime or quota")
    key = "sk_" + secrets.token_urlsafe(32)
    with transaction() as db:
        db.execute("INSERT INTO tenants VALUES(?,?) ON CONFLICT DO NOTHING", (tenant, quota))
        db.execute("INSERT INTO credentials VALUES(?,?,?,?)",
                   (digest(key), tenant, role, int(time.time()) + days * 86400))
        audit(db, tenant, "operator", "issue." + role, digest(key)[:16])
    return key


def revoke(tenant, identifier):
    with transaction() as db:
        result = db.execute("DELETE FROM credentials WHERE tenant=? AND substr(digest,1,16)=?",
                            (tenant, identifier))
        if result.rowcount != 1:
            raise ValueError("Unknown or ambiguous key ID")
        audit(db, tenant, "operator", "revoke", identifier)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("migrate")
    create = commands.add_parser("issue")
    create.add_argument("tenant")
    create.add_argument("role", choices=["reader", "writer"])
    create.add_argument("--days", type=int, default=90)
    create.add_argument("--quota", type=int, default=1000, help="Only used for new tenants")
    remove = commands.add_parser("revoke")
    remove.add_argument("tenant")
    remove.add_argument("identifier")
    commands.add_parser("keys").add_argument("tenant")
    args = parser.parse_args()
    migrate()
    if args.cmd == "issue":
        print(issue(args.tenant, args.role, args.days, args.quota))
    elif args.cmd == "revoke":
        revoke(args.tenant, args.identifier)
    elif args.cmd == "keys":
        with transaction(False) as db:
            for row in db.execute("SELECT substr(digest,1,16),role,datetime(expires,'unixepoch') "
                                  "FROM credentials WHERE tenant=?", (args.tenant,)):
                print(*row)
