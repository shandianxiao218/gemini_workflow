# gemini_workflow

与 Gemini 网页会话（Neon 模式）交互的**可复用技能与配套门禁脚本**。

本工程把原先内嵌在个人 ZCode 配置中的 Gemini 网页会话技能提取为独立工程，
技能名为 `gemini_workflow`（见 SKILL.md frontmatter），使其拥有独立的 Git 历史、
可审查的变更记录与跨项目复用能力。

## 组成

| 文件 | 作用 |
|---|---|
| `SKILL.md` | 核心技能文档：分工与闭环、ego-browser 驱动、会话隔离/复用、模式验证、发问边界、截断探测、多代理门禁、技能维护 S1~S5 闭环 |
| `skills/ego-browser/` | **内嵌的 ego-browser 官方 skill（v2.2.1）**：SKILL.md、安装指引、平台安装脚本、站点 learnings — 用户无需单独下载该插件包 |
| `tools/bootstrap.py` | 一键部署：把主技能 + ego-browser 子技能安装到 Agent skills 目录 |
| `tools/guard_gate.py` | 发问门禁（pack 三档阈值 / detect 四级截断判定 / resume / assemble / slice 证据切片） |
| `tools/guard_session.py` | 会话决策器（NEW/WAIT/REUSE + 节流阀 + 半成品防护 + 健康度） |
| `tools/guard_state.py` | 状态持久化（SQLite 运行态索引 + 3 份权威 JSONL） |
| `tools/skill_landing.py` | 技能更新 S5 原子落盘（哈希核对 + 失败回滚） |
| `tools/*_log.txt` | 验收留档（发问门禁与状态库两组基线） |

### 安装（一键）

```bash
# 部署技能到 ZCode 全局 skills 目录（含内嵌 ego-browser 子技能）
python tools/bootstrap.py --target ~/.agents/skills

# 若 ego-browser 命令不可用，按内嵌指引安装 ego lite 浏览器本体一次：
#   skills/ego-browser/references/install-windows.md
#   skills/ego-browser/references/install-macos.md
```

ego lite 浏览器本体约 500MB 二进制，**不入库**；工程只整合其 skill 指南与安装脚本。

## 使用

技能由支持 Skill 机制的 Agent 加载（`SKILL.md`）；脚本为可选增强，独立 CLI 调用：

```bash
python tools/guard_gate.py pack <msg.txt> --rid R01 --part 1      # 发问门禁
python tools/guard_gate.py slice <file> 120:155                    # 原样证据切片
python tools/guard_gate.py detect <answer.txt> --rid R01 --part 1 # 截断四级判定
python tools/guard_session.py decide --rid R01 --name <space>      # 会话 NEW/WAIT/REUSE
python tools/guard_state.py init                                   # 状态库初始化
python tools/skill_landing.py --skill-dir <dir> --expect-sha <sha> # 技能原子落盘
```

所有脚本仅依赖 Python 标准库，不需第三方包。

## 设计要点

- **默认复用、异常才换**：禁止为单步测试隔离而频繁新建会话（实测会导致 ego lite 卡死）；
  `guard_session.py` 把该纪律脚本化（冷却 180s、1h<3 次、in_flight 事务锁）。
- **发问前自检**：三档阈值（高密 1400/1650、混合 1600/2200、纯文本 2200/3500），
  按归一化后 QLEN 计；截断探测四级判定，防"口头概括送审"。
- **技能更新闭环**：S1 提案 → S2 草稿（哈希绑定）→ S3 本地检查 → S4 外部裁决 → S5 原子落盘；
  未拿绑定哈希的 PASS 严禁覆写正式文件。

## 泛化说明

源技能在跨项目复用时已剔除项目专属内容：不绑定特定仓库路径、封版文件名或业务模型ID。
`tools/guard_gate.py` 的材料引用检测为可配置正则，可按项目需求调整。

## 来源

从 hspin_sim 项目的协作实践中提炼：经 Neon 多轮裁决（R25~R45）与端到端实跑验证
（R38-E2E-001 六步闭环 PASS），2026-11-30 提取为独立工程。

## 许可

Apache License 2.0（见 LICENSE）。
