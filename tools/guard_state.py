"""项目状态库：3 份权威 JSONL 入 Git + 本地 SQLite 可重建缓存（Neon R18/R19 裁决）。

真相源层级：
  L0 Git 文本：decisions.jsonl / failed_experiments.jsonl / open_issues.jsonl（权威、可 diff）
  L1 SQLite ：.local/project_state.db（查询缓存 + FTS5 + 纯本地运行表）
  冲突一律以 L0 为准，--rebuild 从 JSONL 一键重建。

连接规范（Neon R19 P0）：WAL + synchronous=NORMAL + busy_timeout=5000
  + foreign_keys=ON（每连接显式开）+ STRICT 表 + 写事务 BEGIN IMMEDIATE。
迁移：PRAGMA user_version + 编号脚本，单事务原子升级。
防篡改：禁删改 Trigger + prev_hash/row_sha256 哈希链。

用法：
  python tools/guard_state.py init                 # 建库/迁移到当前版本
  python tools/guard_state.py add <table> --json '{"..."}'   # 新增记录（权威表同时原子写 JSONL）
  python tools/guard_state.py supersede <id> --by <id> --json '{...}'  # 合法状态变更
  python tools/guard_state.py context-brief        # 冷启动摘要（硬上限 500 字）
  python tools/guard_state.py search <keyword>     # FTS5 精准检索
  python tools/guard_state.py export               # DB -> JSONL（原子写）
  python tools/guard_state.py rebuild              # JSONL -> DB（单向重建， destroys local db）
  python tools/guard_state.py backup [path]        # VACUUM INTO 在线热备
  python tools/guard_state.py verify               # quick_check + 哈希链校验
  python tools/guard_state.py archive --before DATE    # 冷数据导出 JSONL 归档（不删运行库行）
  python tools/guard_state.py status               # 版本/计数/一致性

零第三方依赖，Python 3.7+（需 SQLite >= 3.37 支持 STRICT）。
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(ROOT, ".local")
DB = os.path.join(LOCAL, "project_state.db")
LEDGER = os.path.join(ROOT, "docs", "ledger")
SCHEMA_VERSION = 1
BRIEF_LIMIT = 500

# 权威表（入 Git JSONL）与本地表
AUTHORITATIVE = ("decisions", "failed_experiments", "open_issues")
LOCAL_TABLES = ("session_state", "interactions", "acceptance_runs", "sealed_params")

SCHEMA = {
    "decisions": """
        decision_id TEXT PRIMARY KEY, topic TEXT NOT NULL, version INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('ACTIVE','SUPERSEDED','REVOKED')),
        summary TEXT NOT NULL, source_rid TEXT, raw_sha256 TEXT, effective_at TEXT,
        invalidated_when TEXT, superseded_by TEXT, doc_ref TEXT, last_verified_at TEXT,
        prev_hash TEXT, row_sha256 TEXT NOT NULL""",
    "failed_experiments": """
        exp_id TEXT PRIMARY KEY, topic TEXT NOT NULL, hypothesis TEXT,
        params_diff_json TEXT, failure_mode TEXT, root_cause TEXT, metrics_json TEXT,
        git_head TEXT, source_rid TEXT, created_at TEXT,
        prev_hash TEXT, row_sha256 TEXT NOT NULL""",
    "open_issues": """
        issue_id TEXT PRIMARY KEY, title TEXT NOT NULL, priority TEXT,
        status TEXT NOT NULL CHECK(status IN ('OPEN','BLOCKED','CLOSED')),
        blocker_ref TEXT, opened_rid TEXT, closed_rid TEXT, resolution TEXT,
        prev_hash TEXT, row_sha256 TEXT NOT NULL""",
    "session_state": """
        task_id TEXT PRIMARY KEY, active_stage TEXT, last_rid TEXT,
        pending_part INTEGER, resume_anchor TEXT, active_branch TEXT, updated_at TEXT""",
    "interactions": """
        rid TEXT PRIMARY KEY, session_tag TEXT, topic TEXT, gate_status TEXT,
        char_in INTEGER, char_out INTEGER, archive_path TEXT, created_at TEXT""",
    "acceptance_runs": """
        run_id TEXT PRIMARY KEY, git_head TEXT, suite_name TEXT,
        total_cases INTEGER, passed_cases INTEGER, failed_cases INTEGER,
        status TEXT, metrics_json TEXT, artifact_path TEXT, ran_at TEXT,
        prev_hash TEXT, row_sha256 TEXT NOT NULL""",
    "sealed_params": """
        param_key TEXT PRIMARY KEY, baseline_tag TEXT, expected_val TEXT,
        rule_expr TEXT, status TEXT, decision_id TEXT, manifest_sha256 TEXT""",
}
HASHED_TABLES = ("decisions", "failed_experiments", "open_issues", "acceptance_runs")


def connect(path=DB):
    """Neon R19 P0：每连接强制初始化，foreign_keys 不持久化须每次开。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=5000")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def canonical(row):
    """规范化 JSON（键排序 UTF-8）用于哈希链。"""
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# Neon R20 高危 1.1：哈希链只覆盖创建期不可变字段。
# status/superseded_by/closed_rid/resolution 属状态流转可变列，必须排除，
# 否则 supersede 改 status 后旧行哈希失配、整链断裂。
MUTABLE_COLS = {"status", "superseded_by", "closed_rid", "resolution", "row_sha256"}
# 固定哈希列集（并集，按稳定顺序）：add 时部分列缺失补 None，verify 从 DB 读全列，
# 两者必须用同一列集才能重算出相同哈希。
HASH_COLS = (
    "decision_id", "topic", "version", "summary", "source_rid", "raw_sha256",
    "effective_at", "invalidated_when", "doc_ref", "last_verified_at", "prev_hash",
    "exp_id", "hypothesis", "params_diff_json", "failure_mode", "root_cause",
    "metrics_json", "git_head", "created_at", "issue_id", "title", "priority",
    "blocker_ref", "opened_rid", "run_id", "suite_name", "total_cases",
    "passed_cases", "failed_cases", "artifact_path", "ran_at",
)


def rowhash(prev, row):
    src = dict(row)
    d = {k: src.get(k) for k in HASH_COLS}
    # RFC 8785 风格确定性序列化：键排序、无 ASCII 转义、无多余空格
    return hashlib.sha256((str(prev or "") + "|" + canonical(d)).encode("utf-8")).hexdigest()


def ledger_path(table):
    return os.path.join(LEDGER, table + ".jsonl")


def cmd_init(args):
    c = connect()
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    if ver >= SCHEMA_VERSION:
        print("[state] schema v%d already current" % ver)
    else:
        # 单事务原子升级
        c.execute("BEGIN IMMEDIATE")
        try:
            _create_schema(c)
            c.commit()
            print("[state] migrated 0 -> %d (7 tables + 2 FTS + triggers)" % SCHEMA_VERSION)
        except Exception as e:
            c.rollback()
            print("[state][ERROR] migration failed: %s" % e)
            return 1
    c.close()
    return 0


def _last_hash(c, table):
    r = c.execute("SELECT row_sha256 FROM %s ORDER BY rowid DESC LIMIT 1" % table).fetchone()
    return r[0] if r else None


def cmd_add(args):
    try:
        row = json.loads(args.json)
    except Exception as e:
        print("[state][ERROR] bad JSON: %s" % e)
        return 2
    c = connect()
    t = args.table
    if t not in SCHEMA:
        print("[state][ERROR] unknown table: %s" % t)
        return 2
    cols = [x.strip().split()[0] for x in SCHEMA[t].split(",")]
    if t in HASHED_TABLES:
        prev = _last_hash(c, t)
        row["prev_hash"] = prev
        row["row_sha256"] = rowhash(prev, row)
    missing = [k for k in cols if k not in row]
    # 允许部分字段（STRICT 下缺失列取 NULL，但 NOT NULL 列由 SQLite 报）
    keys = [k for k in cols if k in row]
    sql = "INSERT INTO %s (%s) VALUES (%s)" % (t, ",".join(keys), ",".join("?" * len(keys)))
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute(sql, [row[k] for k in keys])
        if t in ("decisions", "failed_experiments"):
            fts = "decisions_fts" if t == "decisions" else "failures_fts"
            rid = row.get("decision_id") or row.get("exp_id")
            c.execute("INSERT INTO %s(rowid,decision_id,topic,summary) VALUES (last_insert_rowid(),?,?,?)"
                      % fts, (rid, row.get("topic", ""), row.get("summary", row.get("root_cause", "")))) if t == "decisions" else \
            c.execute("INSERT INTO %s(rowid,exp_id,topic,failure_mode,root_cause) VALUES (last_insert_rowid(),?,?,?,?)"
                      % fts, (rid, row.get("topic", ""), row.get("failure_mode", ""), row.get("root_cause", "")))
        c.commit()
    except Exception as e:
        c.rollback()
        print("[state][ERROR] insert failed: %s" % e)
        return 1
    c.close()
    if t in AUTHORITATIVE:
        export_tables([t], quiet=True)
        print("[state] added %s -> JSONL authority synced" % t)
    else:
        print("[state] added local row in %s" % t)
    return 0


def cmd_supersede(args):
    try:
        patch = json.loads(args.json)
    except Exception as e:
        print("[state][ERROR] bad JSON: %s" % e)
        return 2
    c = connect()
    old = c.execute("SELECT * FROM decisions WHERE decision_id=?", (args.id,)).fetchone()
    if not old:
        print("[state][ERROR] decision not found: %s" % args.id)
        return 1
    d = dict(old)
    d["status"] = "SUPERSEDED"
    d["superseded_by"] = args.by
    d["row_sha256"] = rowhash(d["prev_hash"], d)  # 旧行重算哈希留痕
    # Neon 裁决：变更只能「插 version+1 新 ACTIVE 行 + 旧行标 SUPERSEDED」，不可只改旧行
    newrow = dict(old)
    newrow.update(patch)
    newrow["decision_id"] = args.by
    newrow["version"] = old["version"] + 1
    newrow["status"] = "ACTIVE"
    newrow["superseded_by"] = None
    newrow["effective_at"] = datetime.now().strftime("%Y-%m-%d")
    newrow["prev_hash"] = d["row_sha256"]
    newrow["row_sha256"] = rowhash(newrow["prev_hash"], newrow)
    cols = [x.strip().split()[0] for x in SCHEMA["decisions"].split(",")]
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute("UPDATE decisions SET status=?,superseded_by=?,row_sha256=? WHERE decision_id=?",
                  (d["status"], d["superseded_by"], d["row_sha256"], args.id))
        keys = [k for k in cols if k in newrow]
        c.execute("INSERT INTO decisions (%s) VALUES (%s)" % ("," .join(keys), ",".join("?" * len(keys))),
                  [newrow[k] for k in keys])
        c.execute("INSERT INTO decisions_fts(rowid,decision_id,topic,summary) VALUES (last_insert_rowid(),?,?,?)",
                  (newrow["decision_id"], newrow.get("topic", ""), newrow.get("summary", "")))
        c.commit()
    except Exception as e:
        c.rollback()
        print("[state][ERROR] supersede failed (trigger?): %s" % e)
        return 1
    c.close()
    export_tables(["decisions"], quiet=True)
    print("[state] %s -> SUPERSEDED; new ACTIVE %s (v%d)" % (args.id, args.by, newrow["version"]))
    return 0


def export_tables(tables, quiet=False):
    os.makedirs(LEDGER, exist_ok=True)
    c = connect()
    for t in tables:
        rows = [dict(r) for r in c.execute("SELECT * FROM %s ORDER BY rowid" % t).fetchall()]
        dst = ledger_path(t)
        fd, tmp = tempfile.mkstemp(dir=LEDGER, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n")
        os.replace(tmp, dst)  # 原子写，防双写分裂
        if not quiet:
            print("[state][OK] %s -> %s (%d rows, sha=%s)" %
                  (t, dst, len(rows), hashlib.sha256(open(dst, "rb").read()).hexdigest()[:8]))
    c.close()


def cmd_export(args):
    export_tables(list(AUTHORITATIVE), quiet=False)
    return 0


def _create_schema(c):
    """共用：建 7 表 + 2 FTS + 严格 Trigger（init 与 rebuild 共用，防定义漂移）。"""
    for name, cols in SCHEMA.items():
        c.execute("CREATE TABLE IF NOT EXISTS %s (%s) STRICT" % (name, cols))
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS decisions_fts USING fts5(decision_id, topic, summary, content='decisions', content_rowid='rowid')")
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS failures_fts USING fts5(exp_id, topic, failure_mode, root_cause, content='failed_experiments', content_rowid='rowid')")
    for t in ("decisions", "failed_experiments", "open_issues", "acceptance_runs"):
        c.execute("CREATE TRIGGER IF NOT EXISTS %s_no_delete BEFORE DELETE ON %s "
                  "BEGIN SELECT RAISE(ABORT, 'append-only: DELETE forbidden'); END" % (t, t))
    c.execute("""CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions
        WHEN NOT (
          OLD.status='ACTIVE' AND NEW.status='SUPERSEDED'
          AND NEW.superseded_by IS NOT NULL AND NEW.superseded_by != ''
          AND NEW.decision_id IS OLD.decision_id AND NEW.topic IS OLD.topic
          AND NEW.version IS OLD.version AND NEW.summary IS OLD.summary
          AND NEW.source_rid IS OLD.source_rid AND NEW.raw_sha256 IS OLD.raw_sha256
          AND NEW.effective_at IS OLD.effective_at AND NEW.invalidated_when IS OLD.invalidated_when
          AND NEW.doc_ref IS OLD.doc_ref AND NEW.last_verified_at IS OLD.last_verified_at
          AND NEW.prev_hash IS OLD.prev_hash AND NEW.row_sha256 IS OLD.row_sha256
        ) BEGIN SELECT RAISE(ABORT, 'append-only: UPDATE forbidden'); END""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS open_issues_no_update BEFORE UPDATE ON open_issues
        WHEN NOT (
          OLD.status IN ('OPEN','BLOCKED') AND NEW.status='CLOSED'
          AND NEW.closed_rid IS NOT NULL AND NEW.closed_rid != ''
          AND NEW.issue_id IS OLD.issue_id AND NEW.title IS OLD.title
          AND NEW.priority IS OLD.priority AND NEW.blocker_ref IS OLD.blocker_ref
          AND NEW.opened_rid IS OLD.opened_rid
          AND NEW.prev_hash IS OLD.prev_hash AND NEW.row_sha256 IS OLD.row_sha256
        ) BEGIN SELECT RAISE(ABORT, 'append-only: UPDATE forbidden'); END""")
    for t in ("failed_experiments", "acceptance_runs"):
        c.execute("CREATE TRIGGER IF NOT EXISTS %s_no_update BEFORE UPDATE ON %s "
                  "BEGIN SELECT RAISE(ABORT, 'append-only: UPDATE forbidden'); END" % (t, t))
    c.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)


def cmd_rebuild(args):
    """JSONL -> DB 单向重建。同机保留本地运行表；新机冷重建扫描 JSONL 最大 RID 防发号器回滚。"""
    # 同机重建：先备份本地运行表（权威表由 JSONL 覆盖）
    local_backup = {}
    if os.path.exists(DB):
        old = connect()
        for t in LOCAL_TABLES:
            try:
                local_backup[t] = [dict(r) for r in old.execute("SELECT * FROM %s ORDER BY rowid" % t).fetchall()]
            except Exception:
                local_backup[t] = []
        old.close()
    else:
        local_backup = {t: [] for t in LOCAL_TABLES}

    tmpdb = DB + ".rebuild"
    if os.path.exists(tmpdb):
        os.remove(tmpdb)
    c2 = connect(tmpdb)
    c2.execute("BEGIN IMMEDIATE")
    try:
        _create_schema(c2)
        for t in AUTHORITATIVE:
            p = ledger_path(t)
            if not os.path.exists(p):
                continue
            for line in open(p, encoding="utf-8"):
                r = json.loads(line)
                keys = [k for k in r]
                c2.execute("INSERT INTO %s (%s) VALUES (%s)" % (t, ",".join(keys), ",".join("?" * len(keys))),
                           [r[k] for k in keys])
        c2.execute("INSERT INTO decisions_fts(decision_id,topic,summary) SELECT decision_id,topic,summary FROM decisions")
        c2.execute("INSERT INTO failures_fts(exp_id,topic,failure_mode,root_cause) SELECT exp_id,topic,failure_mode,root_cause FROM failed_experiments")
        # 恢复本地运行表（同机零丢失）
        for t in LOCAL_TABLES:
            for r in local_backup.get(t, []):
                keys = [k for k in r]
                c2.execute("INSERT INTO %s (%s) VALUES (%s)" % (t, ",".join(keys), ",".join("?" * len(keys))),
                           [r[k] for k in keys])
        # 新机冷重建：扫描 JSONL 最大 RID，推进 session_state.last_rid 防回滚
        max_rid = 0
        for t in AUTHORITATIVE:
            p = ledger_path(t)
            if not os.path.exists(p):
                continue
            for line in open(p, encoding="utf-8"):
                r = json.loads(line)
                for key in ("source_rid", "opened_rid", "decision_id"):
                    m = re.match(r"R(\d+)", str(r.get(key, "")))
                    if m:
                        max_rid = max(max_rid, int(m.group(1)))
        if max_rid:
            cur = c2.execute("SELECT last_rid FROM session_state WHERE task_id='local'").fetchone()
            if cur:
                if int(str(cur[0]).lstrip("R") or 0) < max_rid:
                    c2.execute("UPDATE session_state SET last_rid=? WHERE task_id='local'", ("R%02d" % max_rid,))
            else:
                c2.execute("INSERT INTO session_state(task_id,last_rid,updated_at) VALUES ('local',?,datetime('now'))",
                           ("R%02d" % max_rid,))
        c2.commit()
    except Exception as e:
        c2.rollback()
        c2.close()
        print("[state][ERROR] rebuild failed: %s" % e)
        return 1
    c2.close()
    os.replace(tmpdb, DB)
    for suffix in ("-wal", "-shm"):
        p = DB + suffix
        if os.path.exists(p):
            os.remove(p)
    print("[state] rebuilt %s from JSONL authority (local tables preserved, last_rid>=R%02d)" % (DB, max_rid))
    return 0


def cmd_context_brief(args):
    c = connect()
    out = []
    # manifest_sha256 联动检查（泛化：SPEC 路径可用 SPEC_FILE 环境变量配置，默认 docs/SPEC.md）
    spec_rel = os.environ.get("SPEC_FILE", os.path.join("docs", "SPEC.md"))
    spec = os.path.join(ROOT, spec_rel)
    manifest = os.path.join(ROOT, "tools", "sealed_manifest.json")
    if os.path.exists(spec):
        out.append("[BRIEF] spec=%s" % hashlib.sha256(open(spec, "rb").read()).hexdigest()[:8])
    else:
        out.append("[BRIEF][WARN] spec missing: %s" % spec_rel)
    if os.path.exists(manifest):
        mh = hashlib.sha256(open(manifest, "rb").read()).hexdigest()[:8]
        out.append("[BRIEF] manifest=%s" % mh)
        # 与库内 sealed_params 锚定的 manifest_sha256 比对（若已登记）
        known = [r[0] for r in c.execute("SELECT DISTINCT manifest_sha256 FROM sealed_params WHERE manifest_sha256 IS NOT NULL").fetchall()]
        if known and mh not in known:
            out.append("[BRIEF][WARN] manifest changed; run seal check + review decisions")
    else:
        out.append("[BRIEF][WARN] sealed_manifest.json missing")
    n = 0
    for r in c.execute("SELECT decision_id,summary FROM decisions WHERE status='ACTIVE' ORDER BY rowid DESC"):
        line = "DEC %s %s" % (r["decision_id"], r["summary"])
        if sum(len(x) + 1 for x in out) + len(line) > BRIEF_LIMIT - 60:
            out.append("...[truncated, use search]")
            break
        out.append(line)
        n += 1
    for r in c.execute("SELECT issue_id,title,status FROM open_issues WHERE status IN ('OPEN','BLOCKED') ORDER BY rowid DESC"):
        line = "ISS %s [%s] %s" % (r["issue_id"], r["status"], r["title"])
        if sum(len(x) + 1 for x in out) + len(line) > BRIEF_LIMIT:
            out.append("...[truncated]")
            break
        out.append(line)
        n += 1
    c.close()
    text = "\n".join(out)
    print(text)
    print("[BRIEF] chars=%d limit=%d items=%d" % (len(text), BRIEF_LIMIT, n))
    return 1 if len(text) > BRIEF_LIMIT else 0


def cmd_search(args):
    c = connect()
    kw = args.keyword
    found = []
    try:
        for r in c.execute("SELECT decision_id AS id, topic, summary AS detail FROM decisions_fts WHERE decisions_fts MATCH ?", (kw,)):
            found.append(("DEC", dict(r)))
    except Exception:
        pass
    try:
        for r in c.execute("SELECT exp_id AS id, topic, root_cause AS detail FROM failures_fts WHERE failures_fts MATCH ?", (kw,)):
            found.append(("EXP", dict(r)))
    except Exception:
        pass
    # FTS5 默认 unicode61 对中文/连写英文不切词，命中 0 时用 LIKE 兜底（RID/参数名仍走 FTS）
    if not found:
        for r in c.execute("SELECT decision_id AS id, topic, summary AS detail FROM decisions "
                           "WHERE summary LIKE ? OR topic LIKE ? OR decision_id LIKE ?", ("%" + kw + "%",) * 3):
            found.append(("DEC", dict(r)))
        for r in c.execute("SELECT exp_id AS id, topic, root_cause AS detail FROM failed_experiments "
                           "WHERE root_cause LIKE ? OR topic LIKE ? OR exp_id LIKE ?", ("%" + kw + "%",) * 3):
            found.append(("EXP", dict(r)))
    print("[search] keyword=%s hits=%d" % (kw, len(found)))
    for tag, r in found:
        print("  %s %s | %s | %s" % (tag, r["id"], r.get("topic", ""), (r.get("detail") or "")[:80]))
    c.close()
    return 0


def cmd_backup(args):
    os.makedirs(LOCAL, exist_ok=True)
    dst = args.path or os.path.join(LOCAL, "project_state.backup.db")
    c = connect()
    c.execute("VACUUM INTO '%s'" % dst.replace("'", "''"))
    c.close()
    print("[state] backup -> %s" % dst)
    return 0


def cmd_verify(args):
    c = connect()
    ck = c.execute("PRAGMA quick_check").fetchone()[0]
    print("[verify] quick_check=%s" % ck)
    bad = []
    for t in HASHED_TABLES:
        # 读全部列（按 rowid ASC 固定序），重算每行哈希并校验链
        rows = [dict(r) for r in c.execute("SELECT rowid,* FROM %s ORDER BY rowid ASC" % t).fetchall()]
        prev = None
        for r in rows:
            recomputed = rowhash(r.get("prev_hash"), r)
            if recomputed != r.get("row_sha256"):
                bad.append("%s rowid=%d row_sha256 MISMATCH (tampered)" % (t, r["rowid"]))
            if r.get("prev_hash") != prev:
                bad.append("%s rowid=%d prev_hash chain break" % (t, r["rowid"]))
            prev = r.get("row_sha256")
    c.close()
    if ck != "ok" or bad:
        for b in bad:
            print("[verify][FAIL] %s" % b)
        return 1
    print("[verify][OK] integrity + hash chain consistent (row_sha256 recomputed)")
    return 0


def cmd_archive(args):
    """冷数据导出为只读 JSONL 归档，不删运行库行（避 Trigger 死锁）。"""
    if not args.before:
        print("[state][ERROR] need --before DATE (YYYY-MM-DD)")
        return 2
    os.makedirs(LEDGER, exist_ok=True)
    c = connect()
    col = "created_at" if "created_at" in SCHEMA.get(args.table, "") else "ran_at"
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM %s WHERE %s < ? ORDER BY rowid" % (args.table, col), (args.before,)).fetchall()]
    c.close()
    dst = os.path.join(LEDGER, "%s_archive_before_%s.jsonl" % (args.table, args.before))
    with open(dst, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n")
    print("[state] archived %d rows -> %s (running rows untouched)" % (len(rows), dst))
    return 0


def cmd_status(args):
    c = connect()
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    print("[state] db=%s schema_version=%d" % (DB, ver))
    for t in SCHEMA:
        n = c.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        print("  %-20s %d rows" % (t, n))
    for t in AUTHORITATIVE:
        p = ledger_path(t)
        print("  ledger %-14s %s" % (t, "exists sha=%s" % hashlib.sha256(open(p, "rb").read()).hexdigest()[:8] if os.path.exists(p) else "MISSING"))
    c.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init")
    p = sub.add_parser("add")
    p.add_argument("table")
    p.add_argument("--json", required=True)
    p = sub.add_parser("supersede")
    p.add_argument("id")
    p.add_argument("--by", required=True)
    p.add_argument("--json", default="{}")
    sub.add_parser("context-brief")
    p = sub.add_parser("search")
    p.add_argument("keyword")
    sub.add_parser("export")
    sub.add_parser("rebuild")
    p = sub.add_parser("backup")
    p.add_argument("path", nargs="?")
    sub.add_parser("verify")
    p = sub.add_parser("archive")
    p.add_argument("table")
    p.add_argument("--before", required=True)
    sub.add_parser("status")
    args = ap.parse_args()
    dispatch = {"init": cmd_init, "add": cmd_add, "supersede": cmd_supersede,
                "context-brief": cmd_context_brief, "search": cmd_search,
                "export": cmd_export, "rebuild": cmd_rebuild, "backup": cmd_backup,
                "verify": cmd_verify, "archive": cmd_archive, "status": cmd_status}
    return dispatch.get(args.cmd, lambda a: (ap.print_help(), 2)[1])(args)


if __name__ == "__main__":
    sys.exit(main())
