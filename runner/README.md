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
- The plan and verify agents have `Read`, `Grep` and `Glob`, plus the Cognivio read tools.
  They have no tool that edits files or runs commands. Plan mode is not used, because it also
  blocks the Cognivio tools.
- Claude's file tools are kept inside the checkout. This needs Claude Code 2.1.257 or newer,
  and `--check` tells you if yours is older.
- The build agent may also run `git add`, `git commit`, `git status`, `git diff`, `git log`
  and your `--test-cmd`. It cannot record verdicts, change the spec or delete docs in Cognivio.

A headless agent cannot ask for permission. Anything not allowed is refused, and the agent
carries on without it. If it needs another command, add `--allow 'Bash(npm run lint:*)'`.

## What it protects, and what it does not

- Agents and tests do not get environment variables whose names look like a secret (`TOKEN`,
  `SECRET`, `PASSWORD`, `API_KEY` and so on), including the Cognivio key. If your tests need
  one, pass it with `--keep-env NAME`.
- The runner only works on branches called `spec/<name>`, and its own git commands run
  without git hooks.
- A build only starts on the text a person approved. If the spec changed since, the change is
  marked failed and needs a new plan.

Agents and tests still run as you, and a test is a program: it can read your files. Run this
on a machine, in a container or under an account that has nothing on it you would mind the
built code seeing.

## Another agent

Pass `--agent-cmd`, `--plan-cmd` and `--verify-cmd` yourself. Restricting what they may read
and run is then up to you, and an API key they need must be passed with `--keep-env`. Each command gets its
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
