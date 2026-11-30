"""把工程内嵌的 gemini_workflow 技能 + ego-browser 子技能部署到 Agent skills 目录。

用法：
    python tools/bootstrap.py --target <skills根目录>
    python tools/bootstrap.py --target ~/.agents/skills           # ZCode 全局技能目录
    python tools/bootstrap.py --target <dir> --dry-run            # 只看不写

说明：
- 主技能目录名为 gemini_workflow（与 SKILL.md frontmatter 一致）。
- ego-browser 作为子技能部署到 <target>/ego-browser/（独立技能，供主技能依赖）。
- 幂等：重复运行只覆盖同名文件，不删除用户额外添加的文件。
- 不触碰 ego lite 浏览器本体（500MB 二进制）；若未安装，按
  skills/ego-browser/references/install-windows.md 的指引安装。
"""
import argparse
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def copy_tree(src, dst, dry=False, log=print):
    for name in os.listdir(src):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        if os.path.isdir(s):
            if not dry:
                os.makedirs(d, exist_ok=True)
            copy_tree(s, d, dry, log)
        else:
            if not dry:
                os.makedirs(os.path.dirname(d), exist_ok=True)
                shutil.copy2(s, d)
            log("  %s -> %s" % (os.path.relpath(s, ROOT), os.path.relpath(d, os.path.dirname(dst))))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", required=True, help="目标 skills 根目录")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    target = os.path.abspath(os.path.expanduser(a.target))

    main_dst = os.path.join(target, "gemini_workflow")
    ego_dst = os.path.join(target, "ego-browser")
    print("[bootstrap] target:", target, "(dry-run)" if a.dry_run else "")

    # 主技能（工程根 SKILL.md -> 独立目录）
    if not a.dry_run:
        os.makedirs(main_dst, exist_ok=True)
    print("[bootstrap] gemini_workflow:")
    print("  SKILL.md -> %s/SKILL.md" % main_dst)
    if not a.dry_run:
        shutil.copy2(os.path.join(ROOT, "SKILL.md"), os.path.join(main_dst, "SKILL.md"))

    # ego-browser 子技能（完整包）
    src_ego = os.path.join(ROOT, "skills", "ego-browser")
    if not os.path.isdir(src_ego):
        print("[bootstrap][ERROR] 内嵌 ego-browser skill 缺失:", src_ego)
        return 2
    print("[bootstrap] ego-browser:")
    copy_tree(src_ego, ego_dst, a.dry_run)

    print("[bootstrap] done. 若 ego-browser 命令不可用，请先安装 ego lite：")
    print("  Windows: skills/ego-browser/references/install-windows.md")
    print("  macOS  : skills/ego-browser/references/install-macos.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
