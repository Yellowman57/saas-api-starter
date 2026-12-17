"""Versioned service API. Each protected operation derives its tenant from the key."""
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from store import audit, digest, migrate, transaction

RPM = int(os.getenv("TENANT_RPM", "120"))
if RPM < 1:
    raise ValueError("TENANT_RPM must be positive")


@asynccontextmanager
async def lifespan(app):
    migrate()
    yield


app = FastAPI(title="Tenant Projects", version="1.0.0", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


@app.middleware("http")
async def observe(request: Request, call_next):
    started = time.monotonic()
    rid = uuid.uuid4().hex
    try:
        response = await call_next(request)
    except Exception:
        logging.exception("Internal failure request_id=%s", rid)
        response = JSONResponse({"detail": "Internal error"}, 500)
    response.headers.update({"X-Request-ID": rid, "Cache-Control": "no-store",
                             "X-Content-Type-Options": "nosniff"})
    print(json.dumps(dict(request_id=rid, method=request.method, status=response.status_code,
                          route=getattr(request.scope.get("route"), "path", "unknown"),
                          ms=round((time.monotonic() - started) * 1000, 2))), flush=True)
    return response


@app.exception_handler(sqlite3.Error)
async def unavailable(request, exc):
    logging.error("Database failure %s", getattr(exc, "sqlite_errorname", "unknown"))
    return JSONResponse({"detail": "Storage unavailable"}, 503, headers={"Retry-After": "3"})


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return JSONResponse({"detail": "Invalid input", "fields": [
        list(error["loc"]) for error in exc.errors()[:10]]}, 422)


def lookup(db, fingerprint):
    row = db.execute("SELECT tenant,role FROM credentials WHERE digest=? AND expires>unixepoch()",
                     (fingerprint,)).fetchone()
    if not row:
        raise HTTPException(401, "Invalid or expired key", headers={"WWW-Authenticate": "Bearer"})
    return row


def authenticate(auth: HTTPAuthorizationCredentials | None = Security(bearer)):
    fingerprint = digest(auth.credentials if auth else "")
    with transaction(False) as db:
        lookup(db, fingerprint)
    now = int(time.time())
    with transaction() as db:
        tenant = lookup(db, fingerprint)["tenant"]
        hits = db.execute("""
            INSERT INTO usage VALUES(?,?,1) ON CONFLICT(tenant) DO UPDATE SET
            hits=CASE WHEN minute=excluded.minute THEN hits+1 ELSE 1 END,
            minute=excluded.minute RETURNING hits
        """, (tenant, now // 60)).fetchone()[0]
        if hits > RPM:
            raise HTTPException(429, "Tenant rate limit", headers={"Retry-After": str(60-now%60)})
    return fingerprint


Key = Annotated[str, Depends(authenticate)]


@contextmanager
def scope(key, write=False):
    with transaction(write) as db:
        actor = lookup(db, key)
        if write and actor["role"] != "writer":
            raise HTTPException(403, "Writer role required")
        yield db, actor["tenant"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)


class Project(Input):
    id: str
    version: int
    created: int


class Page(BaseModel):
    items: list[Project]
    next_cursor: str | None


def fetch(db, tenant, pid):
    row = db.execute("SELECT id,name,version,created FROM projects WHERE tenant=? AND id=?",
                     (tenant, str(pid))).fetchone()
    if not row:
        raise HTTPException(404, "Project missing")
    return dict(row)


def change(db, sql, params):
    try:
        db.execute(sql, params)
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE":
            raise HTTPException(409, "Name already in use") from exc
        raise


@app.get("/live", include_in_schema=False)
def live():
    return {"live": True}


@app.get("/ready", include_in_schema=False)
def ready():
    with transaction(False) as db:
        db.execute("SELECT id FROM projects LIMIT 1")
    return {"ready": True}


@app.post("/v1/projects", status_code=201)
def create(data: Input, key: Key, idempotency_key: Annotated[str, Header(
        pattern=r"^[a-zA-Z0-9._-]{8,128}$")]) -> Project:
    with scope(key, True) as (db, tenant):
        db.execute("DELETE FROM replays WHERE rowid IN "
                   "(SELECT rowid FROM replays WHERE expires<=unixepoch() LIMIT 100)")
        token = digest(idempotency_key)
        db.execute("DELETE FROM replays WHERE tenant=? AND token=? AND expires<=unixepoch()",
                   (tenant, token))
        previous = db.execute("SELECT body,response FROM replays WHERE tenant=? AND token=?",
                              (tenant, token)).fetchone()
        body = digest(data.model_dump_json())
        if previous:
            if previous["body"] != body:
                raise HTTPException(409, "Idempotency key reused with different input")
            return Project.model_validate_json(previous["response"])
        if db.execute("SELECT count(*) >= (SELECT quota FROM tenants WHERE name=?) "
                      "FROM projects WHERE tenant=?", (tenant, tenant)).fetchone()[0]:
            raise HTTPException(409, "Project quota reached")
        pid = str(uuid.uuid4())
        change(db, "INSERT INTO projects(id,tenant,name,created) VALUES(?,?,?,unixepoch())",
               (pid, tenant, data.name))
        project = Project(**fetch(db, tenant, pid))
        audit(db, tenant, key[:16], "create", pid)
        db.execute("INSERT INTO replays VALUES(?,?,?,?,unixepoch()+86400)",
                   (tenant, token, body, project.model_dump_json()))
        return project


@app.get("/v1/projects")
def projects(key: Key, after: uuid.UUID | None = None,
             limit: Annotated[int, Query(ge=1, le=100)] = 25) -> Page:
    with scope(key) as (db, tenant):
        rows = db.execute("SELECT id,name,created,version FROM projects WHERE tenant=? "
                          "AND id>? ORDER BY id LIMIT ?", (tenant, str(after or ""), limit+1)).fetchall()
        return Page(items=[dict(r) for r in rows[:limit]],
                    next_cursor=rows[limit-1]["id"] if len(rows) > limit else None)


@app.get("/v1/projects/{pid}")
def get(pid: uuid.UUID, key: Key) -> Project:
    with scope(key) as (db, tenant):
        return Project(**fetch(db, tenant, pid))


Version = Annotated[int, Header(alias="X-Expected-Version", ge=1)]


def check(db, tenant, pid, version):
    if fetch(db, tenant, pid)["version"] != version:
        raise HTTPException(409, "Stale version")


@app.patch("/v1/projects/{pid}")
def rename(pid: uuid.UUID, data: Input, key: Key, version: Version) -> Project:
    with scope(key, True) as (db, tenant):
        check(db, tenant, pid, version)
        change(db, "UPDATE projects SET name=?,version=version+1 WHERE tenant=? AND id=?",
               (data.name, tenant, str(pid)))
        audit(db, tenant, key[:16], "rename", str(pid))
        return Project(**fetch(db, tenant, pid))


@app.delete("/v1/projects/{pid}", status_code=204)
def delete(pid: uuid.UUID, key: Key, version: Version):
    with scope(key, True) as (db, tenant):
        check(db, tenant, pid, version)
        db.execute("DELETE FROM projects WHERE tenant=? AND id=?", (tenant, str(pid)))
        audit(db, tenant, key[:16], "delete", str(pid))


@app.get("/v1/audit")
def history(key: Key, after: Annotated[int, Query(ge=0)] = 0):
    with scope(key) as (db, tenant):
        return [dict(r) for r in db.execute(
            "SELECT seq,actor,action,resource,ts FROM audit WHERE tenant=? AND seq>? "
            "ORDER BY seq LIMIT 100", (tenant, after))]
