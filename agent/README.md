# The coach agent

This folder is the source of Diet Tracking App's AI coach, exactly as it runs in production (release of 8 December 2026). It is open source under the [MIT License](LICENSE).

The agent is a Django package from a larger app. It imports the app's models and services (`..models`, `..services`, `..food_catalog`, `..quick_entry` and a few more), which are not published, so this folder is for reading, reuse and review rather than for running on its own. How it is designed and measured is in the [technical report](../TECHNICAL.md).

## Where to start

| To see | Read |
| :-- | :-- |
| The agent loop: rounds, budget, streaming, honest replies | [`assist/agent.py`](assist/agent.py) |
| The 28 tools the model can call, and how each one runs | [`assist/tools.py`](assist/tools.py), [`assist/goal_tools.py`](assist/goal_tools.py) |
| What the model is told | [`assist/prompts/agent_system.v4.md`](assist/prompts/agent_system.v4.md), [`assist/prompts/coach_tools.v24.md`](assist/prompts/coach_tools.v24.md), [`assist/prompts/soul.md`](assist/prompts/soul.md) |
| What the model knows about the user | [`assist/context.py`](assist/context.py) |
| Checks after the model: numbers, claims, values never given | [`assist/checks.py`](assist/checks.py), [`assist/verify.py`](assist/verify.py), [`assist/coach_rules.py`](assist/coach_rules.py) |
| Long-term memory and the background scan | [`assist/memory.py`](assist/memory.py), [`assist/memory_worker.py`](assist/memory_worker.py) |
| Scheduled tasks and target alerts | [`assist/schedule.py`](assist/schedule.py) |
| How the agent behaves with real traffic, and designs rejected by measurement | [Technical report, Section 7](../TECHNICAL.md#7-the-agent-in-use) |
| Evaluation | [`assist/evaluation.py`](assist/evaluation.py), [`assist/evals/agent.v1.json`](assist/evals/agent.v1.json), [`acceptance/`](acceptance), [`commands/evaluate_agent.py`](commands/evaluate_agent.py) |

## Contents

| Folder | |
| :-- | :-- |
| [`assist/`](assist) | The package: agent loop, tools, context, memory, schedule, provider client, checks, request log. |
| [`assist/prompts/`](assist/prompts) | Every prompt version, kept so logged answers can be traced to the prompt that produced them. [`assist/registry.py`](assist/registry.py) names the version each task uses. |
| [`assist/schemas/`](assist/schemas) | JSON schemas for structured model output. |
| [`assist/evals/`](assist/evals) | A synthetic, hand-labelled regression set. The set built from users' corrected meals is left out. |
| [`tests/`](tests) | The agent's offline tests: 28 files with a mocked provider, so no request leaves the machine. |
| [`acceptance/`](acceptance) | Contract tests with controlled provider failures, and the live-model suite reported in the technical report. |
| [`commands/`](commands) | Django management commands for evaluation, quality replay and the AI request report. |

## Design in brief

- **The model chooses, code counts.** Meal text goes through a deterministic Turkish parser first; nutrient values come from the food database wherever a food matches.
- **Every write goes through the app's own endpoints,** so the coach is held to the same validation as a form, and each change returns a card with undo.
- **Guardrails run after the model.** A reply that claims a change no tool made is rewritten; a number the user never gave is not saved; quoted numbers are checked against the records.
- **Bounded turns.** At most 6 rounds, 8 tool calls per round and 80 seconds per message.

## License

The code in this folder is MIT-licensed; see [LICENSE](LICENSE). The rest of the repository (the README, the technical report and the screenshots) is not covered by this license.
