# Cognivio runner

Cognivio cannot run code. This runner does: it takes spec changes that were queued in
Cognivio and has a coding agent plan, build and verify them in your repository.

It is one Python file with no dependencies. Run it on a dev machine or as a CI job.

## What it does

A change comes through three times. Each time is a separate agent run.

| Phase | What the agent may do | What comes back to Cognivio |
|---|---|---|
| plan | Read only | A plan and questions. A person answers and approves before anything is built. |
| build | Edit, run tests, commit | A branch `spec/<change>` |
| verify | Read only. A second agent that did not write the code. | A verdict per acceptance criterion, the test results, and a pull request |

## Run it

```
export COGNIVIO_API_KEY=ak_...   # a key with write access to the project
python3 cognivio_runner.py --url https://cognivio.example.com --team <project id> --repo . --test-cmd "./test.sh" --check
```

`--check` tests the key, the project, the repository and the tools, prints what is missing,
and starts nothing. When it says the setup is ready, run the same command without `--check`
and leave it running.

- `--no-push` keeps the branch local and opens no pull request. Use it for a first try.
- `--once` does one piece of work and exits, which is what a CI job wants.

In Cognivio, the Runner card under Spec, Setup shows these commands with your project filled
in, and whether a runner is connected.

## What the runner sets up for Claude Code

With no agent commands given, the runner builds them itself:

- It writes a small MCP config so the agent can reach Cognivio, and only Cognivio. Without
  `--strict-mcp-config` the agent would also load the MCP servers of whoever runs the runner,
  and could write to the wrong Cognivio project.
- The plan and verify agents may read: `Read`, `Grep`, `Glob` and the Cognivio read tools.
  They are denied `Edit`, `Write` and `Bash`. Plan mode is not used, because it also blocks
  the Cognivio tools.
- The build agent may also run `git add`, `git commit`, `git status`, `git diff`, `git log`
  and your `--test-cmd`.

A headless agent cannot ask for permission. Anything not allowed is refused, and the agent
carries on without it. If it needs another command, add `--allow 'Bash(npm run lint:*)'`.

## Another agent

Pass `--agent-cmd`, `--plan-cmd` and `--verify-cmd` yourself. Each command gets its
instructions on standard input and must print its answer. Point `--verify-cmd` at a different
model than `--agent-cmd` if you can: the less the verifier shares with the author, the more
its verdict is worth.

## Tests

With `--test-cmd`, the tests run on the built branch before the pull request opens. If they
fail, no pull request is opened and the change is marked failed.

With `--junit-xml`, each test also becomes evidence in Cognivio. A test is matched to a
requirement when the requirement cites it (the verifier adds these by itself) or when the
requirement key is in the test name.

## When something goes wrong

Every failure is reported back to the change in Cognivio with the reason: the agent
command was not found, it timed out (`--timeout`, in minutes), it made no changes, the
planner edited a file, or the verifier's answer had no verdict list. A verifier that
failed is shown as "the independent check did not run", never as a pass.

A runner that dies loses its claim after two hours, and another runner can take the change.
