# Verifying the automation pin

Both workflows call `groovemap-music/automation` at `@<40-hex commit> # vX.Y.Z`. Nothing in GitHub
ties that comment to the SHA: a pull request could pin an unreleased commit, or a commit from a
fork (GitHub resolves a `uses:` SHA across the whole fork network), behind a plausible version.
The pin is trusted only when its SHA equals the commit that `refs/tags/vX.Y.Z` peels to in
`groovemap-music/automation`'s own refs. The SHA itself is never resolved, because that succeeds
for fork commits too. Background: `docs/interfaces.md`, "Verifying that a pin is the release it
names", in `groovemap-music/automation`.

[`scripts/verify-automation-pin.py`](../scripts/verify-automation-pin.py) does both halves with the
standard library only:

- **Offline parse** (`just check`, through `scripts/check-repository.py`, no network). Every line
  that names `groovemap-music/automation`, in any case, must be exactly
  `uses: groovemap-music/automation/.github/workflows/<name>.yml@<40 lowercase hex> # vX.Y.Z`.
  Anything that could hide a reference from line matching is an error: any backslash, a bare CR or
  other line separator, tab indentation, complex `?` keys, and quoted, flow, anchored, aliased or
  tagged `uses:` values. Whitespace is `[ \t]`, never `\s`.
- **Tag binding** (`--verify`, needs the network). It runs
  `git ls-remote https://github.com/groovemap-music/automation.git refs/tags/vX.Y.Z 'refs/tags/vX.Y.Z^{}'`
  and requires the `^{}` line (annotated tag) or the direct line (lightweight tag) to equal the
  pinned SHA. A missing tag, a different SHA, or any unexpected output fails.

Where it runs:

1. **`just hygiene --fetch`** (part of `just setup`) verifies every pin before it fetches anything,
   fetches only the verified `reusable-ci.yml` SHA, and checks that `FETCH_HEAD` is that SHA.
2. **The `Automation pin` CI job** (`automation-pin` in `.github/workflows/ci.yml`) runs
   `python3 -I -B scripts/verify-automation-pin.py --verify` on the runner's own python3. It is a
   plain `runs-on` job beside the reusable `required` job, not inside it, with `contents: read`, no
   secrets, and `actions/checkout` as its only action (`persist-credentials: false`). It is never
   routed through `check-command` or `setup-command`, because the pinned reusable workflow decides
   whether those run, and an impostor commit could skip them.

## Required check (repository ruleset)

`Automation pin` must be a **required status check** in the repository ruleset for `main`, next to
the reusable job's required result. That is a repository setting and is made by the operator, not by
this change. Until it is required, a pull request can merge with a failing pin check.

`.github/CODEOWNERS` names `/.github/workflows/` and `/scripts/verify-automation-pin.py`, so
weakening the job or the verifier needs the owners' review. Enable "Require review from Code
Owners" in the same ruleset for that to bind.

## Bumping the pin

Dependabot moves the SHA and the comment together. The job passes once the new SHA is the commit
the new tag names. If it fails on a bump, the comment or the SHA is wrong: do not edit the check.
