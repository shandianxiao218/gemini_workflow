"""发问门禁 pack_msg + 输出侧截断探测 + 分轮拼装锚点校验。

Neon 2026-11-29 裁决实现：
- 发问双阈值：1200 软警 / 1600 硬拦；裸短句硬拦；续写三要素硬拦
- 标记协议：[[NEON_START|RID=|PART=]] / [[RESUME_FROM|]] / [[PART_END|]] / [[NEON_END|]]
- 截断四级判定 L1~L4；锚点归一化 + 相似度 >= 0.85；拼装 >=6 字符重叠裁剪

用法：
    python tools/guard_gate.py pack <msg.txt> [--rid R01] [--part 1]     # 打包发问（加协议尾缀）
    python tools/guard_gate.py detect <answer.txt> --rid R01 --part 1    # 截断判定 + 抽正文/锚点
    python tools/guard_gate.py resume <answer.txt> --rid R01 --part 1 --topic T --range S
    python tools/guard_gate.py assemble <p1.txt> <p2.txt> ...            # 拼装 + 锚点校验
    python tools/guard_gate.py slice --outline <path>                    # 骨架（函数头/标题+行号）
    python tools/guard_gate.py slice <path> 120:155                      # 原样行切片（证据块）
    python tools/guard_gate.py slice <path> --tail N / --grep PATTERN    # 日志过滤后切片

零第三方依赖，Python 3.6+。
"""
import argparse
import json
import os
import re
import sys
from difflib import SequenceMatcher

# Neon R34 三档阈值矩阵（R31 双场景冒烟通过：冷启动 TTFT 416ms / 4轮续聊 10ms，均无卡死）
# 长度口径：正文 + 协议尾缀，按归一化后 QLEN 校验（见下方 q_len），防贴边击穿硬拦。
THRESHOLDS = {
    "dense": (1400, 1650),   # 高密：代码块/表格/日志/JSON，物理红线 1800 严禁突破
    "mixed": (1600, 2200),   # 混合：路径/参数/多级列表/零星行内代码；分类歧义默认落此档
    "text":  (2200, 3500),   # 纯文本：连续自然语言，零代码块/表格/日志堆砌
}
# 长度口径（R34 二选一）：按归一化后 QLEN 校验。DOM 把每个 \n 变空行（+1 字符），
# 故 QLEN = raw 总长 + 换行数；冒烟实测 raw3429→QLEN3436(+7) 与此一致。
def q_len(s):
    return len(s) + s.count("\n")

SOFT, HARD = THRESHOLDS["dense"]  # 兼容旧引用


def input_kind(body):
    """Fail-Closed 密度分类（Neon R34）：命中高密特征→dense，歧义→mixed，纯净→text。"""
    if (re.search(r"```", body) or re.search(r"^\s*\|", body, re.M) or
            "[[EVIDENCE_BEGIN" in body or re.search(r"(?m)^\s*(?:Traceback|Error:|\{[\"']\w+[\"']\s*:)", body)):
        return "dense"
    # 混合特征：行内代码、路径、参数指标、密集符号
    if (re.search(r"`[^`]+`", body) or re.search(r"\b\w+[/\\]\w+", body) or
            re.search(r"\d+\.\d+", body) or len(re.findall(r"[\[\]{}<>]", body)) >= 6):
        return "mixed"
    return "text"
MIN_ANCHOR = 20
MAX_ANCHOR = 30
SIM_THRESHOLD = 0.85
OVERLAP_MIN = 6

START_RE = re.compile(r"^\[\[NEON_START\|RID=([A-Za-z0-9_-]{2,16})\|PART=(\d+)\]\]$", re.M)
RESUME_RE = re.compile(r"^\[\[RESUME_FROM\|(.{5,120})\]\]$", re.M)
PART_END_RE = re.compile(r"^\[\[PART_END\|RID=([A-Za-z0-9_-]{2,16})\|PART=(\d+)\]\]$", re.M)
NEON_END_RE = re.compile(r"^\[\[NEON_END\|RID=([A-Za-z0-9_-]{2,16})\|PART=(\d+)\]\]$", re.M)
BARE_RE = re.compile(r"^\s*(继续|没看懂|再讲一遍|展开|详细点)\s*$")
RESUME_KW = ("续写", "截断", "接着写", "从.*处继续")
MD_LATEX = re.compile(r"[`*_$\\]")


def norm_text(s):
    """归一化：去空白 + Markdown/LaTeX 修饰符，保留中文/字母/数字/基础算符。"""
    return "".join(ch for ch in s if not ch.isspace() and not MD_LATEX.match(ch))


def strip_fence(s):
    """返回 (lines_without_fence, had_unclosed_fence, unclosed_lang)。
    顶格 ``` 或 ~~~ 翻转 in_fence；记录未闭合围栏的语言标识供 L3 续写提示。"""
    out, in_fence, lang = [], False, ""
    for line in s.splitlines():
        if line.startswith("```") or line.startswith("~~~"):
            if not in_fence:
                in_fence = True
                lang = line.lstrip("`~").strip()
            else:
                in_fence = False
                lang = ""
            continue
        if not in_fence:
            out.append(line)
    return out, in_fence, lang


def tail_anchor(text, n=MAX_ANCHOR):
    """取末尾 20~30 个非空字符作为锚点。"""
    nonempty = [c for c in text if not c.isspace()]
    return "".join(nonempty[-n:])


def is_partial_marker(last, total_len):
    """L2 残缺结束标记判定。Neon 审查：单 '[' 不得误伤 Markdown 链接/数组。
    规则：前缀必须以 '[[' 开头且长度>=2；单 '[' 仅在字数落 2700~3300 敏感区才认。
    """
    if last.endswith("]]"):
        return False
    if "[[NEON_EN" in last or "[[PART_END" in last:
        return True
    if last.startswith("[["):
        if any(last == p[:len(last)] for p in ("[[NEON_END|", "[[PART_END|")):
            return True
    if last == "[" and 2700 <= total_len <= 3300:
        return True
    return False


# ---------------- pack ----------------
# Neon R25：协议尾缀分档。首轮完整建立约束，后续轮仅单行最小字段集（省约 160 字）。
TEMPLATE_A = """【输出协议（严格执行）】
1. 回答第1行必须顶格输出：[[NEON_START|RID={rid}|PART={part}]]
2. 若能在本轮完整答完，末行顶格输出：[[NEON_END|RID={rid}|PART={part}]]
3. 若篇幅较长，请主动控制在 1800~2400 字内于自然段落处收口，末行顶格输出：[[PART_END|RID={rid}|PART={part}]]
4. 标记均独占一行、不加反引号或粗体；正文若提及标记字面量请写为 \\[[...]]。
"""
TEMPLATE_A_BRIEF = "【协议｜顶格独占行】[[NEON_START|RID={rid}|PART={part}]] … [[NEON_END|RID={rid}|PART={part}]]／超长2400字收口 [[PART_END|RID={rid}|PART={part}]]。"


def cmd_pack(args):
    with open(args.file, encoding="utf-8") as f:
        body = f.read().rstrip("\n")
    # Neon R25：字数按整条消息（含协议模板）统计，服务端输入瓶颈针对总长度
    if args.no_protocol:
        suffix = ""
    elif args.part <= 1:
        suffix = TEMPLATE_A.format(rid=args.rid, part=args.part)
    else:
        suffix = TEMPLATE_A_BRIEF.format(rid=args.rid, part=args.part)
    packed_initial = body + ("\n\n" + suffix if suffix else "")
    total = len(packed_initial)
    qlen = q_len(packed_initial)  # R34 口径：归一化后 QLEN（DOM \n→空行）
    kind = input_kind(body)
    soft, hard = THRESHOLDS[kind]
    verdict, reasons = "PASS", []
    if qlen > hard:
        verdict = "BLOCK"
        reasons.append("QLEN %d(raw %d) > %s 硬拦 %d" % (qlen, total, kind, hard))
    elif qlen > soft:
        verdict = "WARN"
        reasons.append("QLEN %d(raw %d) 落在 %s 软警区(%d)" % (qlen, total, kind, soft))
        if kind == "text":
            reasons.append("软警护栏: 写软警标签+强制分段收口协议+异常一次即熔断回退2200")
    reasons.insert(0, "输入类型=%s(raw%d/QLEN%d)" % (kind, total, qlen))
    if BARE_RE.match(body):
        verdict = "BLOCK"
        reasons.append("裸短句命中拦截正则")
    # Neon R25：三要素仅显式续写任务触发，普通讨论提及"续写"不再误拦
    is_resume = args.resume or body.startswith("【续写任务")
    if is_resume:
        need = {
            "锚点": bool(re.search(r"\[\[RESUME_AT\||锚点|截断处|从.*处续写", body)),
            "字数上限": bool(re.search(r"1800\s*~\s*2400|1800\s*-\s*2400", body)),
            "模式钉准": bool(re.search(r"Neon\s*中|深度适中", body)),
        }
        missing = [k for k, v in need.items() if not v]
        if missing:
            verdict = "BLOCK"
            reasons.append("续写三要素缺失: %s" % ",".join(missing))
    # 泛化：材料引用检测可按项目配置（环境变量 MATERIAL_REF_PATTERN），
    # 默认识别通用的"编号引用/文件引用"写法，不绑定任何项目专属文件名。
    ref_pattern = os.environ.get("MATERIAL_REF_PATTERN", r"docs/|SPEC\.md|见第[\d.]+节|§\d+|ref[:：]")
    if total > 800 and not re.search(ref_pattern, body, re.I):
        if verdict == "PASS":
            verdict = "WARN"
        reasons.append("超过 800 字但未检测到材料引用标记（可用 MATERIAL_REF_PATTERN 配置）")
    packed = packed_initial
    print("[pack] verdict=%s  total_chars=%d  body_chars=%d  reasons=%s" %
          (verdict, total, len(body), "; ".join(reasons) or "none"))
    print("[pack] packed_with_protocol=%d chars" % len(packed))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(packed)
        print("[pack] written: %s" % args.output)
    return 2 if verdict == "BLOCK" else (1 if verdict == "WARN" else 0)


# ---------------- detect ----------------
def cmd_detect(args):
    with open(args.file, encoding="utf-8") as f:
        raw = f.read()
    lines, unclosed, unclosed_lang = strip_fence(raw)
    # L2 预处理：末行若为残缺结束标记（常量前缀，未闭合]]），先剥离再取锚点
    partial_marker = False
    while lines:
        last = lines[-1].strip()
        if last.endswith("]]"):
            break
        if is_partial_marker(last, len(raw)):
            lines.pop()
            partial_marker = True
            break
        break
    text = "\n".join(lines)
    starts = START_RE.findall(text)
    part_ends = PART_END_RE.findall(text)
    neon_ends = NEON_END_RE.findall(text)
    resumes = RESUME_RE.findall(text)

    result = {"rid": args.rid, "part": args.part, "unclosed_fence": unclosed,
              "unclosed_lang": unclosed_lang,
              "start_rid": starts[0][0] if starts else None,
              "start_part": int(starts[0][1]) if starts else None}

    def finish(status, detail):
        # 正文 = START 行之后、结束标记之前，剔除 RESUME_FROM 行
        body_lines = []
        begun = False
        for ln in lines:
            if START_RE.match(ln):
                begun = True
                continue
            if PART_END_RE.match(ln) or NEON_END_RE.match(ln):
                break
            if begun:
                if RESUME_RE.match(ln):
                    continue
                body_lines.append(ln)
        body = "\n".join(body_lines).strip()
        result.update(status=status, detail=detail, body=body, anchor=tail_anchor(body))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    # L4: START 缺失
    if not starts or starts[0][0] != args.rid or int(starts[0][1]) != args.part:
        refusal = any(k in raw for k in ("我只是一个语言模型", "无法提供这方面的帮助", "RESOURCE_EXHAUSTED"))
        return finish("PROTOCOL_VIOLATION" if not refusal else "REFUSAL",
                      "START 标记缺失或 RID/PART 不匹配；拒答特征=%s" % refusal)
    # L1: 完整结束标记
    for rid, part in neon_ends:
        if rid == args.rid and int(part) == args.part:
            return finish("COMPLETE", "命中完整 NEON_END")
    for rid, part in part_ends:
        if rid == args.rid and int(part) == args.part:
            return finish("PART_COMPLETE", "命中完整 PART_END（受控收口）")
    # L2: 残缺结束标记（截断在标记本身）——即使截在 [[NEON_EN 也不判完结
    if partial_marker:
        return finish("TRUNCATED_IN_MARKER", "末行残缺结束标记（已剥离），强制按截断续写确认")
    # L3: 有 START 无合法 END
    aux = []
    if 2700 <= len(text) <= 3300:
        aux.append("字数落敏感区2700~3300")
    if unclosed:
        aux.append("代码块未闭合(lang=%s)" % (unclosed_lang or "未知"))
    if text and not re.search(r"[。.!?！？\]\}）)]\s*$", text):
        aux.append("末尾无终结标点")
    return finish("TRUNCATED_IN_BODY", "有START无合法END；辅助特征=%s" % (",".join(aux) or "无"))


# ---------------- resume ----------------
TEMPLATE_B = """【续写任务｜RID={rid}｜第 {part} 轮】
上一轮（第 {prev} 轮）关于「{topic}」的输出在以下锚点处结束/截断：
[[RESUME_AT|{anchor}]]

请严格按以下要求继续输出（当前模式：Neon 中 / 深度适中）：
1. 第1行顶格输出：[[NEON_START|RID={rid}|PART={part}]]
2. 第2行顶格原样回显：[[RESUME_FROM|{anchor}]]
3. 第3行起紧接锚点之后直接续写，不重复锚点前文、不自行补全未要求内容；本轮控制在 1800~2400 字，仅输出「{range}」。
4. 若全文完结，末行顶格输出 [[NEON_END|RID={rid}|PART={part}]]；若未完，在自然段收口并顶格输出 [[PART_END|RID={rid}|PART={part}]]。
"""


def cmd_resume(args):
    with open(args.file, encoding="utf-8") as f:
        raw = f.read()
    lines, _, _ = strip_fence(raw)
    # 与 detect L2 一致：剥离残缺结束标记行
    if lines:
        last = lines[-1].strip()
        if is_partial_marker(last, len(raw)):
            lines.pop()
    text = "\n".join(lines)
    body_lines, begun = [], False
    for ln in lines:
        if START_RE.match(ln):
            begun = True
            continue
        if PART_END_RE.match(ln) or NEON_END_RE.match(ln):
            break
        if begun and not RESUME_RE.match(ln):
            body_lines.append(ln)
    anchor = tail_anchor("\n".join(body_lines))
    msg = TEMPLATE_B.format(rid=args.rid, part=args.part, prev=args.part - 1,
                            topic=args.topic, anchor=anchor, range=args.range)
    print("[resume] anchor=%s" % anchor)
    print("[resume] chars=%d" % len(msg))
    print("===== RESUME MSG BEGIN =====")
    print(msg)
    print("===== RESUME MSG END =====")
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(msg)
        print("[resume] written: %s" % args.output)
    return 0


# ---------------- assemble ----------------
def cmd_assemble(args):
    parts = []
    for fp in args.files:
        with open(fp, encoding="utf-8") as f:
            parts.append(f.read())
    errors = []
    bodies = []
    prev_tail_norm = None
    for i, raw in enumerate(parts, 1):
        lines, _, _ = strip_fence(raw)
        text = "\n".join(lines)
        starts = START_RE.findall(text)
        resumes = RESUME_RE.findall(text)
        if not starts:
            errors.append("第%d轮缺 START" % i)
            continue
        rid, part = starts[0]
        if int(part) != i:
            errors.append("第%d轮 PART=%s 不连续" % (i, part))
        body_lines, begun = [], False
        for ln in lines:
            if START_RE.match(ln):
                begun = True
                continue
            if PART_END_RE.match(ln) or NEON_END_RE.match(ln):
                break
            if begun and not RESUME_RE.match(ln):
                body_lines.append(ln)
        body = "\n".join(body_lines).strip()
        bodies.append((i, rid, resumes[0] if resumes else None, body))
        tail = norm_text(body)[-60:]
        if resumes:
            a = norm_text(resumes[0])
            if prev_tail_norm:
                sim = SequenceMatcher(None, a, prev_tail_norm[-len(a):] if len(a) <= len(prev_tail_norm) else prev_tail_norm).ratio()
                if sim < SIM_THRESHOLD and a not in prev_tail_norm:
                    errors.append("第%d轮 RESUME_FROM 与上一轮末尾对齐失败 sim=%.3f" % (i, sim))
        prev_tail_norm = tail
    merged = []
    overlap_warns = []
    for i, rid, resume, body in bodies:
        if merged and body:
            # >=6 非空字符最长公共前后缀重叠裁剪
            prev_tail = "".join(c for c in merged[-1] if not c.isspace())
            cur_head = "".join(c for c in body if not c.isspace())
            best = 0
            for n in range(min(len(prev_tail), len(cur_head), 200), OVERLAP_MIN - 1, -1):
                if prev_tail.endswith(cur_head[:n]):
                    best = n
                    break
            if best >= OVERLAP_MIN:
                overlap_warns.append("第%d轮裁掉开头重叠 %d 字符" % (i, best))
                # 按原始正文（含换行）裁掉等价长度的前缀
                consumed, cnt = 0, 0
                for j, ch in enumerate(body):
                    if not ch.isspace():
                        cnt += 1
                    consumed = j + 1
                    if cnt >= best:
                        break
                body = body[consumed:]
        merged.append(body)
    result = "\n\n".join(m for m in merged if m).strip()
    print("[assemble] parts=%d errors=%d overlap_warnings=%d" % (len(bodies), len(errors), len(overlap_warns)))
    for e in errors:
        print("  ERROR: %s" % e)
    for w in overlap_warns:
        print("  WARN : %s" % w)
    print("===== ASSEMBLED BEGIN =====")
    print(result)
    print("===== ASSEMBLED END =====")
    print("ASSEMBLED_CHARS=%d" % len(result))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result)
        print("[assemble] written: %s" % args.output)
    return 1 if errors else 0


def _git_head():
    """返回 (短哈希, 是否 dirty)。失败返回 ('nogit', False)。"""
    import subprocess
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           capture_output=True, text=True)
        head = r.stdout.strip() if r.returncode == 0 else "nogit"
        d = subprocess.run(["git", "diff", "--quiet"],
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           capture_output=True)
        return head, (d.returncode == 1)
    except Exception:
        return "nogit", False


def cmd_slice(args):
    """证据抽取：原样读取文件行，附 git/sha256 锚定与逐行编号。
    Neon R18 裁决：脚本直出、禁止手工改写，保证贴入发问的是原文而非转述。"""
    import hashlib
    path = os.path.abspath(args.file)
    if not os.path.isfile(path):
        print("[slice][ERROR] file not found: %s" % path)
        return 2
    with open(path, "rb") as f:
        raw = f.read()
    file_sha = hashlib.sha256(raw).hexdigest()[:8]
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    head, dirty = _git_head()
    git_tag = head + ("(dirty)" if dirty else "(clean)")

    if args.outline:
        print("[outline] %s | lines=%d | sha=%s | git=%s" %
              (os.path.basename(path), len(lines), file_sha, git_tag))
        for i, ln in enumerate(lines, 1):
            s = ln.strip()
            if not s:
                continue
            if ((s.startswith("function ") or s.startswith("%%") or
                 s.startswith("#") or re.match(r"^#{1,6}\s", s))):
                print("L%04d| %s" % (i, s[:120]))
        return 0

    if args.tail:
        start, end = max(1, len(lines) - int(args.tail) + 1), len(lines)
    elif args.grep:
        hits = [i for i, ln in enumerate(lines, 1) if re.search(args.grep, ln)]
        if not hits:
            print("[slice][ERROR] grep no match: %s" % args.grep)
            return 2
        start, end = hits[0], hits[-1]
    else:
        if not args.lines:
            print("[slice][ERROR] need LINES (e.g. 120:155) or --outline/--tail/--grep")
            return 2
        m = re.match(r"^(\d+)[:,](\d+)$", args.lines)
        if not m:
            print("[slice][ERROR] bad LINES format: %s" % args.lines)
            return 2
        start, end = int(m.group(1)), int(m.group(2))
    start = max(1, start)
    end = min(len(lines), end)
    if start > end:
        print("[slice][ERROR] start>end")
        return 2

    # 逐行编号证据块；超预算按完整行边界分片（Neon R18：单块 <=800 字符）
    budget = 800
    chunks, cur, cur_len = [], [], 0
    long_line_warns = []
    for i in range(start, end + 1):
        row = "L%04d| %s\n" % (i, lines[i - 1])
        if len(row) > budget:
            # Neon R20 细节：单行超预算单独成片并标 WARN_LONG_LINE，避免静默超限
            long_line_warns.append(i)
            if cur:
                chunks.append((cur[0][0], cur[-1][0], "".join(r for _, r in cur), i in long_line_warns))
                cur, cur_len = [], 0
            chunks.append((i, i, row, True))
            continue
        if cur_len + len(row) > budget and cur:
            chunks.append((cur[0][0], cur[-1][0], "".join(r for _, r in cur), i in long_line_warns))
            cur, cur_len = [], 0
        cur.append((i, row))
        cur_len += len(row)
    if cur:
        chunks.append((cur[0][0], cur[-1][0], "".join(r for _, r in cur), i in long_line_warns))

    n = len(chunks)
    for idx, (s, e, body, warn_long) in enumerate(chunks, 1):
        sl_sha = hashlib.sha256(("%s:%d:%d:%s" % (file_sha, s, e, body)).encode()).hexdigest()[:8]
        print("[[EVIDENCE_BEGIN|path=%s|lines=%d-%d/%d|chunk=%d/%d|git=%s|file_sha=%s|slice_sha=%s%s]]" %
              (args.file, s, e, len(lines), idx, n, git_tag, file_sha, sl_sha,
               "|WARN_LONG_LINE" if warn_long else ""))
        sys.stdout.write(body)
        print("[[EVIDENCE_END|slice_sha=%s]]" % sl_sha)
    print("[slice] file=%s lines=%d-%d chunks=%d file_sha=%s git=%s" %
          (args.file, start, end, n, file_sha, git_tag))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("pack")
    p.add_argument("file")
    p.add_argument("--rid", default="R01")
    p.add_argument("--part", type=int, default=1)
    p.add_argument("--output")
    p.add_argument("--resume", action="store_true", help="显式续写任务，触发三要素硬校验")
    p.add_argument("--no-protocol", action="store_true", help="不附协议尾缀（纯人工短聊）")
    p = sub.add_parser("detect")
    p.add_argument("file")
    p.add_argument("--rid", required=True)
    p.add_argument("--part", type=int, required=True)
    p = sub.add_parser("resume")
    p.add_argument("file")
    p.add_argument("--rid", required=True)
    p.add_argument("--part", type=int, required=True)
    p.add_argument("--topic", required=True)
    p.add_argument("--range", required=True)
    p.add_argument("--output")
    p = sub.add_parser("assemble")
    p.add_argument("files", nargs="+")
    p.add_argument("--output")
    p = sub.add_parser("slice")
    p.add_argument("file")
    p.add_argument("lines", nargs="?")
    p.add_argument("--outline", action="store_true")
    p.add_argument("--tail", type=int)
    p.add_argument("--grep")
    args = ap.parse_args()
    return {"pack": cmd_pack, "detect": cmd_detect, "resume": cmd_resume,
            "assemble": cmd_assemble, "slice": cmd_slice}.get(args.cmd, lambda a: (ap.print_help(), 2)[1])(args)


if __name__ == "__main__":
    sys.exit(main())
