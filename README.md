# h3-director-skill

Standalone, evidence-driven Agent Skill CLI for directing multi-shot MiniMax-H3 videos on [ai4all Studio](https://studio.ai4all.me) (`https://h3.ai4all.me`).

> **License**: MIT · **Source package**: `dreamlx/h3-director-skill` · **Bundled Studio CLI version**: `v0.9.11`

---

## Install

### Claude Code (plugin / marketplace)

```bash
claude plugin marketplace add dreamlx/h3-director-skill
claude plugin install h3-director@h3-director-skill
```

### Codex / other agents (`~/.agents/skills/`)

```bash
npx skills add dreamlx/h3-director-skill
```

Or manually:

```bash
git clone https://github.com/dreamlx/h3-director-skill.git
cp -R h3-director-skill/skills/h3-director ~/.agents/skills/h3-director
```

### Antigravity / Hermes / custom agent

```bash
git clone https://github.com/dreamlx/h3-director-skill.git
pip install -r h3-director-skill/skills/h3-director/requirements.txt
ln -sfn "$PWD/h3-director-skill/skills/h3-director" ~/.gemini/skills/h3-director
```

---

## Quick Start

```bash
# Optional: standalone entrypoint defaults STUDIO_BASE_URL to https://studio.ai4all.me
export STUDIO_API_KEY="sk-..."   # Never pass plaintext keys on the command line

# Recommended for non-interactive agent shells (Codex / Claude Code):
# shell aliases do not persist across subshell calls; invoke the venv Python directly.
.venv/bin/python skills/h3-director/scripts/h3_director.py --help

# $0 offline checks (no API calls required)
.venv/bin/python skills/h3-director/scripts/h3_director.py lexicon "压抑 难过" --json
.venv/bin/python skills/h3-director/scripts/h3_director.py framing-catalog --json
.venv/bin/python skills/h3-director/scripts/h3_director.py audit-plan skills/h3-director/templates/hk_noir_60s.yaml --offline --json

# Connectivity & capability check
.venv/bin/python skills/h3-director/scripts/h3_director.py doctor --json
```

## Safety & Cost Principles

- **Environment-only auth**: `STUDIO_API_KEY` is read strictly from environment variables (never CLI flags).
- **Evidence Gates (Gate 0 → Gate 4)**: Static audit before import, inspect anchor images, draft at 480P, explicitly `select-run`, then inspect seams and export.
- **No blind double-billing**: `unknown_submit` stops auto-retry; local SQLite budget ledger tracks estimated video USD separately for `draft` vs `upgrade`.
- **Zero content censorship**: Protocol hygiene only (control characters & forged tags stripped).

See [`skills/h3-director/SKILL.md`](skills/h3-director/SKILL.md) for the full command reference.

---

## 中文速览

这是一个独立的 MIT 许可 Agent Skill，让你的本地 Claude Code / Codex / Hermes / Antigravity 直接通过命令行编排 `https://studio.ai4all.me` 的分镜审计、机位词典、四视图定妆、参考视频、两阶段质检、内置免费 BGM、离线声明式混音（`mix-audio`）与成片导出。仅依赖 Python 3.10+、`PyYAML`、`httpx` 与 `Pillow`，零 FastAPI/后端依赖。
