# CLAUDE.md

Portfolio project. The spec is `SPEC.md` in this repo root: read it fully before doing anything.
The spec is the scope limit. Anything under "Out of scope" is not started unless the user asks.

## Git policy (hard rules, no exceptions)

You MAY:
- run `git status`, and read-only inspection: `git diff`, `git log`, `git show`, `git blame`, `git ls-files`
- create a branch: `git switch -c <name>` or `git branch <name>`
- resolve merge conflicts by editing the conflicted files in the working tree (remove markers, keep the
  intended code, run the tests). The user starts the merge/rebase; you only resolve what it left behind.
- run `git add <specific files>` only for files you just resolved, and only after the user approves the prompt

You MUST NEVER:
- commit (including `--amend`), push, pull, merge, rebase, cherry-pick, revert, reset, restore,
  checkout, stash, clean, `git rm`, or touch the reflog or refs
- delete or rename branches
- delete files or directories by any route: `rm`, `rmdir`, `del`, `Remove-Item`, `find -delete`,
  or code (`shutil.rmtree`, `os.remove`, `Path.unlink`). If something should go, list it under
  "Suggested deletions" in your report and the user will remove it.
- overwrite a file wholesale when a targeted edit does the job

If a command is blocked, do not look for another route (a script, an alias, another tool). Say what
you wanted to do and why, and let the user run it. `.claude/settings.json` and a hook enforce this,
but follow it as a rule, not as something to test.

## Milestone protocol

Work one milestone at a time. Branch names: `m<N>-<short-slug>`.
1. Start: run `git status`. If the tree is not clean, stop: the previous milestone has not been committed.
   Otherwise create the branch for this milestone.
2. Build only what the milestone lists. Run tests and lint as you go.
3. End: stop and report, in this order: what you built; files changed (from `git status`); test and lint
   results (real output, summarised, never paraphrased into success); deviations from the spec and why;
   "Suggested deletions" if any; a one-line suggested commit message for the user to use.
4. Wait for the user to say the milestone is committed before starting the next one.
The last milestone before the "ship line" is the minimum worth finishing. Do not start anything past
the ship line unless asked.

## Working rules

- Numbers: never invent a metric, latency, cost or accuracy. Every figure in docs comes from a run you
  actually did, with the command and date. Results on synthetic data are labelled synthetic.
- Secrets: none in the repo, logs or test fixtures. Do not read `.env`, `~/.aws` or credential files.
  Config via environment variables or Secrets Manager; commit only `.env.example`.
- AWS: infrastructure is Terraform only, never created ad hoc with the AWS CLI. You may run
  `terraform fmt`, `validate` and `plan`. `apply` needs the user's approval each time and `destroy` is
  user-run. Prefer serverless and pay-per-use. Every milestone that adds AWS resources updates the
  README teardown steps. The AWS Budget alert is created in the first deployed milestone.
- Code: Python 3.12, typed, Pydantic for external data, `ruff` and `pytest`. TypeScript strict for the
  React parts. Keep functions small. No frameworks or services beyond what the spec names.
- Ask the user only the "Open decisions" listed in the spec, once, at the start, with your recommended
  default. If they do not answer, use the default and note it in the report. For anything else, pick
  the simplest option consistent with the spec and note it.
- Docs: update `README.md` and the `docs/` files named in the spec at the end of each milestone. The
  threat model stays short (one page).
- Do not add features, abstractions or "nice to have" extras. If you think something is missing,
  propose it in the report instead of building it.
