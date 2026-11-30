"""把工程内嵌的 gemini_workflow 技能 + ego-browser 子技能部署到 Agent skills 目录。

用法：
    python tools/bootstrap.py --target <skills根目录>
    python tools/bootstrap.py --target ~/.agents/skills           # ZCode 全局技能目录
    python tools/bootstrap.py --target <dir> --dry-run            # 只看不写

说明：
- 主技能目录名为 gemini_workflow（与 SKILL.md frontmatter 一致）。
- ego-browser 作为子技能部署到 <target>/ego-browser/（独立技能，供主技能依赖）。
- 幂等：内容相同的文件直接跳过，不重复写入、不改时间戳。
- 符号链接指向 skills 根目录之外的文件（例如 ego lite 应用托管的 ego-skills）
  只校验不覆盖：内容一致时跳过，不一致时给出警告。
- 不触碰 ego lite 浏览器本体（500MB 二进制）；若未安装，按
  skills/ego-browser/references/install-windows.md 的指引安装。
"""
import argparse
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHUNK = 1024 * 1024


def same_content(src, dst):
    """两个文件都存在且内容逐字节一致时返回 True。"""
    if not (os.path.isfile(src) and os.path.isfile(dst)):
        return False
    if os.path.getsize(src) != os.path.getsize(dst):
        return False
    with open(src, "rb") as fsrc, open(dst, "rb") as fdst:
        while True:
            a = fsrc.read(CHUNK)
            b = fdst.read(CHUNK)
            if a != b:
                return False
            if not a:
                return True


def under_root(path, root):
    """path 解析符号链接后是否仍位于 root 内。"""
    try:
        path_real = os.path.realpath(path)
        root_real = os.path.realpath(root)
        return os.path.commonpath([path_real, root_real]) == root_real
    except (ValueError, OSError):
        return False


def install_file(src, dst, root, dry=False, log=print, label=None):
    """复制单个文件；已一致则跳过，落在根目录外则只校验不写入。"""
    name = label or os.path.relpath(dst, root)
    if not under_root(dst, root):
        if same_content(src, dst):
            log("  [skip:external-same] %s" % name)
        else:
            log("  [warn:external-diff] %s (符号链接指向目录外，未覆盖)" % name)
        return
    if same_content(src, dst):
        log("  [skip:unchanged] %s" % name)
        return
    if not dry:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    log("  %s -> %s" % (name, dst))


def copy_tree(src, dst, root, dry=False, log=print):
    for name in os.listdir(src):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        label = os.path.relpath(s, ROOT)
        if os.path.isdir(s):
            if not dry and under_root(d, root):
                os.makedirs(d, exist_ok=True)
            copy_tree(s, d, root, dry, log)
        else:
            install_file(s, d, root, dry, log, label)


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
    print("[bootstrap] gemini_workflow:")
    install_file(os.path.join(ROOT, "SKILL.md"),
                 os.path.join(main_dst, "SKILL.md"),
                 target, a.dry_run, label="gemini_workflow/SKILL.md")

    # ego-browser 子技能（完整包）
    src_ego = os.path.join(ROOT, "skills", "ego-browser")
    if not os.path.isdir(src_ego):
        print("[bootstrap][ERROR] 内嵌 ego-browser skill 缺失:", src_ego)
        return 2
    print("[bootstrap] ego-browser:")
    copy_tree(src_ego, ego_dst, target, a.dry_run)

    print("[bootstrap] done. 若 ego-browser 命令不可用，请先安装 ego lite：")
    print("  Windows: skills/ego-browser/references/install-windows.md")
    print("  macOS  : skills/ego-browser/references/install-macos.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
