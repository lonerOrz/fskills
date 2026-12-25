***

name: upstream-delta-auditor
description: Audits upstream changes against the current Git feature branch. Use when a developer wants to identify commits added to the upstream default branch since the branch's merge-base, inspect each commit's diff, decide whether and how to synchronize it, and receive a per-commit audit report.
compatibility: Requires Git, an upstream remote, access to the repository, and network access for fetching upstream.
metadata:
version: "1.1.0"
---

# Upstream Delta Auditor

Audit upstream commits that are not covered by the current feature branch. Produce a commit-by-commit synchronization assessment. Do not modify the feature branch.

## Workflow

Follow the stages in order. Do not skip commits because their messages or file paths appear unrelated.

### 1. Check the repository

Run:

```bash
git rev-parse --show-toplevel
git status --short --branch
git branch --show-current
git rev-parse HEAD
git remote -v
```

Confirm that:

- The current directory belongs to a Git repository.
- The current branch is a named feature branch, not a detached `HEAD`.
- An `upstream` remote exists.
- The current `HEAD` can be resolved.

Record the current branch, `HEAD` SHA, upstream URL, and working-tree state.

Do not switch branches or discard local changes. A dirty working tree does not prevent read-only analysis, but it must be disclosed in the report.

If the repository or upstream remote cannot be identified, stop and report the blocker.

### 2. Fetch upstream and identify its default branch

Fetch the remote:

```bash
git fetch upstream
```

Identify the upstream default branch using the same fallback order as the user's `gup` function:

1. Read `HEAD branch` from `git remote show upstream`.
2. If unavailable, read `refs/remotes/upstream/HEAD` and remove the `upstream/` prefix.
3. If still unavailable, use `main`.

Equivalent commands:

```bash
git remote show upstream 2>/dev/null
git symbolic-ref --short refs/remotes/upstream/HEAD 2>/dev/null
```

Do not substitute `origin` for `upstream`.

Verify that the selected remote-tracking ref exists. If it does not, report the problem instead of silently selecting another branch.

Set:

```text
UPSTREAM_REF=upstream/<detected-default-branch>
```

### 3. Discover commits with the gup algorithm

Use the user's `gup` algorithm as the authoritative method for discovering the audit inventory.

The reference implementation is:

```fish
function gup --description 'show upstream commits since fork point'
    set -l base_branch (git remote show upstream 2>/dev/null | sed -n 's/.*HEAD branch: //p')
    test -z "$base_branch"; and set base_branch (git symbolic-ref --short refs/remotes/upstream/HEAD 2>/dev/null | sed 's#^upstream/##')
    test -z "$base_branch"; and set base_branch main
    set -l base (git merge-base HEAD "upstream/$base_branch")
    echo "base branch: $base_branch"
    echo "merge-base: $base"
    echo "--- upstream commits since fork point ---"
    git log --oneline --reverse --format='%h %ad %an %s' --date=short "$base..upstream/$base_branch"
end
```

If the `gup` shell function is available, run it and retain its complete output. Otherwise, reproduce the same algorithm with the commands below. Do not replace it with a different commit-discovery strategy.

Calculate the merge-base:

```bash
git merge-base HEAD "$UPSTREAM_REF"
```

Record the resulting full SHA as `GUP_BASE`.

Then run the commit-list command:

```bash
git log --oneline --reverse \
  --format='%h %ad %an %s' \
  --date=short \
  "$GUP_BASE..$UPSTREAM_REF"
```

This output is the **GUP inventory** for the audit.

Also collect the full SHAs in the same order:

```bash
git rev-list --reverse "$GUP_BASE..$UPSTREAM_REF"
```

Record the inventory count and preserve every commit, including merge, release, test, documentation, refactoring, and maintenance commits.

Do not filter the inventory by commit message, author, file path, or perceived relevance.

If the range is empty, report that there are no upstream commits in this range and stop the commit audit.

**Terminology:** `GUP_BASE` is the merge-base calculated at audit time. Do not claim it is the historical branch-creation point unless independent evidence establishes that fact.

### 4. Understand the feature branch

Before assessing upstream changes, inspect the work on the current feature branch:

```bash
git log --oneline --reverse "$GUP_BASE..HEAD"

git diff --stat "$GUP_BASE..HEAD"

git diff --name-status --find-renames "$GUP_BASE..HEAD"

git diff --find-renames "$GUP_BASE..HEAD"
```

Build a concise feature context containing:

- The feature's apparent purpose.
- The main modules and files changed.
- Relevant functions, types, APIs, and data structures.
- Important control flow and dependencies.
- Tests added or modified.
- Assumptions the feature makes about existing upstream behavior.

Use commit history, code, tests, and repository documentation as evidence. Do not infer the feature's purpose from the branch name alone.

Keep this context available while reviewing every upstream commit.

### 5. Determine whether each upstream commit is already present

The GUP inventory is a discovery list, not a list of changes that must all be applied.

For every inventory commit, check whether it is already an ancestor of the current `HEAD`:

```bash
git merge-base --is-ancestor <commit-sha> HEAD
```

If the command succeeds, classify the commit as `已包含`.

For commits not directly included, use patch-equivalence information as supporting evidence:

```bash
git cherry -v HEAD "$UPSTREAM_REF" "$GUP_BASE"
```

Interpret:

- `-`: Git found an equivalent patch in the current branch.
- `+`: Git did not find an equivalent patch.

Verify relevant matches against the actual patch and feature-branch history. Patch equivalence does not prove semantic equivalence, particularly when a change was manually adapted.

Classify a commit as `等价已引入` only when there is sufficient evidence. Otherwise use `待确认`.

Handle merge commits separately; do not treat their status from `git cherry` as conclusive.

Never recommend applying a commit again if it is already present or has been adequately verified as equivalent.

### 6. Review every commit's diff

Inspect every commit in the GUP inventory, in inventory order.

For an ordinary commit, inspect:

```bash
git show --format=fuller --stat --summary --find-renames <commit-sha>

git show --format= --find-renames --find-copies <commit-sha>
```

Read the actual patch, not just the subject, summary, or file list.

For each commit, establish:

1. **Change:** What code or behavior changed?
2. **Reason:** What problem or requirement does the change address?
3. **Scope:** Which files, modules, functions, APIs, data structures, or tests are affected?
4. **Feature relevance:** Does it affect the current feature directly or through a dependency, interface, invariant, or execution path?
5. **Consequence:** What is likely to happen if the change is not synchronized?
6. **Synchronization:** Should it be brought in, and what is the least disruptive correct method?

A different file path does not automatically mean a change is unrelated. Check call chains, public interfaces, data contracts, shared state, and runtime behavior where relevant.

Likewise, editing the same file does not automatically mean a conflict exists. Inspect the affected code and behavior.

When a patch is large, inspect it in file-sized sections, but cover the entire patch. Track any section that could not be reviewed.

#### Merge commits

For each merge commit, inspect its parents:

```bash
git show --no-patch --pretty=raw <merge-sha>
```

Inspect merge-specific conflict resolution:

```bash
git show --remerge-diff <merge-sha>
```

If `--remerge-diff` is unavailable, use the parent information and compare the merge result against its first parent.

Distinguish:

- Changes already represented by the commits merged into the upstream branch.
- Additional conflict-resolution changes introduced by the merge itself.
- The merge commit as an integration record.

Do not recommend cherry-picking a merge commit without explaining the parent choice and why a merge-aware operation is required.

#### Release, maintenance, test, and documentation commits

Review these with the same evidence standard as other commits.

Check release commits for version, manifest, lockfile, dependency, and changelog changes. Check tests against the production behavior they exercise. Check documentation for changes to commands, configuration, APIs, or developer workflows.

Do not automatically exclude any category.

### 7. Decide whether and how to synchronize

Assign exactly one decision to each commit:

| Decision   | Meaning                                                                                                                                |
| ---------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| 必须同步   | Leaving it out would cause a demonstrated correctness, compatibility, build, runtime, or required-dependency problem for this feature. |
| 建议同步   | It materially improves or protects the feature, but omission is not currently blocking.                                                |
| 可选同步   | It has potential value, but is not needed for the feature's current scope.                                                             |
| 不需要同步 | It has no demonstrated relevance, or synchronizing it would introduce unnecessary scope or risk.                                       |
| 已包含     | The commit is already an ancestor of the feature branch.                                                                               |
| 等价已引入 | An equivalent change is already present, supported by patch and code evidence.                                                         |
| 待确认     | Available repository evidence is insufficient to make a reliable decision.                                                             |

For each commit, provide a concrete synchronization recommendation:

- **Rebase:** when the intended operation is to replay the feature branch on the updated upstream base.
- **Merge:** when the updated base should be integrated without rewriting the feature branch history.
- **Cherry-pick:** when a complete, independently applicable commit should be selected.
- **Grouped cherry-pick:** when multiple commits form a dependency chain.
- **Manual port:** when only part of a change is needed or the original patch does not apply safely.
- **No action:** when synchronization is unnecessary or the change is already present.

Do not recommend cherry-picking a prerequisite without its required dependent changes.

For each proposed operation, identify the relevant SHA or SHA sequence and explain any ordering constraints.

Assess risk as `低`, `中`, or `高`. Base this on actual code overlap, interface changes, behavioral differences, dependency relationships, and expected adaptation work.

When a decision depends on assumptions outside the repository, state those assumptions and use `待确认`.

### 8. Form an overall synchronization plan

After every commit has been reviewed, consolidate the per-commit decisions into one recommended plan.

The plan must:

- State whether to rebase, merge, selectively cherry-pick, manually port, or make no changes.
- Identify the exact commits or upstream range involved.
- Respect dependency and ordering constraints.
- Explain why the plan is preferable to the alternatives.
- List significant risks and the tests needed afterward.

Keep the overall plan consistent with the per-commit table.

Do not assume that every commit in the GUP inventory should be cherry-picked. If the intended goal is to catch the feature branch up with the entire base branch, evaluate a rebase or merge of the base as a whole. If only selected upstream changes are needed, evaluate selective synchronization.

### 9. Produce the report

Read `references/report-template.md` and use it for the final response.

The report must be in Chinese and include:

- The repository and branch context.
- The exact GUP base and upstream ref.
- The complete GUP inventory count.
- One table row for every commit in the inventory.
- A clear decision and concrete action for every row.
- The overall synchronization plan.
- Audit completeness and unresolved questions.

Keep the main table concise. Put extended explanations of complex or high-risk commits in a separate section rather than adding more columns.

Do not omit commits to make the report shorter. If the full audit cannot be completed in the available context, report the reviewed and unreviewed counts and mark the audit `PARTIAL`.

## Constraints

This skill performs an audit, not a synchronization.

Allowed operations include fetching upstream and read-only Git inspection.

Do not run:

```bash
git merge
git rebase
git cherry-pick
git reset
git checkout
git switch
git commit
git push
git stash
```

Do not modify tracked or untracked project files. Do not resolve conflicts or alter the index.

Provide commands for the user to review and execute separately. Only perform synchronization in a separate task when the user explicitly requests it.
