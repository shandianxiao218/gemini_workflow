"""元流程 S5 原子落盘：持 PASS 裁决后，备份旧版 + 原子替换 + 哈希核对 + 清理草稿。

用法：
    python tools/skill_landing.py --skill-dir <dir> --expect-sha <draft_sha256>
仅在外部已确认 Neon 签发绑定 expect-sha 的 [DECISION: PASS] 后调用。
脚本自身不判断 PASS（那是大脑职责），只做程序性哈希核对与原子落盘。
"""
import argparse
import hashlib
import os
import shutil
import sys

def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skill-dir", required=True)
    ap.add_argument("--expect-sha", required=True, help="draft_sha256（须与大脑 PASS 裁决绑定值一致）")
    a = ap.parse_args()
    skill = os.path.join(a.skill_dir, "SKILL.md")
    draft = os.path.join(a.skill_dir, "SKILL.md.draft")
    bak = os.path.join(a.skill_dir, "SKILL.md.bak")
    if not os.path.isfile(draft):
        print("[S5][ERROR] draft missing"); return 2
    dsha = sha(draft)
    if dsha != a.expect_sha:
        print("[S5][BLOCK] draft_sha256 mismatch: actual=%s expect=%s" % (dsha, a.expect_sha))
        return 1
    # 备份旧版
    shutil.copy2(skill, bak)
    print("[S5] backup -> %s" % bak)
    # 原子替换（同目录 os.replace）
    tmp = draft + ".tmp"
    shutil.copy2(draft, tmp)
    os.replace(tmp, skill)
    print("[S5] replaced SKILL.md")
    # 哈希核对
    final = sha(skill)
    if final != a.expect_sha:
        print("[S5][ERROR] final hash mismatch: %s != %s — restoring backup" % (final, a.expect_sha))
        shutil.copy2(bak, skill)
        return 1
    print("[S5][OK] SKILL.md sha256 == %s" % final)
    # 清理草稿与临时文件
    for f in ("SKILL.md.draft", "SKILL.md.diff", "draft_sha.txt", "S3_machine_report.txt",
              "meta_section.tmp", "S4_evidence.txt", "S4_evidence_clean.txt",
              "S4_send_1.txt", "S4_send_2.txt", "S4_send_3.txt", "S4_send_4.txt",
              "check_skill_draft.py"):
        p = os.path.join(a.skill_dir, f)
        if os.path.exists(p):
            os.remove(p)
            print("[S5] cleaned: %s" % f)
    print("[S5]闭环终止（单次落盘即终结，禁止二次触发）")
    return 0

if __name__ == "__main__":
    sys.exit(main())
