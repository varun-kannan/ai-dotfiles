# Pending doc text: model choice per conversation

Text to merge by hand. Each section names the file and the passage it replaces or joins.

## README.md

Replace the paragraph that starts "In Claude Code the prompt hook can show a `[model-router]` note" with:

In Claude Code the prompt hook can suggest a model and an effort level once per
conversation: on the first prompt, or on one of the first three when the kind of task
moves to another tier. A prompt that hands work to a subagent can get its own note later.
It can also name rules, skills or memory a prompt points to. Both are gated by the
decision engine, which logs each choice and recalibrates from what happened next. It
suggests only; it does not switch models. `touch ~/.ai-rules/router.off` turns the notes
off and leaves project setup running.

## INSTALL.md

No change needed. The paragraph "The prompt hook's model note and task note go through the
decision engine" still holds.

## docs/ENGINE.md

In the decision engine table, replace the `model_suggestion_useful` row and add one below it:

| `model_suggestion_useful` | whether to show the conversation's one `[model-router]` note | whether your next turn ran on the suggested model |
| `subagent_model_useful` | whether to suggest a model for a subagent a prompt starts | nothing yet: no outcome reads which model the subagent ran on |

After the table, add:

The model note picks a tier from the prompt's task type (design or architecture,
debugging, refactor, small edit, question, docs). A growth or scale stage in
`.harness/profile.md`, a memory bank over about 75 KB, three or more files named in the
prompt (or "across the codebase" and similar), and words for hard-to-reproduce faults
(race, deadlock, intermittent) each move it up one tier and raise the effort level. A
small edit is not moved up by the project. The model id comes from the tier's `model` in
`config/harness-budgets.json`. The project's profile and bank are read only where the
engine set the project up. Outcomes from before this change carry the old signals
(`down_late` in place of `steps` and `first_prompt`); `harness learn` starts each refit
from the configured weights, but the first refits after the change mix both. Removing the
`model_suggestion_useful` entry from `~/.ai-rules/data/weights.json` and
`~/.ai-rules/data/calibration.json` starts it clean.

In "Switches", the router.off line stays as it is.

## docs/CASCADE.md

No change needed.

## skills/model-router/reference.md

Replace step 5 of "What the hook does on a prompt" with:

5. Asks the loader (`model_advice` in `bin/context-manager.py`) which tier and effort the prompt's task needs: the task type sets a base tier (design: frontier; debugging, refactor, docs: standard; small edit, question: fast), and a growth or scale stage in `.harness/profile.md`, a large memory bank, a task spread over three or more files, or words for hard-to-reproduce faults each move it up one tier. When that tier differs from the current model's, the main conversation gets at most one note: on the first counted prompt, or on the second or third when the tier the task needs moved since the previous prompt. The `model_suggestion_useful` question decides whether to show it. Its signals: how clearly the prompt reads as its task type, how many tiers apart the models are, whether this is the first prompt, and a penalty for a cheaper model on a prompt over 1,500 characters. A prompt that hands work to a subagent (it says subagent, or names one of ours as an agent, or a hyphenated name such as code-reviewer) is asked separately through `subagent_model_useful`, can come later in the conversation, and is not repeated with the same suggestion. A cheaper model is never suggested after the third counted prompt. The note is one line, names the model in use, the suggested model and an effort level, and gives a price ratio only when both prices are known.

In "Tuning", replace the frequency line with:

- Frequency: `EARLY_PROMPTS` and `LONG_PROMPT_CHARS` in the hook. Task words, stage weights and the bank size threshold: `TASK_TYPES`, `STAGES` and `BANK_LARGE_BYTES` in `bin/context-manager.py`.

In "What it does not do", replace the last bullet with:

- The tier pick does not learn: it comes from the task words in `bin/context-manager.py` and the project's stage. Whether a note is shown is recalibrated by `harness learn`.

## skills/model-router/SKILL.md

In "The prompt hook", replace the second bullet with:

- reads the prompt's task type, the files it names and the project's stage, and, when the decision engine judges it worth saying, prints a one-line `[model-router]` note with a model and an effort level to you only, so it costs no tokens,

Replace the paragraph that starts "A model note appears at most once per 5 prompts" with:

A model note appears at most once per conversation, on the first counted prompt or on the second or third when the task moves to another tier (prompts under 20 characters and slash commands are not counted). A prompt that hands work to a subagent can get a note for the subagent later on. A cheaper model is never suggested after the third counted prompt or for a prompt over 1,500 characters, because switching then discards the prompt cache.

In "Limits", replace the last bullet with:

- A prompt with no task word the loader knows ("yes, go ahead", "implement the login page") gets no model note at all. Feature work has no task type of its own yet.
