# Stacked PRs

A stack is a linear chain of PRs in one repository: the bottom PR targets the base branch, each other PR targets the branch of the PR below it. Two kinds exist; never mix their update rules.

## Detect the kind

`gh api graphql -f query='{ repository(owner:"<o>",name:"<r>"){ pullRequest(number:<n>){ baseRefName stack { number size baseRefName } } } }'` — non-null `stack` → **native**; null with `baseRefName` ≠ the default branch → **manual**. Locally, `gh stack view --json` (exit 2 = branch not in a local stack). For a published PR, an absent local stack or a failed GitHub lookup does not prove it is manual. Verify membership before merging into the branch.

## Choosing

New stacks are **native** ([GitHub stacked PRs](https://docs.github.com/en/pull-requests/get-started/about-stacked-prs), `gh extension install github/gh-stack`). Use **manual** only where native is unavailable: forks, GitHub Enterprise Server, exit code 9 (stacked PRs unavailable), or a non-linear (tree) dependency. Existing manual stacks stay manual unless the user asks to convert them (`gh stack link <pr>...`, linear history required).

## Native stacks

Follow the upstream agent skill ([gh-stack SKILL.md](https://github.com/github/gh-stack/blob/main/skills/gh-stack/SKILL.md)): non-interactive forms only (`view --json`, `link`, `init <branch>...`, `add <branch>`, `checkout <target>`, `up`/`down`/`top`/`bottom`; never `modify`, `switch`, or `gh pr merge` on a stack), state from `--json` and exit codes, and each change committed on the layer that owns it.

- **Linear history is mandatory.** Never create merge commits on a native-stack branch. Integrate worker commits by cherry-pick or fast-forward. Per Safety Rule 2, the coordinator has standing approval for `--force-with-lease` on these feature branches using the remote tip checked before rewriting. Trunk and protected refs are forbidden. Retargeting, unstacking, and merging remain user-only.
- **Creating PRs**: review locally against the parent and push the finished layer alone per the publish steps below, `gh pr create --draft --base <parent>`, then `gh stack link <stack-number> <pr>` (new stack: `gh stack link --base <trunk> <pr>...`, bottom to top — without `--base` it retargets the bottom PR to the default branch). Link PRs already targeting the intended bases. Pass PR numbers only — branch arguments, like `gh stack submit`, push every layer.
- **Before rewriting**: fetch and record the remote layer tip as `<checked-tip>`. Keep stack worktrees clean and idle. Start with all remote work accounted for. Fast-forward if behind, reconcile divergence without merging, and stop if any remote changes cannot be accounted for. A new layer has no remote tip.
- **Update a linear layer**: rebase it alone when its verified old parent differs from the fetched immediate base (trunk for the bottom layer). Use `git rebase --no-rebase-merges --committer-date-is-author-date --onto <remote>/<parent> <old-parent> <branch>`. Verify `<old-parent>` is the incorporated parent commit and an ancestor of the layer. Start from `git merge-base --fork-point <remote>/<parent> <branch>`, or the previous parent PR's last head after GitHub retargets the layer following that parent's merge. Stop if the boundary is uncertain or the old base was deleted without merging.
- **Repair a layer with merge commits**: save its tip in a local backup ref. Verify the last parent commit incorporated in that tip, including any parent merged into it. Save the layer's net patch with `git diff --binary --full-index <incorporated-parent> <saved-tip>`. From the freshly fetched parent, rebuild the layer on a temporary branch with `git apply --3way --index <patch>`. Resolve conflicts and commit the net changes, preserving layer-owned changes made in merge commits. Verify the rebuilt diff against the saved layer, including its conflict resolutions, before moving the layer branch to the rebuilt tip. If the boundary or intended changes cannot be verified, keep the backup and stop.
- **Publish**: require the fetched parent to be an ancestor and `git log --merges <remote>/<parent>..<branch>` to be empty. Complete the pre-push review and other gates. Use plain push for new and fast-forward layers. For rewritten layers use `git push --force-with-lease=refs/heads/<branch>:<checked-tip> <remote> <branch>:refs/heads/<branch>`. If the lease fails, fetch and reconcile the new work before reviewing and trying again. Never use `gh stack sync` or `gh stack push`, which can refresh the lease from an unchecked fetch.
- **Cascade** only when `view --json` reports `needsRebase` before a merge, or on user request. Work bottom to top: update, review, fix, and push each layer before taking its published tip into the next.
- **Rebase conflicts**: resolve, stage the affected files, then use `git rebase --continue`. If unresolvable, run `git rebase --abort` and report.
- **Merging** is user-only (Safety Rule 8): `gh stack merge <bottom-pr> --yes`; the PRs above retarget automatically, then reconcile the next one per `git-and-github` § Readiness. Merging an upper layer lands it with every unmerged layer below, each needing approval and passing checks; drafts cannot merge.
- **Restructuring** (reorder, remove a layer) is user-only: `gh stack unstack`, then `gh stack init`.

## Manual stacks

The `git-and-github` § Before Every Push gate's base is the parent branch, merged in only when the stacked PR is pushed for its own changes. Never cascade a parent change up the stack: the bottom PR merges first, then the next PR is updated from the base branch, and so on up. Agents never merge a parent into a stacked branch on their own; the coordinator resets such a stray merge to the branch's pushed head when it holds no other unpushed work. Retargeting and unstacking are user-only (Safety Rule 8).
