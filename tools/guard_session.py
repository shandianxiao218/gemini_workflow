"""Neon 会话决策器（Neon R41 裁决落地）：默认复用，异常才换，脚本化防频繁新建。

用法：
    python tools/guard_session.py init --name <space_name>       # 初始化本地状态（从零开始）
    python tools/guard_session.py probe --id <space_id>          # 探活：claimTaskSpace 是否成功（外部传入结果）
    python tools/guard_session.py decide --state <json> --rid <rid> --name <name>
    python tools/guard_session.py lock --rid <rid> --sid <space_id>   # 发问前置事务锁
    python tools/guard_session.py unlock --result ok|fail              # 强制排空后结算
    python tools/guard_session.py status                              # 打印当前状态

状态文件：tools/session_state.json（本地运行态，非入库权威数据）。
判定：REUSE / NEW / WAIT（含节流阀、半成品防护、健康度）。
"""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, "tools", "session_state.json")

MAX_TURNS = 15
MAX_CHARS = 45000
MAX_TTL_SEC = 4 * 3600
HARD_TIMEOUT_SEC = 180
NEW_COOLDOWN_SEC = 180
MAX_NEW_PER_HOUR = 3
SOFT_TURN_WARN = 12
IDLE_SILENCE_SEC = 20

HEALTHY, DEGRADED, BROKEN = "HEALTHY", "DEGRADED", "BROKEN"


def load():
    if not os.path.exists(STATE):
        return {}
    with open(STATE, encoding="utf-8") as f:
        return json.load(f)


def save(s):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)
        f.write("\n")


def default_state():
    return {
        "space_id": None, "owner": None, "is_finished": False,
        "in_flight": False, "sent_at": 0, "rid": None,
        "turns": 0, "total_chars": 0, "created_at": 0,
        "health": HEALTHY,
        "err": {"thinking": 0, "immediate_answer": 0, "claim_fail": 0, "rpc": 0, "truncation": 0},
        "last_new_ts": 0, "new_timestamps_1h": [],
        "last_action": None, "last_reason": None,
    }


def decide(s, req, now, claim_ok=True):
    """Neon R41 伪代码的完整实现。返回 (ACTION, reason, meta)。"""
    # 1. 半成品防护门禁
    if s.get("in_flight"):
        if now - s.get("sent_at", 0) < HARD_TIMEOUT_SEC:
            return "WAIT", "IN_FLIGHT_DRAINING", {"poll_space_id": s.get("space_id")}
        return "WAIT", "IN_FLIGHT_TIMEOUT_SETTLE_REQUIRED", {"space_id": s.get("space_id")}

    # 2. 复用/新开触发因
    why = None
    if not s.get("space_id"):
        why = "NO_ACTIVE_SPACE"
    elif s.get("is_finished"):
        why = "SPACE_FINISHED"
    elif s.get("health") == BROKEN:
        why = "HEALTH_BROKEN"
    elif (s.get("turns", 0) >= MAX_TURNS or s.get("total_chars", 0) >= MAX_CHARS
          or (now - s.get("created_at", 0)) >= MAX_TTL_SEC):
        why = "REUSE_LIMIT_EXCEEDED"
    elif not claim_ok:
        why = "CLAIM_FAILED"

    if why is None:
        return "REUSE", "HEALTHY_AND_WITHIN_LIMIT", {"space_id": s.get("space_id")}

    # 3. 节流阀
    recent = [t for t in s.get("new_timestamps_1h", []) if now - t < 3600]
    if now - s.get("last_new_ts", 0) < NEW_COOLDOWN_SEC:
        return "WAIT", "NEW_COOLDOWN_ACTIVE", {"retry_after": int(NEW_COOLDOWN_SEC - (now - s.get("last_new_ts", 0)))}
    if len(recent) >= MAX_NEW_PER_HOUR:
        return "WAIT", "NEW_HOURLY_QUOTA_EXCEEDED", {"retry_after": int(3600 - (now - min(recent)))}

    # 4. 命名所有权冲突：同名属用户则加后缀
    name = req.get("name", "neon-session")
    if req.get("name_user_owned"):
        name = "%s_%s_%d" % (req.get("name", "neon-session"), req.get("rid", "r"), int(now))
    return "NEW", why, {"space_name": name}


def health_update(s, signal, now):
    """健康度更新：连续正常 1 轮清零；按 R41 阈值判 BROKEN。"""
    err = s.setdefault("err", {})
    thresholds = {"thinking": 2, "immediate_answer": 2, "claim_fail": 1, "rpc": 3, "truncation": 2}
    if signal == "ok":
        for k in err:
            err[k] = 0
        s["health"] = HEALTHY
        return
    if signal == "claim_fail":
        err["claim_fail"] += 1
    elif signal in thresholds:
        err[signal] += 1
    if any(err.get(k, 0) >= n for k, n in thresholds.items()):
        s["health"] = BROKEN
    elif any(err.get(k, 0) > 0 for k in thresholds):
        s["health"] = DEGRADED


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init")
    p = sub.add_parser("decide")
    p.add_argument("--state", default=None, help="状态 JSON（缺省用本地 session_state.json）")
    p.add_argument("--rid", default="R00")
    p.add_argument("--name", default="neon-session")
    p.add_argument("--name-user-owned", action="store_true")
    p.add_argument("--claim-fail", action="store_true", help="claimTaskSpace 探活失败")
    p.add_argument("--now", type=int, default=None)
    p = sub.add_parser("lock")
    p.add_argument("--rid", required=True)
    p.add_argument("--sid", required=True)
    p = sub.add_parser("unlock")
    p.add_argument("--result", choices=["ok", "fail"], default="ok")
    p.add_argument("--chars", type=int, default=0, help="本轮累计字符增量")
    p = sub.add_parser("signal")
    p.add_argument("name", choices=["ok", "thinking", "immediate_answer", "claim_fail", "rpc", "truncation"])
    sub.add_parser("status")

    a = ap.parse_args()
    now = int(time.time())

    if a.cmd == "init":
        save(default_state())
        print("[session] initialized:", STATE)
        return 0
    if a.cmd == "decide":
        s = json.loads(a.state) if a.state else load()
        if not s:
            s = default_state()
        action, reason, meta = decide(s, {"name": a.name, "rid": a.rid, "name_user_owned": a.name_user_owned},
                                       a.now if a.now else now, claim_ok=not a.claim_fail)
        s["last_action"], s["last_reason"] = action, reason
        # NEW 决策须记入节流阀时间窗，否则冷却/配额形同虚设（R41 核心防卡死机制）
        if action == "NEW" and not a.state:
            ts = a.now if a.now else now
            s["last_new_ts"] = ts
            s.setdefault("new_timestamps_1h", []).append(ts)
            s["new_timestamps_1h"] = [t for t in s["new_timestamps_1h"] if ts - t < 3600]
        if not a.state:
            save(s)
        print(json.dumps({"action": action, "reason": reason, "meta": meta}, ensure_ascii=False))
        return 0
    if a.cmd == "lock":
        s = load() or default_state()
        s["in_flight"] = True
        s["sent_at"] = now
        s["rid"] = a.rid
        s["space_id"] = a.sid
        save(s)
        print("[session] locked rid=%s sid=%s in_flight=true" % (a.rid, a.sid))
        return 0
    if a.cmd == "unlock":
        s = load() or default_state()
        s["in_flight"] = False
        s["turns"] = s.get("turns", 0) + 1
        s["total_chars"] = s.get("total_chars", 0) + a.chars
        health_update(s, a.result, now)
        save(s)
        print("[session] unlocked result=%s turns=%d health=%s" % (a.result, s["turns"], s["health"]))
        return 0
    if a.cmd == "signal":
        s = load() or default_state()
        health_update(s, a.name, now)
        save(s)
        print("[session] signal=%s health=%s err=%s" % (a.name, s["health"], json.dumps(s["err"], ensure_ascii=False)))
        return 0
    if a.cmd == "status":
        s = load() or default_state()
        print(json.dumps(s, indent=2, ensure_ascii=False))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
