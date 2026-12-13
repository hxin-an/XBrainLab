# XBrainLab Agent Operations

根目錄 `AGENTS.md` 決定授權及完成條件。Skill 與 workflow 不增加寫入權限。

## Progressive loading

1. 依 `AGENTS.md` 先讀計畫與相關權威文件。獨立覆核先取範圍、限制與驗收，擬案後再讀作者結論及證據。
2. 使用者點名的 skill 必須載入；否則先載入處理目前 phase 所需的 primary skill，只有實際跨領域
   時才加入其他 skill。
3. 當某個 workflow 的程序治理目前工作時才載入它；不要以步數、skill 數或 routine task 強制載入。
4. 論文證據或研究宣稱才讀 `.agents/context/thesis.md`。

## Workflows

| Workflow | Use |
| --- | --- |
| `workflows/architecture-review.md` | 比對實作與目標，列出差距與建議。 |
| `workflows/documentation-review.md` | 釐清文件權責與修復連結。 |
| `workflows/docs-site-redesign.md` | 已授權的網站設計。 |
| `workflows/refactor-slice.md` | 分段重構與整體清理核對。 |
| `workflows/tdd-change.md` | 重現缺陷與驗證行為。 |
| `workflows/test-audit.md` | 判讀測試能抓到的錯誤。 |
| `workflows/agent-toolcall-scoring.md` | 核對研究封存的工具決策評分。 |
| `workflows/handoff-candidate.md` | 交付、CI 與合併。 |

## Context recovery

核對使用者要求、目標工作樹、HEAD、未提交修改與該版本指引。若載入的是其他分支，
先核對差異。對照 `docs/planning/now.md`、實際證據、進行中程序及阻礙，續做原範圍
尚未完成的工作。依實際依賴恢復未結工作，跨階段可並行處理寫入範圍互斥的項目。保留 PR、來源與 CI 身分。壓縮不改變授權或工作階段。

## Model dispatch

Defaults live in `.codex/config.toml`. Inherit unless the user specifies a model. Verify actual launches.
At launch, check visible model, effort, instruction and skill discovery. Report overrides or unknowns.
Do not infer runtime settings from defaults, silently substitute models or change global settings
or permissions. Product Assistant settings are separate.

## Delegation and review

Delegate when a bounded task has clear inputs, independently verifiable output and useful work that
can proceed alongside the main task. Expected time or evidence gains must outweigh coordination,
resource and conflict costs. Keep write ownership separate; regroup when dependencies or overlap arise.
Small coherent changes can stay local. No repo headcount/role quota; respect runtime resource limits.
The main agent may implement and must inspect actual diffs/evidence before integrating results.

Review changes against requirements, diffs and meaningful tests. Use independent review for
high-risk lifecycle/data/publication boundaries, cross-owner changes or repeatedly failed repairs.
Give the reviewer a concrete risk question; do not duplicate broad reviews or use review as a substitute
for real tests. See [code review](skills/code-reviewer/SKILL.md) for findings. Pending CI/manual acceptance does not
pause independent authorized work.

Use deterministic commands for Git/CI identity, counts, schemas, widget visibility/enabled state,
geometry and pixel differences. Read summaries and failure details, not whole successful logs.
Use model review for meaning, design and unexplained differences; no routine VLM pass over unchanged
screenshots. See the validation contract for evidence selection and reuse.

## Official basis and fresh sessions

Reviewed 2026-09-07: [Astra guidance](https://developers.openai.com/api/docs/guides/latest-model),
[instruction discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
[skills](https://learn.chatgpt.com/docs/build-skills) and
[subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents).
Official mechanisms inform these repo choices, not a universal architecture or preferred effort.

Fresh-session claims require the no-history evidence in `docs/validation/README.md`.
