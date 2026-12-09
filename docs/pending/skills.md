# Pending doc changes: generated project skills

Text for docs/ENGINE.md that describes the generated project skills. Each item names where it goes. Delete this file once the text is in place.

## 1. "What it writes" table: a new row after `.claude/rules/<area>.md`

| `.claude/skills/project-*/SKILL.md` | short recipes Claude Code loads as project skills, each written only when its facts exist. `project-run-test`: install, run, seed and test commands read from the project's files (package.json scripts, Makefile targets, lock files, pyproject, tox, Django `manage.py`, Alembic, docker compose, cargo, go, gradle and the rest `detect_commands` knows). `project-add-endpoint`: only when HTTP routes are found in the source (Express-style routers, FastAPI and Flask decorators, Spring mappings, Go routers, Next.js `route` files) or in the bank's "HTTP routes" section; it names the route files with a few routes each, the handler folder, the file that registers routers, the validation library and the test file to copy, as paths. `project-add-component` (a React components folder) or `project-add-module` (a `commands/`, `cmd/` or `cli/` folder, else `services/`): only when two or more files of one kind repeat there. At most 1,500 characters each, a description under 200 characters | engine |

## 2. After the paragraph on generated files and their marker (the one that starts "The generated files")

Each generated project skill carries an `ai-dotfiles:project-skill` marker line under its front matter, like the area rules. A `SKILL.md` at one of those four paths without the marker is yours and is never written over, and any other folder in `.claude/skills/` is never touched. Skills point at source files and bank files instead of copying them; route strings pass through the same cleaning as bank text, and a file is named only when every part of its path is a plain name. A skill is rewritten only when its text would change. The project files that feed the commands are part of the usual stamp, and the source files and folders a skill was built from (route files, the handler, the test file it names, the component folder, any `routes`, `api`, `controllers`, `components`, `src` or `app` folder) are stamped too, so editing a route file or adding a file to one of those folders brings the skill up to date on the next prompt. A route added to a file that had none, in a folder outside that list, shows up at the next regeneration for another reason. A skill whose facts are gone is deleted with its folder.

In local mode a skill follows the area rules: it is written only when its own `info/exclude` line hides it, checked with `git check-ignore`, and never over a tracked file. When the repository's ignore rules would show it, nothing is written and the changelog says "project skills not written". In an untrusted repo the skills are built from the project's files only; the bank that came with the repository is not read. An excluded project gets none.

## 3. "Staying out": in the `harness remove` item

After "the generated index, folder guide and area rules," add: "the generated project skills and their folders (a skill folder that also holds a file of yours keeps it),".

## 4. "Token budget": two new list items after `area_rule`

- `project_skill_descriptions`: 300 for the descriptions of the generated project skills together, which load at every session start alongside the global skill descriptions. When they are over, the generator drops the lowest-value skill first: the component or module skill, then the endpoint skill, then run-and-test.
- `project_skill_chars`: 1,500 characters for each generated `SKILL.md`. Optional lines (extra route files, bank pointers) go first when one is longer.

And in the paragraph on `harness doctor`, after "reports each against its cap": "It lists each generated project skill with its size in tokens, and their descriptions against `project_skill_descriptions`; those descriptions count toward the harness share of the measured first turn."

## 5. ENGINE_VERSION

`engine/__init__.py` moved ENGINE_VERSION from 3 to 4, so every project regenerates once on its next trigger and gets its skills. No doc text needed; noted here for whoever merges another version bump.
