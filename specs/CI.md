# One check for every pull request

Each workflow in this repository runs only when its own paths change, so no single check exists
on every pull request, and a rule on `main` that requires one of them blocks every pull request
that does not touch its paths. This spec adds a workflow that runs on every push and reports
one check, `ci`, that passes when every other check on the same commit has passed. With it the
rule on `main` requires `ci`, and any pull request can be set to merge by itself when green.

## Workflow

`.github/workflows/ci.yml`, job `ci`, on every push to any branch.

1. Wait 60 s, so the other workflows' checks for the commit exist.
2. Every 30 s, list the commit's check runs, leaving out `ci` itself.
3. While a check run has not completed, keep waiting.
4. When all have completed on two readings in a row: fail if any concluded other than
   `success`, `skipped` or `neutral`, naming each; pass otherwise, also when there are none.
5. The job's time limit is 150 minutes, above the kernel build's.

The job needs read access to checks only and checks out nothing.

## Repository rule

The ruleset on `main` requires the status check `ci` in place of `build`. It is changed in the
repository settings after this workflow is on `main`.

## Tests

All **unattended**.

1. **No other check.** A push that changes only `specs/` or this workflow: `ci` passes after
   the wait.
2. **A passing check.** A push that starts another workflow: `ci` stays pending until that
   workflow ends and passes when it passed.
3. **A failing check.** A push whose other workflow fails: `ci` fails and names the check.
