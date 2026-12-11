#!/usr/bin/env python3
"""Cognivio runner: plans, builds and verifies spec changes that were queued in Cognivio.

Cognivio cannot run code, so this small program does it. It runs where your code and
your coding agent are (a dev machine or a CI job) and asks Cognivio for work. A change
comes through three times, each a separate agent run:

    plan     read-only: the agent returns a plan and its questions. A person answers and
             approves in Cognivio before anything is built.
    build    the agent implements the change on the branch spec/<change>.
    verify   the tests are run, and a second agent that did not write the code gets the
             spec and the diff and gives a verdict per acceptance criterion. Then the
             pull request is opened with those results.

    export COGNIVIO_API_KEY=ak_...          # a key with write access to the project
    python3 cognivio_runner.py --url https://cognivio.example.com --team <project id> --repo . --test-cmd "./test.sh"

That is the whole setup when the agent is Claude Code: the runner works out the three agent
commands itself, connects the agent to Cognivio, and allows it git and your test command.
Run it with --check first: it tests the key, the project, the repository and the tools it
needs, and says what is missing.

Options worth knowing:

    --check           test the setup and exit, without taking any work
    --test-cmd CMD    how to run the tests on the built branch (run through the shell)
    --junit-xml PATH  where --test-cmd writes JUnit XML; each test then becomes evidence
    --no-push         keep the branch local: no push, no pull request (good for a first try)
    --once            do at most one piece of work, then exit (use this in CI)
    --base BRANCH     branch to start from (default: the repo's current branch)
    --allow TOOL      one more tool the build agent may use, for example 'Bash(npm run lint:*)'.
                      Repeat it as needed.
    --keep-env NAME   pass one environment variable to the agents and the tests although its
                      name looks like a secret. By default they do not get those.

Agents and tests run as you. The runner keeps Claude's file tools inside the checkout and
holds back secret-looking variables, but a test is a program: it can read your files. Use a
machine, container or account that has nothing on it you would not show the code.

For another agent, or full control, give the commands yourself. Each gets its instructions
on standard input:

    --agent-cmd CMD   the agent that builds
    --plan-cmd CMD    the agent that plans, read-only
    --verify-cmd CMD  the agent that verifies, read-only. Point it at a different model than
                      --agent-cmd if you can: the less it shares with the author, the more
                      its verdict is worth.

Only the Python standard library is used. Pull requests are opened with the `gh` or
`glab` command if one is installed; otherwise the branch is pushed and the report says so.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

# Tools the Claude Code preset gives each agent. A headless agent cannot ask for permission:
# anything not listed here is refused, and the agent carries on without it. Reading files is
# not listed on purpose: Claude Code allows it inside the checkout by itself, and naming
# `Read` here would allow it for every file on this machine.
READ_TOOLS = [f"mcp__cognivio__{t}" for t in (
    "prime_context", "get_memory", "search_memory", "get_requirement", "list_requirements", "list_questions")]
# The builder may not record verdicts (it would grade its own work), rewrite the spec it is
# building, or delete docs.
BUILD_TOOLS = ["Bash(git add:*)", "Bash(git commit:*)", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)"] + READ_TOOLS + [
    f"mcp__cognivio__{t}" for t in (
        "list_teams", "read_map", "get_related", "ask_questions", "list_tasks", "claim_task", "complete_task", "release_task",
        "write_memory", "verify_memory", "mark_helpful")]
# Keeps Claude's file tools inside the checkout, whatever the settings of the person running this.
CLAUDE_SETTINGS = {"permissions": {"blockReadsOutsideWorkingDirectories": True, "blockWritesOutsideWorkingDirectories": True}}
CLAUDE_MIN_VERSION = (2, 1, 257)  # the first with those settings
DIFF_LIMIT = 80_000  # characters of diff handed to the verifier


# Environment variables that look like a secret. The code being built has not been reviewed
# yet, so it and its tests do not get them.
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|AUTH(?!OR)", re.I)
BRANCH_NAME = re.compile(r"spec/[A-Za-z0-9][A-Za-z0-9._-]*")


def safe_env(keep: list[str], for_agent: bool = False) -> dict:
    """This process's environment without the secrets. `keep` names the ones to pass on
    anyway. An agent also keeps what it needs to sign in to its own model provider."""
    prefixes: tuple[str, ...] = ()
    if for_agent:
        prefixes = ("ANTHROPIC_", "CLAUDE_")
        for switch, names in (("CLAUDE_CODE_USE_BEDROCK", ("AWS_",)), ("CLAUDE_CODE_USE_VERTEX", ("GOOGLE_", "CLOUDSDK_")), ("CLAUDE_CODE_USE_FOUNDRY", ("AZURE_",))):
            if os.environ.get(switch):
                prefixes += names
    return {k: v for k, v in os.environ.items() if k in keep or not SECRET_NAME.search(k) or (prefixes and k.startswith(prefixes))}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the API key to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


_http = urllib.request.build_opener(_NoRedirect)


class Api:
    def __init__(self, url: str, key: str) -> None:
        self.base = url.rstrip("/") + "/api/v1"
        self.key = key

    def post(self, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            self.base + path, method="POST", data=json.dumps(body or {}).encode(),
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        try:
            with _http.open(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Cognivio answered {e.code}: {e.read().decode(errors='replace')[:300]}") from e


    def get(self, path: str) -> dict:
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.key}"})
        try:
            with _http.open(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Cognivio answered {e.code}: {e.read().decode(errors='replace')[:300]}") from e


class Stop(Exception):
    """A phase cannot go on. The message is what the person reads in Cognivio."""


def git(repo: str, *args: str, check: bool = True) -> str:
    # No hooks: a branch can bring its own (husky and the like), and these commands run with
    # this machine's full environment.
    r = subprocess.run(["git", "-C", repo, "-c", "core.hooksPath=/dev/null", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise Stop(f"git {' '.join(args)} failed: {r.stderr.strip()[:400]}")
    return r.stdout.strip()


def tail(text: str, limit: int = 3500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def run_agent(cmd: str, cwd: str, prompt: str, minutes: int, env: dict) -> str:
    """Start an agent with its instructions on stdin and return what it printed."""
    try:
        run = subprocess.run(shlex.split(cmd), cwd=cwd, input=prompt, capture_output=True, text=True, timeout=minutes * 60, env=env)
    except subprocess.TimeoutExpired as e:
        raise Stop(f"The agent did not finish within {minutes} minutes.") from e
    except FileNotFoundError as e:
        raise Stop(f"Agent command not found: {cmd}") from e
    if run.returncode != 0:
        raise Stop(f"The agent exited with code {run.returncode}.\n{tail(run.stdout or run.stderr)}")
    return run.stdout


# --- Reading what an agent wrote ---


def parse_questions(plan: str) -> list[str]:
    """The lines under the plan's '## Questions' heading, one question each."""
    m = re.search(r"(?im)^#{1,6}\s*questions\s*$", plan)
    if not m:
        return []
    body = plan[m.end():]
    nxt = re.search(r"(?m)^#{1,6}\s", body)
    out = []
    for line in (body[: nxt.start()] if nxt else body).splitlines():
        q = re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", line).strip()
        if len(q) >= 5 and q.lower().rstrip(".") not in ("none", "no questions", "n/a"):
            out.append(q[:2000])
    return out[:20]


def parse_verdicts(answer: str) -> list[dict]:
    """The verdict list from the verifier's answer: the last JSON object in it that has a
    'verdicts' key, fenced or not. Raises Stop when there is none, so a verifier that
    rambled is reported as 'did not run', never as 'found nothing wrong'."""
    candidates = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", answer, flags=re.S)
    start = answer.rfind('{"verdicts"')
    if start != -1:
        candidates.append(answer[start:])
    for raw in reversed(candidates):
        try:
            data, _ = json.JSONDecoder().raw_decode(raw.strip())
        except ValueError:
            continue
        rows = data.get("verdicts") if isinstance(data, dict) else None
        if isinstance(rows, list):
            out = []
            for r in rows:
                if not isinstance(r, dict) or not r.get("key") or r.get("verdict") not in ("satisfied", "contradicted", "unclear"):
                    continue
                test = r.get("test")
                out.append({
                    "key": str(r["key"])[:300], "verdict": r["verdict"],
                    "criterion": (str(r["criterion"])[:2000] if r.get("criterion") else None),
                    "evidence": (str(r["evidence"])[:3500] if r.get("evidence") else None),
                    "files": [str(f)[:300] for f in (r.get("files") or []) if f][:50],
                    "test": (str(test)[:400] if test and str(test).lower() != "null" else None),
                })
            if out:
                return out
    raise Stop("The verifier's answer had no usable verdict list.")


def parse_junit(path: str, root_dir: str | None = None) -> list[dict]:
    """Test outcomes from a JUnit XML file as {test, status, message}.

    pytest writes the module as a dotted name ("tests.test_orders"), while people and
    agents name a test by its file ("tests/test_orders.py::test_x"). When the dotted
    name is a file under `root_dir`, the file form is used, so a test the verifier
    named and the same test in a CI run are recognized as one."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return []
    out = []
    for case in root.iter("testcase"):
        module = case.get("file") or case.get("classname") or ""
        if root_dir and module and "/" not in module:
            parts = module.split(".")
            # "tests.test_orders.TestExport" -> tests/test_orders.py::TestExport. pytest
            # can also put the checkout's own folder name in front, so leading parts
            # that are not a path are dropped.
            found = next(
                (
                    "::".join(["/".join(parts[start:cut]) + ".py", *parts[cut:]])
                    for start in range(len(parts))
                    for cut in range(len(parts), start, -1)
                    if os.path.isfile(os.path.join(root_dir, "/".join(parts[start:cut]) + ".py"))
                ),
                None,
            )
            module = found or module
        name = "::".join(p for p in (module, case.get("name")) if p)
        status, message = "passed", None
        for child in case:
            if child.tag in ("failure", "error"):
                status, message = "failed", (child.get("message") or child.text or "")[:2000]
            elif child.tag == "skipped":
                status = "skipped"
        if name:
            out.append({"test": name[:500], "status": status, "message": message})
    return out[:5000]


# --- The three phases ---


def start_point(repo: str, args: argparse.Namespace) -> tuple[str, str]:
    base = args.base or git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if args.no_push:
        return base, base
    git(repo, "fetch", "--quiet", "origin", base)
    return base, f"origin/{base}"


def branch_of(order: dict) -> str:
    """The branch to work on. It comes from the server and goes into git commands, so
    anything but a plain spec/<name> is refused."""
    branch = str(order.get("branch") or "")
    if not BRANCH_NAME.fullmatch(branch) or ".." in branch or branch.endswith((".", ".lock")):
        raise Stop(f"Refused the branch name {branch!r}: it must be spec/<name>.")
    return branch


def plan_phase(repo: str, wt: str, order: dict, args: argparse.Namespace, env: dict) -> dict:
    _, start = start_point(repo, args)
    git(repo, "worktree", "add", "--quiet", "--detach", wt, start)
    plan = run_agent(args.plan_cmd, wt, order["prompt"], args.timeout, env).strip()
    if git(wt, "status", "--porcelain"):
        raise Stop("The planning agent changed files. It must be read-only: check --plan-cmd.")
    if not plan:
        raise Stop("The planning agent returned nothing.")
    return {"plan": plan[:20_000], "questions": parse_questions(plan)}


def build_phase(repo: str, wt: str, order: dict, args: argparse.Namespace, env: dict) -> dict:
    branch = branch_of(order)
    _, start = start_point(repo, args)
    git(repo, "worktree", "add", "--quiet", "-B", branch, wt, start)
    output = tail(run_agent(args.agent_cmd, wt, order["prompt"], args.timeout, env))
    # Work the agent left uncommitted is committed here, so nothing is lost.
    if git(wt, "status", "--porcelain"):
        git(wt, "add", "-A")
        git(wt, "commit", "--quiet", "-m", f"Build spec change {order['change']}")
    if int(git(wt, "rev-list", "--count", f"{start}..HEAD")) == 0:
        raise Stop(f"The agent made no changes.\n{output}")
    if not args.no_push:
        git(wt, "push", "--quiet", "--force-with-lease", "-u", "origin", branch)
    return {"branch": branch, "commit": git(wt, "rev-parse", "HEAD"), "message": output}


def run_tests(wt: str, args: argparse.Namespace) -> tuple[dict | None, list[dict]]:
    if not args.test_cmd:
        return None, []
    try:
        r = subprocess.run(args.test_cmd, shell=True, cwd=wt, capture_output=True, text=True, timeout=args.timeout * 60, env=safe_env(args.keep_env))
        passed, output = r.returncode == 0, tail((r.stdout or "") + (r.stderr or ""), 3000)
    except subprocess.TimeoutExpired:
        passed, output = False, f"The tests did not finish within {args.timeout} minutes."
    results = parse_junit(os.path.join(wt, args.junit_xml), wt) if args.junit_xml else []
    return {"command": args.test_cmd[:500], "passed": passed, "output": output}, results


def open_pull_request(wt: str, branch: str, base: str, order: dict, report: dict) -> str | None:
    """Open a pull request with whichever host command is installed. Returns its URL,
    or None when neither is available or the command fails."""
    counts: dict[str, int] = {}
    for v in report.get("verdicts", []):
        counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
    lines = [f"Built from the spec change `{order['change']}` in Cognivio.", "", "**Requirements**"]
    lines += [f"- {r.get('key') or r['title']}" for r in order["requirements"]]
    lines += ["", "**Checked by a second agent that did not write this code**"]
    if report.get("verifyError"):
        lines.append(f"- The check did not run: {report['verifyError']}")
    else:
        lines.append("- " + (", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no verdicts"))
        lines += [f"- Contradicted: {v['key']}: {v.get('criterion') or ''} ({v.get('evidence') or 'no detail'})" for v in report["verdicts"] if v["verdict"] == "contradicted"]
    if report.get("tests"):
        lines += ["", f"**Tests** (`{report['tests']['command']}`): {'passed' if report['tests']['passed'] else 'FAILED'}"]
    title, body = f"{order['title']} (spec: {order['change']})", "\n".join(lines)
    if shutil.which("gh"):
        cmd = ["gh", "pr", "create", "--head", branch, "--base", base, "--title", title, "--body", body]
    elif shutil.which("glab"):
        cmd = ["glab", "mr", "create", "--source-branch", branch, "--target-branch", base, "--title", title, "--description", body, "--yes"]
    else:
        return None
    r = subprocess.run(cmd, cwd=wt, capture_output=True, text=True)
    urls = [w for w in (r.stdout + " " + r.stderr).split() if w.startswith("http")]
    return urls[-1] if r.returncode == 0 and urls else None


def verify_phase(repo: str, wt: str, order: dict, args: argparse.Namespace, env: dict) -> dict:
    branch = branch_of(order)
    base, start = start_point(repo, args)
    if not args.no_push:
        git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    git(repo, "worktree", "add", "--quiet", "--detach", wt, branch if args.no_push else f"origin/{branch}")
    files = [f for f in git(wt, "diff", "--name-only", f"{start}...HEAD").splitlines() if f]
    diff = git(wt, "diff", f"{start}...HEAD")
    if not diff:
        raise Stop(f"Branch {branch} has no changes against {base}.")
    report: dict = {"branch": branch, "commit": git(wt, "rev-parse", "HEAD"), "changedFiles": files[:2000], "verdicts": []}

    tests, results = run_tests(wt, args)
    if tests:
        report["tests"], report["testResults"] = tests, results
    git(wt, "checkout", "--quiet", "--", ".", check=False)  # drop anything the test run rewrote

    shown = diff if len(diff) <= DIFF_LIMIT else diff[:DIFF_LIMIT] + f"\n… (diff cut at {DIFF_LIMIT} characters; read the files for the rest)"
    prompt = f"{order['prompt']}\n\n# Changed files\n\n" + "\n".join(f"- {f}" for f in files) + f"\n\n# The diff\n\n```diff\n{shown}\n```\n"
    try:
        report["verdicts"] = parse_verdicts(run_agent(args.verify_cmd, wt, prompt, args.timeout, env))
    except Stop as e:
        # A verifier that failed must not look like a clean bill of health.
        report["verifyError"] = str(e)[:2000]

    tests_ok = not tests or tests["passed"]
    if args.no_push:
        report["message"] = f"Branch {branch} is ready locally (not pushed)."
    elif tests_ok:
        report["prUrl"] = open_pull_request(wt, branch, base, order, report)
        if not report["prUrl"]:
            report["message"] = f"Branch {branch} is pushed. Open the pull request by hand (no gh or glab command here, or it failed)."
    return report


PHASES = {"plan": plan_phase, "build": build_phase, "verify": verify_phase}


def work(repo: str, order: dict, args: argparse.Namespace) -> dict:
    """Run one work order and return the report for Cognivio."""
    wt = tempfile.mkdtemp(prefix=f"cognivio-{order['phase']}-")
    os.rmdir(wt)  # git worktree wants to create it
    env = {**safe_env(args.keep_env, for_agent=True), "COGNIVIO_CHANGE": order["change"], "COGNIVIO_TEAM": order["teamId"], "COGNIVIO_PHASE": order["phase"]}
    try:
        return {"outcome": "ok", **PHASES[order["phase"]](repo, wt, order, args, env)}
    except Stop as e:
        return {"outcome": "failed", "message": str(e)[:4000]}
    finally:
        git(repo, "worktree", "remove", "--force", wt, check=False)
        shutil.rmtree(wt, ignore_errors=True)


# --- The Claude Code preset, and the setup check ---


def claude_preset(args: argparse.Namespace, key: str, workdir: str) -> None:
    """Fill in the agent commands the user did not give, for Claude Code.

    Writes a small MCP config so the agent can reach Cognivio, and only Cognivio
    (--strict-mcp-config keeps out the MCP servers of whoever runs the runner). The planner
    and the verifier get reading tools. The builder also gets git and the test command.
    Plan mode is not used for the read-only runs: it blocks the Cognivio tools as well."""
    cfg = os.path.join(workdir, "cognivio-mcp.json")
    with open(os.open(cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump({"mcpServers": {"cognivio": {"type": "http", "url": args.url.rstrip("/") + "/mcp",
                                                  "headers": {"Authorization": f"Bearer {key}"}}}}, f)
    mcp = f"--strict-mcp-config --mcp-config {shlex.quote(cfg)}"
    quote = lambda tools: " ".join(shlex.quote(t) for t in tools)  # noqa: E731
    limits = f"--settings {shlex.quote(json.dumps(CLAUDE_SETTINGS))}"
    readonly = f"claude -p {mcp} {limits} --tools Read,Grep,Glob --allowedTools {quote(READ_TOOLS)}"
    build_tools = list(BUILD_TOOLS) + list(args.allow or [])
    if args.test_cmd:
        build_tools.append(f"Bash({args.test_cmd.strip()}:*)")
        first = args.test_cmd.split()[0]
        if first != args.test_cmd.strip():
            build_tools.append(f"Bash({first}:*)")
    args.plan_cmd = args.plan_cmd or readonly
    # The verifier reads a branch nobody has reviewed: that branch's own Claude settings
    # (hooks above all) are not loaded.
    args.verify_cmd = args.verify_cmd or (args.plan_cmd if args.plan_cmd != readonly else readonly.replace("claude -p", "claude -p --setting-sources user", 1))
    args.agent_cmd = args.agent_cmd or f"claude -p {mcp} {limits} --permission-mode acceptEdits --allowedTools {quote(build_tools)}"


def check_setup(api: Api, args: argparse.Namespace, repo: str) -> bool:
    """Test everything the runner needs and print one line per item. Returns True when
    nothing that blocks work is missing."""
    ok = True

    def line(good: bool | None, text: str, fix: str = "") -> None:
        nonlocal ok
        mark = "ok  " if good else ("note" if good is None else "FAIL")
        print(f"  [{mark}] {text}" + (f"\n         {fix}" if fix and not good else ""), flush=True)
        if good is False:
            ok = False

    print(f"Checking the setup for {args.url}, project {args.team}", flush=True)
    try:
        who = api.get("/whoami")
        scopes = who.get("scopes") or []
        line("memory:write" in scopes or "spec:write" in scopes, f"The key works ({who.get('keyName') or 'key'}) and can write",
             "Create a key with read and write access under Agents in Cognivio.")
    except (RuntimeError, OSError) as e:
        line(False, "The key works", f"{e}. Check COGNIVIO_API_KEY and --url.")
        return False
    try:
        api.get(f"/teams/{args.team}/requirements?limit=1")
        line(True, "The project exists and spec driven development is on")
    except RuntimeError as e:
        hint = "Turn it on under Settings in Cognivio." if "409" in str(e) else "Check --team: it is the project id shown under Spec, Setup."
        line(False, "The project exists and spec driven development is on", f"{e} {hint}")
    try:
        git(repo, "rev-parse", "--git-dir")
        line(True, f"{repo} is a git repository")
    except Stop:
        line(False, f"{repo} is a git repository", "Point --repo at a checkout of your code.")
        return False
    has_origin = bool(git(repo, "remote", "get-url", "origin", check=False))
    if args.no_push:
        line(None, "--no-push is set: branches stay on this machine and no pull request is opened")
    else:
        line(has_origin, "The repository has a remote called origin", "Add one, or use --no-push to keep branches local.")
        line(True if (shutil.which("gh") or shutil.which("glab")) else None,
             "gh or glab is installed, to open pull requests" if (shutil.which("gh") or shutil.which("glab"))
             else "Neither gh nor glab is installed: branches will be pushed, and you open the pull request by hand")
    for label, cmd in (("plan", args.plan_cmd), ("build", args.agent_cmd), ("verify", args.verify_cmd)):
        exe = shlex.split(cmd)[0]
        line(bool(shutil.which(exe)) or os.path.isfile(exe), f"The {label} agent command is installed ({exe})",
             "Install Claude Code and sign in (https://claude.com/claude-code), or give your own command.")
    if any(shlex.split(c)[0] == "claude" for c in (args.plan_cmd, args.agent_cmd, args.verify_cmd)) and shutil.which("claude"):
        try:
            shown = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=30).stdout
        except subprocess.TimeoutExpired:
            shown = ""
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", shown)
        need = ".".join(map(str, CLAUDE_MIN_VERSION))
        line(bool(found) and tuple(map(int, found.groups())) >= CLAUDE_MIN_VERSION,
             f"Claude Code is version {need} or newer, which can keep agents inside the checkout", "Run: claude update")
    if args.url.startswith("http://") and not re.match(r"http://(localhost|127\.0\.0\.1)(:|/|$)", args.url):
        line(None, "--url is not https: the API key travels unencrypted")
    line(True if args.test_cmd else None, f"Tests will run with: {args.test_cmd}" if args.test_cmd
         else "No --test-cmd: builds will not be tested before review. Add --test-cmd \"<your test command>\".")
    print("The setup is ready." if ok else "Fix the lines marked FAIL, then run --check again.", flush=True)
    return ok


def main() -> int:
    p = argparse.ArgumentParser(description="Plan, build and verify spec changes queued in Cognivio.")
    # No default address: the key must only ever go to the server the person names.
    p.add_argument("--url", default=os.environ.get("COGNIVIO_URL"),
                   help="Address of your Cognivio server, or set COGNIVIO_URL.")
    p.add_argument("--team", required=True, help="project id (list_teams shows it)")
    p.add_argument("--repo", default=".", help="path to a checkout of the project's repository")
    p.add_argument("--agent-cmd", default=os.environ.get("COGNIVIO_AGENT_CMD"))
    p.add_argument("--plan-cmd", default=os.environ.get("COGNIVIO_PLAN_CMD"))
    p.add_argument("--verify-cmd", default=os.environ.get("COGNIVIO_VERIFY_CMD"))
    p.add_argument("--allow", action="append", help="one more tool the build agent may use (Claude Code preset)")
    p.add_argument("--keep-env", action="append", default=[], metavar="NAME",
                   help="pass this environment variable to agents and tests although its name looks like a secret")
    p.add_argument("--check", action="store_true", help="test the setup and exit")
    p.add_argument("--test-cmd", default=os.environ.get("COGNIVIO_TEST_CMD"))
    p.add_argument("--junit-xml", default=None)
    p.add_argument("--base", default=None)
    p.add_argument("--interval", type=int, default=30, help="seconds between checks when idle")
    p.add_argument("--timeout", type=int, default=45, help="minutes one agent run or test run may take")
    p.add_argument("--once", action="store_true")
    p.add_argument("--no-push", action="store_true")
    args = p.parse_args()
    key = os.environ.get("COGNIVIO_API_KEY", "")
    if not key:
        print("Set COGNIVIO_API_KEY to a key with write access to the project.", file=sys.stderr)
        return 2
    if not args.url:
        print("Pass --url with the address of your Cognivio server, or set COGNIVIO_URL.", file=sys.stderr)
        return 2
    repo = os.path.abspath(args.repo)
    api = Api(args.url, key)
    workdir = tempfile.mkdtemp(prefix="cognivio-runner-")
    try:
        claude_preset(args, key, workdir)
        if not check_setup(api, args, repo):
            return 2
        if args.check:
            return 0
        return serve(api, args, repo)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def serve(api: Api, args: argparse.Namespace, repo: str) -> int:
    # Sent with every check-in, so the Setup page in Cognivio can show how this runner is set up.
    about = {"noPush": bool(args.no_push), "tests": bool(args.test_cmd), "once": bool(args.once)}
    print(f"Watching {args.url} for work in {repo}. Leave this running.", flush=True)
    while True:
        order = api.post(f"/teams/{args.team}/builds/claim", {"runner": about})["build"]
        if order is None:
            if args.once:
                print("Nothing is queued.")
                return 0
            time.sleep(args.interval)
            continue
        print(f"{order['phase']}: {order['change']} ({order['title']})", flush=True)
        report = work(repo, order, args)
        state = api.post(f"/teams/{args.team}/changes/{order['change']}/build/report", {"runId": order["runId"], **report})["build"]["state"]
        print(f"  -> {state}" + (f" {report['prUrl']}" if report.get("prUrl") else ""), flush=True)
        if args.once:
            return 0 if report["outcome"] == "ok" and state != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
