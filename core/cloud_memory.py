"""Explicit, scoped synchronization of reviewed memories with AISoulKeeper."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import time
from uuid import uuid4

from core.aisoulkeeper import AISoulKeeper, CloudMemoryError, CloudCommandRejected
from core.memory_gateway import MemoryConflict, MemoryGateway, RECALLABLE_CREDIBILITY


CHECK_INTERVAL = 900
LEASE_SECONDS = 150
logger = logging.getLogger(__name__)


class CloudAccessDenied(Exception):
    pass


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Scope:
    category: str
    project_id: str | None = None

    def __post_init__(self):
        if not ((self.category == "user" and self.project_id is None)
                or (self.category == "project" and self.project_id)):
            raise ValueError("项目记忆需要对应项目，用户偏好不能绑定项目。")

    @property
    def tag(self):
        return _digest("personalAgent/v1", self.category, self.project_id)[:24]

    @property
    def prefix(self):
        return f"PersonalAgent v1 {self.tag} "

    def ref(self, key):
        return _digest(self.tag, key)[:32]


def _document(row):
    return {key: row[key] for key in ("memory_key", "title", "content")}


def _wire(doc):
    # A one-line payload keeps CLI headings and recommendation blocks out of local memory.
    # The provider also interprets '...' in --old as a wildcard when literal matching fails.
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).replace("...", r"\u002e\u002e\u002e")


def _hash(doc):
    return _digest(_wire(doc)) if doc else None


def _eligible(row):
    return (row["status"] == "active" and row["guard_spec"] is None
            and row["credibility"] in RECALLABLE_CREDIBILITY)


def _check_document(doc):
    limits = {"memory_key": 200, "title": 200, "content": 20000}
    if (not isinstance(doc, dict) or doc.keys() != limits.keys()
            or any(not isinstance(v, str) or not v or len(v) > limits[k] or v.strip() != v
                   or "\x00" in v or re.search(r"[\ud800-\udfff]", v) for k, v in doc.items())):
        raise CloudMemoryError("记忆格式或长度不符合要求，已保留原记录。")


def _unique_fields(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def _read(cloud, scope, ref):
    name = scope.prefix + ref
    reply = cloud.command("read_concept", name).replace("\r\n", "\n")
    header, sep, body = reply.partition("\n" + "-" * 60 + "\n")
    if not sep or not re.fullmatch(r"CONCEPT: " + re.escape(name) + r" \(ID: \d+, PLAIN\)", header.split("\n")[0]):
        raise CloudMemoryError("云端节点名称、类型或格式不匹配。")
    raw, footer, recommendations = body.rstrip("\n").partition("\n" + "-" * 60 + "\n")
    if len(raw) > 130000 or "\n" in raw or (footer and not recommendations.startswith("[ YOU MAY ALSO NEED ]")):
        raise CloudMemoryError("无法确认云端正文边界，已停止同步。")
    try:
        doc = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise CloudMemoryError("云端正文不是有效的 PersonalAgent 记忆。") from None
    _check_document(doc)
    if scope.ref(doc["memory_key"]) != ref:
        raise CloudMemoryError("云端主题键与节点不匹配。")
    return doc, raw


def _catalog(cloud, scope):
    reply = cloud.command("list_concepts").strip()
    if reply == "(no concepts)":
        return []
    # An unexpected listing must never be interpreted as permission to create a replacement.
    refs = []
    for line in reply.split("\n"):
        match = re.fullmatch(r"\[\d+\] (.+?) \((?:plain|guard, (?:PASS|BLOCKED)|(?:logic|sensor), (?:ON|OFF))\)(?:  \[.*\])?", line.rstrip("\r"))
        if not match:
            raise CloudMemoryError("无法确认云端目录格式。")
        name = match[1]
        if name.startswith(scope.prefix):
            ref = name[len(scope.prefix):]
            if not re.fullmatch("[a-f0-9]{32}", ref) or ref in refs:
                raise CloudMemoryError("云端同步节点名称异常或重复。")
            refs.append(ref)
    return refs


class CloudSync:
    """Keep credentials and network I/O on the host. SQLite holds only grants, links and hashes."""

    def __init__(self, local: MemoryGateway, cloud: AISoulKeeper, *, clock=time.time):
        self.local = local
        self.cloud = cloud
        self.account = cloud.account
        self.clock = clock

    def _scope_row(self, db, scope):
        if scope.project_id and not db.execute("SELECT 1 FROM projects WHERE id=?", (scope.project_id,)).fetchone():
            raise KeyError("Project not found")
        return db.execute("SELECT * FROM cloud_memory_scopes WHERE account=? AND scope=?",
                          (self.account, scope.tag)).fetchone()

    def status(self, scope):
        with self.local.connection() as db:
            row = self._scope_row(db, scope)
            records = db.execute(
                """SELECT l.memory_key, l.remote_ref, l.state, l.synced_at, l.next_check, l.retries, l.baseline,
                          m.status, m.guard_spec, m.credibility, m.title, m.content
                   FROM cloud_memory_links l LEFT JOIN memories m
                     ON m.category=? AND m.project_id IS ? AND m.memory_key=l.memory_key AND m.status='active'
                   WHERE l.account=? AND l.scope=? ORDER BY l.memory_key""",
                (scope.category, scope.project_id, self.account, scope.tag))
            links = []
            for record in records:
                item = {k: record[k] for k in ("memory_key", "remote_ref", "state", "synced_at", "next_check", "retries")}
                if not _eligible(record):
                    item["state"] = "ineligible"
                elif item["state"] == "synced" and _hash(_document(record)) != record["baseline"]:
                    item["state"] = "local_changed"
                links.append(item)
            return {"mode": row["mode"] if row else "off", "revision": row["revision"] if row else None,
                    "links": links}

    def configure(self, scope, mode, revision):
        if mode not in ("off", "manual", "auto"):
            raise ValueError("无效的同步模式。")
        with self.local.connection(write=True) as db:
            row = self._scope_row(db, scope)
            if revision != (row["revision"] if row else None):
                raise MemoryConflict("云端授权已变更，请刷新。")
            db.execute(
                """INSERT INTO cloud_memory_scopes(account,scope,category,project_id,mode,revision)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(account,scope) DO UPDATE SET
                   mode=excluded.mode, revision=excluded.revision""",
                (self.account, scope.tag, scope.category, scope.project_id, mode, uuid4().hex))
        return self.status(scope)

    @contextmanager
    def _claim(self, scope, *, automatic=False):
        token = uuid4().hex
        with self.local.connection(write=True) as db:
            row = self._scope_row(db, scope)
            if not row or row["mode"] == "off" or (automatic and row["mode"] != "auto"):
                raise CloudAccessDenied("未授权此范围的云端同步。")
            if row["lease"] and row["lease_until"] > self.clock():
                raise MemoryConflict("此范围正在同步，请稍后再试。")
            db.execute("UPDATE cloud_memory_scopes SET lease=?, lease_until=? WHERE account=? AND scope=?",
                       (token, self.clock() + LEASE_SECONDS, self.account, scope.tag))
        try:
            yield token, row["revision"]
        finally:
            with self.local.connection(write=True) as db:
                db.execute("""UPDATE cloud_memory_scopes SET lease=NULL,lease_until=NULL
                              WHERE account=? AND scope=? AND lease=?""", (self.account, scope.tag, token))

    def _check(self, db, scope, claim):
        row = self._scope_row(db, scope)
        if not row or (row["lease"], row["revision"]) != claim or row["lease_until"] <= self.clock():
            raise MemoryConflict("同步期间授权或执行状态变化，请重新核对。")

    def catalog(self, scope):
        with self._claim(scope) as claim:
            refs = _catalog(self.cloud, scope)
            with self.local.connection() as db:
                self._check(db, scope, claim)
            return refs

    def unlink(self, scope, remote_ref):
        with self._claim(scope) as claim:
            with self.local.connection(write=True) as db:
                self._check(db, scope, claim)
                db.execute("DELETE FROM cloud_memory_links WHERE account=? AND scope=? AND remote_ref=?",
                           (self.account, scope.tag, remote_ref))

    def _current(self, db, scope, key):
        row = db.execute("""SELECT * FROM memories WHERE category=? AND project_id IS ?
                            AND memory_key=? AND status='active'""", (scope.category, scope.project_id, key)).fetchone()
        if not row:
            return None
        local = self.local._row(row)
        if not _eligible(local):
            raise CloudAccessDenied("守卫规则、待验证或停用的记忆不能同步。")
        _check_document(_document(local))
        return local

    def _link(self, db, scope, ref):
        return db.execute("SELECT * FROM cloud_memory_links WHERE account=? AND scope=? AND remote_ref=?",
                          (self.account, scope.tag, ref)).fetchone()

    def _compare(self, scope, claim, *, memory_id=None, remote_ref=None, paired=False):
        if bool(memory_id) == bool(remote_ref):
            raise ValueError("请指定一条本地记忆或一个云端节点。")
        if memory_id:
            local = self.local.get(memory_id)
            if local["status"] != "active":
                raise MemoryConflict("本地版本已变化，请刷新。")
            if (local["category"], local["project_id"]) != (scope.category, scope.project_id) or not _eligible(local):
                raise CloudAccessDenied("只能同步本范围内已确认的活动记忆，守卫规则仅保存在本地。")
            _check_document(_document(local))
            ref = scope.ref(local["memory_key"])
        else:
            if not re.fullmatch("[a-f0-9]{32}", remote_ref):
                raise ValueError("云端节点标识无效。")
            ref = remote_ref

        remote, raw = None, None
        if paired:
            # Routine checks need only the linked document, not an account-wide list per item.
            try:
                remote, raw = _read(self.cloud, scope, ref)
            except CloudCommandRejected:
                # A rejected command alone does not prove that a remote copy was deleted.
                with self.local.connection() as db:
                    self._check(db, scope, claim)
                if ref in _catalog(self.cloud, scope):
                    raise
        elif ref in _catalog(self.cloud, scope):
            with self.local.connection() as db:
                self._check(db, scope, claim)
            remote, raw = _read(self.cloud, scope, ref)
        elif not memory_id:
            raise MemoryConflict("云端节点已不存在，请刷新目录。")
        key = local["memory_key"] if memory_id else remote["memory_key"]
        with self.local.connection() as db:
            self._check(db, scope, claim)
            local = self._current(db, scope, key)
            if memory_id and (not local or local["id"] != memory_id):
                raise MemoryConflict("本地版本已变化，请刷新。")
            link = self._link(db, scope, ref)
            baseline = link["baseline"] if link else None
            last_version = db.execute(
                """SELECT max(version) FROM memories WHERE category=? AND project_id IS ? AND memory_key=?""",
                (scope.category, scope.project_id, key)).fetchone()[0]

        here = _document(local) if local else None
        if not here:
            state = "archived" if last_version else "cloud_only"
        elif not remote:
            state = "missing" if link else "local_only"
        elif here == remote:
            state = "equal"
        elif _hash(here) == baseline:
            state = "cloud_changed"
        elif _hash(remote) == baseline:
            state = "local_changed"
        else:
            state = "conflict"
        preview = {
            "remote_ref": ref, "state": state, "local": here, "remote": remote,
            "local_version": local["version"] if local else None,
            "snapshot": _digest(claim[1], ref, local and local["id"], last_version, raw, baseline),
        }
        return preview, raw, local, last_version

    def preview(self, scope, **target):
        with self._claim(scope) as claim:
            return self._compare(scope, claim, **target)[0]

    def _save(self, db, scope, ref, doc):
        now = self.clock()
        db.execute(
            """INSERT INTO cloud_memory_links(account,scope,memory_key,remote_ref,baseline,synced_at,state,next_check)
               VALUES(?,?,?,?,?,?,'synced',?) ON CONFLICT(account,scope,memory_key) DO UPDATE SET
               baseline=excluded.baseline,synced_at=excluded.synced_at,state='synced',retries=0,next_check=excluded.next_check""",
            (self.account, scope.tag, doc["memory_key"], ref, _hash(doc), now, now + CHECK_INTERVAL))

    def _apply(self, scope, claim, compared, decision):
        preview, raw, local, last_version = compared
        ref, here, remote = preview["remote_ref"], preview["local"], preview["remote"]
        key = (here or remote)["memory_key"]
        if (decision == "push" and not here) or (decision == "pull" and not remote):
            raise MemoryConflict("所选版本已不存在。")
        if decision == "link" and here != remote:
            raise MemoryConflict("两侧不同，需明确选择保留的版本。")

        def validate_local(db):
            self._check(db, scope, claim)
            current = self._current(db, scope, key)
            if (current and current["id"]) != (local and local["id"]):
                raise MemoryConflict("本地版本已变化，请重新核对两侧内容。")
            if current is None:
                latest = db.execute(
                    """SELECT max(version) FROM memories WHERE category=? AND project_id IS ? AND memory_key=?""",
                    (scope.category, scope.project_id, key)).fetchone()[0]
                if latest != last_version:
                    raise MemoryConflict("本地历史已变化，请重新预览。")

        if decision == "push" and here != remote:
            with self.local.connection() as db:
                validate_local(db)
            name = scope.prefix + ref
            if remote:
                if "..." in raw:
                    raise MemoryConflict("云端原文含更新通配符，请先在云端将连续三点改为省略号后重新预览。")
                self.cloud.command("update", name, "content", "--old", raw, "--new", _wire(here))
            else:
                self.cloud.command("create_concept", name, "--content", _wire(here))
            with self.local.connection() as db:
                self._check(db, scope, claim)
            verified, _ = _read(self.cloud, scope, ref)
            if verified != here:
                raise MemoryConflict("云端写入后校验不一致，请重新预览。")

        with self.local.connection(write=True) as db:
            validate_local(db)
            if decision == "pull" and here != remote:
                local = self.local.import_reviewed(db, scope.category, scope.project_id, local, remote, ref)
            self._save(db, scope, ref, _document(local))
            return {"state": "synced", "memory_id": local["id"], "version": local["version"]}

    def apply(self, scope, snapshot, decision, **target):
        if decision not in ("link", "push", "pull"):
            raise ValueError("请明确选择同步方向。")
        with self._claim(scope) as claim:
            compared = self._compare(scope, claim, **target)
            if snapshot != compared[0]["snapshot"]:
                raise MemoryConflict("预览后记忆或授权已变化，请重新预览。")
            return self._apply(scope, claim, compared, decision)

    def check_due(self):
        """Check one previously paired entry. Automatic imports and remote deletions are forbidden."""
        with self.local.connection() as db:
            row = db.execute(
                """SELECT s.project_id, s.category, l.remote_ref, m.id FROM cloud_memory_links l
                   JOIN cloud_memory_scopes s USING(account, scope)
                   JOIN memories m ON m.category=s.category AND m.project_id IS s.project_id
                       AND m.memory_key=l.memory_key AND m.status='active' AND m.guard_spec IS NULL
                       AND m.credibility IN ('confirmed_fact','current_design')
                   WHERE s.account=? AND s.mode='auto' AND l.next_check<=?
                       AND (s.lease IS NULL OR s.lease_until<=?) ORDER BY l.next_check LIMIT 1""",
                (self.account, self.clock(), self.clock())).fetchone()
        if not row:
            return False
        scope = Scope(row["category"], row["project_id"])
        ref = row["remote_ref"]
        with self._claim(scope, automatic=True) as claim:
            with self.local.connection() as db:
                link = self._link(db, scope, ref)
                if not link or link["next_check"] > self.clock():
                    return False
            retries = 0
            try:
                compared = self._compare(scope, claim, memory_id=row["id"], paired=True)
                state = compared[0]["state"]
                if state in ("equal", "local_changed"):
                    self._apply(scope, claim, compared, "link" if state == "equal" else "push")
                    return True
            except CloudMemoryError:
                retries = min(8, link["retries"] + 1)
                state = "retry"
            except (MemoryConflict, CloudAccessDenied, KeyError):
                state = "conflict"
            delay = min(3600, 60 * 2 ** (retries - 1)) if retries else CHECK_INTERVAL
            with self.local.connection(write=True) as db:
                self._check(db, scope, claim)
                db.execute("""UPDATE cloud_memory_links SET state=?,retries=?,next_check=?
                              WHERE account=? AND scope=? AND remote_ref=?""",
                           (state, retries, self.clock() + delay, self.account, scope.tag, ref))
        return True

    async def run(self, stop: asyncio.Event):
        while not stop.is_set():
            delay = 15
            try:
                if await asyncio.to_thread(self.check_due):
                    delay = 2
            except (MemoryConflict, CloudAccessDenied):
                pass
            except Exception as exc:
                # An optional provider must not take down the shared worker TaskGroup.
                # Exception text can contain request or response bodies.
                logger.warning("Cloud memory check deferred (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass
