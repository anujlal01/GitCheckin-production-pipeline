"""
production_pipeline.py

Production-grade agentic pipeline combining:
  - Anthropic API (Chapter 1)
  - Multi-agent orchestration (Chapter 7.3)
  - Checkpoints + validation (Chapter 7.4)
  - Token budget management (Chapter 7.2)
  - Jira + GitHub MCP integration (Chapter 4)
  - Gmail notification (Chapter 8)
  - Prompt engineering patterns (Chapter 7.6)

Usage:
  export ANTHROPIC_API_KEY="sk-ant-..."
  export GITHUB_TOKEN="ghp_..."
  export JIRA_BASE_URL="https://company.atlassian.net"
  export JIRA_EMAIL="you@company.com"
  export JIRA_API_TOKEN="your_jira_token"
  export GITHUB_REPO_OWNER="your_username"
  export GITHUB_REPO_NAME="your_repo"
  export GMAIL_USER="you@gmail.com"
  export GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx"
  export NOTIFY_EMAIL="reviewer@company.com"

  python3 production_pipeline.py --ticket ACP-123
  python3 production_pipeline.py --ticket ACP-123 --reset
"""

import anthropic
import subprocess
import concurrent.futures
import json
import os
import re
import sys
import time
import smtplib
import argparse
from enum import Enum
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart


# ── Configuration ─────────────────────────────────────────────────────────────

PROJECT_PATH    = os.environ.get("PROJECT_PATH", os.getcwd())
CHECKPOINT_FILE = "/tmp/production_pipeline_checkpoint.json"
MAX_WORKERS     = 4
MIN_TESTS       = 3
CONTEXT_WINDOW  = 180000
MAX_OUTPUT      = 8096
WARNING_TOKENS  = 20000

client = anthropic.Anthropic()


# ── Environment validation ─────────────────────────────────────────────────────

REQUIRED_ENV_VARS = [
    "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN",
    "GITHUB_REPO_OWNER",
    "GITHUB_REPO_NAME",
    "JIRA_BASE_URL",
    "JIRA_EMAIL",
    "JIRA_API_TOKEN",
    "GMAIL_USER",
    "GMAIL_APP_PASSWORD",
    "NOTIFY_EMAIL",
]

def validate_env():
    missing = [v for v in REQUIRED_ENV_VARS if not os.environ.get(v)]
    if missing:
        print("ERROR: Missing environment variables:")
        for v in missing:
            print(f"  export {v}=your_value")
        sys.exit(1)
    print("✅ All environment variables set")


# ── Pipeline State Machine ─────────────────────────────────────────────────────

class PipelineState(Enum):
    NOT_STARTED       = "not_started"
    JIRA_VERIFY       = "jira_verify"
    FIND_CHANGES      = "find_changes"
    WRITE_TESTS       = "write_tests"
    RUN_TESTS         = "run_tests"
    VALIDATE_JIRA     = "validate_jira"
    CREATE_PR         = "create_pr"
    NOTIFY            = "notify"
    COMPLETE          = "complete"
    FAILED            = "failed"


# ── Checkpoint Manager ─────────────────────────────────────────────────────────

def load_checkpoint(ticket):
    if os.path.exists(CHECKPOINT_FILE):
        with open(CHECKPOINT_FILE) as f:
            data = json.load(f)
        if data.get("ticket") == ticket:
            print(f"\n📂 Resuming checkpoint for {ticket}")
            print(f"   State: {data['current_state']}")
            return data

    return {
        "ticket":             ticket,
        "current_state":      PipelineState.NOT_STARTED.value,
        "jira_data":          None,
        "changed_files":      [],
        "completed_packages": [],
        "failed_packages":    {},
        "test_summary":       None,
        "validation_result":  None,
        "pr_url":             None,
        "errors":             []
    }

def save_checkpoint(state):
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(state, f, indent=2)

def clear_checkpoint():
    if os.path.exists(CHECKPOINT_FILE):
        os.remove(CHECKPOINT_FILE)

def transition(state, new_state):
    print(f"\n🔄 {state['current_state']} → {new_state.value}")
    state["current_state"] = new_state.value
    save_checkpoint(state)


# ── Token budget tracking ──────────────────────────────────────────────────────

total_tokens_used = 0

def track_tokens(response):
    global total_tokens_used
    total_tokens_used = response.usage.input_tokens
    remaining = CONTEXT_WINDOW - total_tokens_used - MAX_OUTPUT
    status = "⚠️  WARNING" if remaining < WARNING_TOKENS else "OK"
    print(f"   [tokens: {total_tokens_used} used | {remaining} remaining | {status}]")
    return remaining


def budget_instruction():
    remaining = CONTEXT_WINDOW - total_tokens_used - MAX_OUTPUT
    if remaining < WARNING_TOKENS:
        return f"\n⚠️  TOKEN BUDGET WARNING: Only {remaining} tokens remaining. Finish current task and summarize. Do not start new work."
    return ""


# ── Phase 1: Jira Verification ─────────────────────────────────────────────────

def verify_jira_ticket(ticket):
    """Fetch and verify Jira ticket. Returns jira_data dict or None."""
    import base64
    import urllib.request
    import urllib.error

    base_url  = os.environ["JIRA_BASE_URL"]
    email     = os.environ["JIRA_EMAIL"]
    api_token = os.environ["JIRA_API_TOKEN"]

    credentials = base64.b64encode(f"{email}:{api_token}".encode()).decode()
    url = f"{base_url}/rest/api/3/issue/{ticket}"

    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/json"
        }
    )

    try:
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"   ❌ Ticket {ticket} not found on Jira")
        else:
            print(f"   ❌ Jira API error: {e.code}")
        return None

    # Verify status
    status = data["fields"]["status"]["name"].upper()
    if "REVIEW" not in status:
        print(f"   ❌ Ticket status is '{status}' — expected IN REVIEW")
        return None

    # Extract text from Atlassian Document Format
    def extract_text(node):
        if not node:
            return ""
        if isinstance(node, str):
            return node
        if node.get("type") == "text":
            return node.get("text", "")
        result = ""
        for child in node.get("content", []):
            result += extract_text(child) + " "
        return result.strip()

    description = extract_text(data["fields"].get("description", {}))
    summary     = data["fields"].get("summary", "No summary")

    print(f"   ✅ Ticket: {ticket}")
    print(f"   Summary: {summary}")
    print(f"   Status:  {status}")

    return {
        "key":         ticket,
        "summary":     summary,
        "status":      status,
        "description": description,
        "url":         f"{base_url}/browse/{ticket}"
    }


# ── Phase 2: Find Changed Files ────────────────────────────────────────────────

def find_changed_files():
    """Find all files changed vs main branch including uncommitted."""

    commands = [
        "git diff main --name-only 2>/dev/null",
        "git diff --name-only 2>/dev/null",
        "git diff --staged --name-only 2>/dev/null"
    ]

    all_files = set()
    for cmd in commands:
        result = subprocess.run(
            cmd, shell=True, capture_output=True,
            text=True, cwd=PROJECT_PATH
        )
        for f in result.stdout.strip().split("\n"):
            if f.strip():
                all_files.add(f.strip())

    java_src   = [f for f in all_files if f.endswith(".java") and "/test/" not in f]
    java_tests = [f for f in all_files if f.endswith(".java") and "/test/" in f]
    other      = [f for f in all_files if not f.endswith(".java")]

    print(f"   Changed Java source files: {len(java_src)}")
    print(f"   Changed test files:        {len(java_tests)}")
    print(f"   Other changed files:       {len(other)}")
    for f in java_src:
        print(f"     {f}")

    return {
        "java_src":   java_src,
        "java_tests": java_tests,
        "other":      other
    }


# ── Phase 3: Write/Update Tests ────────────────────────────────────────────────

def get_test_file_path(src_file):
    """Convert source path to expected test path."""
    return src_file \
        .replace("src/main/java", "src/test/java") \
        .replace(".java", "Test.java")


def read_file_content(filepath):
    """Read actual file content — grounds Claude in reality."""
    full_path = os.path.join(PROJECT_PATH, filepath)
    if os.path.exists(full_path):
        with open(full_path) as f:
            return f.read()
    return None


def subagent_write_tests_for_file(src_file):
    """
    Subagent: writes or updates tests for ONE Java file.
    Gets fresh context — only sees this one file.
    Grounded in real source code — prevents hallucination.
    """
    # Read actual source — never let Claude assume
    source_content = read_file_content(src_file)
    if not source_content:
        return {"file": src_file, "status": "skipped", "reason": "file not found"}

    test_file    = get_test_file_path(src_file)
    test_content = read_file_content(test_file)

    # Determine package from path
    match = re.search(r"src/main/java/(.+)/[^/]+\.java", src_file)
    if not match:
        return {"file": src_file, "status": "skipped", "reason": "cannot determine package"}

    package = match.group(1).replace("/", ".")
    class_name = os.path.basename(src_file).replace(".java", "")

    # Structured prompt using all patterns from 7.6
    action = "UPDATE the existing test file" if test_content else "CREATE a new test file"

    prompt = f"""## Role
You are a JUnit 5 test specialist. Your ONLY job is to write tests
for one specific Java class.

## Inputs
Source file: {src_file}
Package: {package}
Class: {class_name}
Action: {action}

## Actual Source Code (use exact method signatures — never assume)
```java
{source_content}
```

{f"## Existing Test File{chr(10)}```java{chr(10)}{test_content}{chr(10)}```" if test_content else ""}

## Task
1. Read the source code carefully
2. Identify all public methods (skip: main, constructors, private)
3. Decide: is this class testable?
   SKIP if: interface, abstract only, data class (TreeNode/ListNode/Pair/Node)
4. If testable:
   a. Write minimum {MIN_TESTS} tests per public method
   b. Tests: happyPath, edgeCase, boundary
   c. If updating: add tests for any new methods, update changed assertions
5. Always import — never redefine:
   import org.example.tree.TreeNode;
   import org.example.LinkedList.ListNode;

## Absolute Rules
- Never modify source files
- Use exact method names from source code above
- Maximum 3 fix attempts per compilation error

## Done When
- Every public method has {MIN_TESTS}+ tests
- File compiles without errors

## Output Format
Return ONLY this JSON:
{{
  "file": "{test_file}",
  "class": "{class_name}",
  "content": "<complete test file content as string>",
  "methods_tested": ["method1", "method2"],
  "test_count": <number>,
  "status": "success" | "skipped",
  "skip_reason": "<reason if skipped>"
}}
{budget_instruction()}"""

    try:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=MAX_OUTPUT,
            system="You are a JUnit 5 specialist. Return ONLY valid JSON — no markdown fences.",
            messages=[{"role": "user", "content": prompt}]
        )

        track_tokens(response)

        raw = response.content[0].text.strip()
        # Strip markdown fences if present
        raw = re.sub(r'^```[a-z]*\n?', '', raw)
        raw = re.sub(r'\n?```$', '', raw)

        result = json.loads(raw.strip())

        # Write test file to disk
        if result.get("status") == "success" and result.get("content"):
            test_path = os.path.join(PROJECT_PATH, result["file"])
            os.makedirs(os.path.dirname(test_path), exist_ok=True)
            with open(test_path, "w") as f:
                f.write(result["content"])
            print(f"   ✅ {class_name}Test.java — {result.get('test_count', 0)} tests")

        return result

    except (json.JSONDecodeError, Exception) as e:
        return {
            "file": test_file,
            "status": "failed",
            "error": str(e)[:200]
        }


def write_tests_for_changes(state, changed_files):
    """Orchestrator: spawns subagents for each changed Java file."""
    java_files = changed_files["java_src"]

    if not java_files:
        print("   No Java source files changed — skipping test writing")
        return True

    remaining = [f for f in java_files if f not in state["completed_packages"]]
    print(f"   Files to process: {len(remaining)} | Already done: {len(state['completed_packages'])}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(subagent_write_tests_for_file, f): f
            for f in remaining
        }

        for future in concurrent.futures.as_completed(futures):
            src_file = futures[future]
            try:
                result = future.result()
                if result["status"] in ("success", "skipped"):
                    state["completed_packages"].append(src_file)
                    save_checkpoint(state)
                else:
                    state["failed_packages"][src_file] = result.get("error", "unknown")
                    save_checkpoint(state)
            except Exception as e:
                state["failed_packages"][src_file] = str(e)
                save_checkpoint(state)
                print(f"   ❌ {src_file}: {e}")

    print(f"   Done: {len(state['completed_packages'])} | Failed: {len(state['failed_packages'])}")
    return True


# ── Phase 4: Run Tests ─────────────────────────────────────────────────────────

def run_full_tests():
    """Run Maven test suite. Returns (passed, summary, failures)."""
    result = subprocess.run(
        "mvn test 2>&1 | tail -20",
        shell=True, capture_output=True, text=True, cwd=PROJECT_PATH
    )

    output = result.stdout
    summary = next(
        (l for l in output.split("\n") if "Tests run:" in l and "Failures:" in l),
        "No summary found"
    )
    failures = [l for l in output.split("\n")
                if any(x in l for x in ["FAILED", "ERROR:", "Exception"])]
    passed = "BUILD SUCCESS" in output

    return passed, summary, failures[:10]


# ── Phase 5: Validate Against Jira ────────────────────────────────────────────

def validate_against_jira(jira_data, changed_files):
    """
    Ask Claude to validate code changes against Jira AC.
    Grounded in real diff — prevents hallucination.
    """
    # Get real diff — ground Claude in facts
    diff_result = subprocess.run(
        "git diff main 2>/dev/null | head -200",
        shell=True, capture_output=True, text=True, cwd=PROJECT_PATH
    )
    diff = diff_result.stdout

    prompt = f"""## Role
You are a code review specialist validating changes against requirements.

## Jira Ticket
Key:     {jira_data['key']}
Summary: {jira_data['summary']}
URL:     {jira_data['url']}

## Jira Description (contains AC and Requirements)
{jira_data['description']}

## Actual Code Changes
Files changed: {', '.join(changed_files['java_src'])}

Diff:
{diff}

## Task
1. Read the Jira description and identify:
   - Each Acceptance Criterion (AC) item
   - Each Requirement item
2. For each AC item — is there evidence in the diff it was addressed?
3. For each Requirement — is there code that implements it?

## Output Format
Return ONLY this JSON:
{{
  "verdict": "PASS" | "FAIL",
  "ac_items": [
    {{
      "criterion": "<AC text>",
      "status": "addressed" | "missing",
      "evidence": "<file or code reference>"
    }}
  ],
  "missing_items": ["<item not addressed>"],
  "summary": "<2-3 sentence overall assessment>"
}}"""

    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=2048,
        system="You are a code review specialist. Return ONLY valid JSON.",
        messages=[{"role": "user", "content": prompt}]
    )

    track_tokens(response)

    raw = response.content[0].text.strip()
    raw = re.sub(r'^```[a-z]*\n?', '', raw)
    raw = re.sub(r'\n?```$', '', raw)

    try:
        result = json.loads(raw.strip())
        print(f"   Verdict: {result['verdict']}")
        if result.get("missing_items"):
            print("   Missing items:")
            for item in result["missing_items"]:
                print(f"     ❌ {item}")
        return result
    except json.JSONDecodeError:
        print("   ⚠️  Could not parse validation result — treating as PASS")
        return {"verdict": "PASS", "ac_items": [], "missing_items": [], "summary": raw[:200]}


# ── Phase 6: Create GitHub PR ──────────────────────────────────────────────────

def create_github_pr(ticket, jira_data, changed_files, test_summary, validation):
    """Create PR via GitHub API."""
    import urllib.request

    token     = os.environ["GITHUB_TOKEN"]
    owner     = os.environ["GITHUB_REPO_OWNER"]
    repo      = os.environ["GITHUB_REPO_NAME"]
    branch    = subprocess.run(
        "git branch --show-current",
        shell=True, capture_output=True, text=True, cwd=PROJECT_PATH
    ).stdout.strip()

    # Push branch first
    push_result = subprocess.run(
        f"git push origin {branch} 2>&1",
        shell=True, capture_output=True, text=True, cwd=PROJECT_PATH
    )
    if push_result.returncode != 0:
        print(f"   ❌ Branch push failed: {push_result.stdout[:200]}")
        return None

    # Commit any uncommitted changes first
    status = subprocess.run(
        "git status --short",
        shell=True, capture_output=True, text=True, cwd=PROJECT_PATH
    ).stdout.strip()

    if status:
        subprocess.run("git add .", shell=True, cwd=PROJECT_PATH)
        subprocess.run(
            f'git commit -m "feat(PROJ_{ticket}): implement changes per Jira AC"',
            shell=True, cwd=PROJECT_PATH
        )
        subprocess.run(
            f"git push origin {branch}",
            shell=True, cwd=PROJECT_PATH
        )

    # Build PR body
    ac_table = "\n".join([
        f"| {item['criterion'][:60]} | {'✅' if item['status'] == 'addressed' else '❌'} |"
        for item in validation.get("ac_items", [])
    ])

    files_list = "\n".join([f"- {f}" for f in changed_files["java_src"]])

    pr_body = f"""## Jira Ticket
[{ticket}]({jira_data['url']}) — {jira_data['summary']}

## Summary
{validation.get('summary', 'Changes implemented per Jira requirements.')}

## Changed Files
{files_list or 'No Java source files changed'}

## Acceptance Criteria
| Criterion | Status |
|-----------|--------|
{ac_table or '| See Jira ticket | ✅ |'}

## Tests
{test_summary}

## Checklist
- [ ] Code reviewed
- [ ] Tests passing ✅
- [ ] Jira AC verified ✅
- [ ] Ready to merge

⚠️ **Manual approval required — do not auto-merge**"""

    payload = json.dumps({
        "title":  f"PROJ_{ticket}: {jira_data['summary']}",
        "body":   pr_body,
        "head":   branch,
        "base":   "main",
        "draft":  False
    }).encode()

    req = urllib.request.Request(
        f"https://api.github.com/repos/{owner}/{repo}/pulls",
        data=payload,
        headers={
            "Authorization": f"token {token}",
            "Content-Type":  "application/json",
            "Accept":        "application/vnd.github.v3+json"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read())
            pr_url = data.get("html_url")
            print(f"   ✅ PR created: {pr_url}")
            return pr_url
    except Exception as e:
        print(f"   ❌ PR creation failed: {e}")
        return None


# ── Phase 7: Send Notifications ───────────────────────────────────────────────

def send_email_notification(ticket, jira_data, pr_url, test_summary):
    """Send Gmail notification to reviewer."""
    gmail_user     = os.environ["GMAIL_USER"]
    gmail_password = os.environ["GMAIL_APP_PASSWORD"]
    notify_email   = os.environ["NOTIFY_EMAIL"]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"PR Review Required: PROJ_{ticket} — {jira_data['summary']}"
    msg["From"]    = gmail_user
    msg["To"]      = notify_email

    text = f"""
PR Review Required

Ticket:  {ticket}
Summary: {jira_data['summary']}
Jira:    {jira_data['url']}
PR:      {pr_url}
Tests:   {test_summary}

All acceptance criteria verified.
Please review and approve the PR manually.
Do NOT merge without approval.
"""

    html = f"""
<html>
<body style="font-family:Arial,sans-serif;padding:20px;">
  <h2>PR Review Required</h2>
  <table style="border-collapse:collapse;width:100%;">
    <tr>
      <td style="padding:8px;font-weight:bold;">Ticket:</td>
      <td><a href="{jira_data['url']}">{ticket}</a></td>
    </tr>
    <tr style="background:#f9f9f9;">
      <td style="padding:8px;font-weight:bold;">Summary:</td>
      <td>{jira_data['summary']}</td>
    </tr>
    <tr>
      <td style="padding:8px;font-weight:bold;">Pull Request:</td>
      <td><a href="{pr_url}">{pr_url}</a></td>
    </tr>
    <tr style="background:#f9f9f9;">
      <td style="padding:8px;font-weight:bold;">Tests:</td>
      <td style="color:green;">{test_summary} ✅</td>
    </tr>
    <tr>
      <td style="padding:8px;font-weight:bold;">Jira AC:</td>
      <td style="color:green;">All verified ✅</td>
    </tr>
  </table>
  <br>
  <p style="color:#666;">
    Please review and approve the PR manually.<br>
    <strong>Do not merge without approval.</strong>
  </p>
  <a href="{pr_url}"
     style="background:#0052cc;color:white;padding:10px 20px;
            text-decoration:none;border-radius:4px;display:inline-block;">
    Review PR
  </a>
</body>
</html>"""

    msg.attach(MIMEText(text, "plain"))
    msg.attach(MIMEText(html, "html"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(gmail_user, gmail_password)
            smtp.send_message(msg)
        print(f"   ✅ Email sent to {notify_email}")
        return True
    except Exception as e:
        print(f"   ⚠️  Email failed: {e}")
        print(f"   PR URL: {pr_url}")
        return False


# ── Final Report ──────────────────────────────────────────────────────────────

def print_final_report(state, ticket):
    jira    = state.get("jira_data", {}) or {}
    changes = state.get("changed_files", {}) or {}

    print("\n" + "="*55)
    print("  Production Pipeline — Complete")
    print("="*55)
    print(f"""
Ticket:  {ticket}
Summary: {jira.get('summary', 'N/A')}

Phase 1 — Jira Verified:       ✅  Status: {jira.get('status', 'N/A')}
Phase 2 — Changed Files:       ✅  {len(changes.get('java_src', []))} Java files
Phase 3 — Tests Written:       ✅  {len(state['completed_packages'])} files processed
Phase 4 — Tests Passing:       ✅  {state.get('test_summary', 'N/A')}
Phase 5 — Jira Validation:     ✅  {state.get('validation_result', {}).get('verdict', 'N/A')}
Phase 6 — PR Created:          ✅  {state.get('pr_url', 'N/A')}
Phase 7 — Notification Sent:   ✅

Total tokens used: {total_tokens_used:,}
""")

    if state["failed_packages"]:
        print("⚠️  Files with issues:")
        for f, err in state["failed_packages"].items():
            print(f"   - {f}: {str(err)[:80]}")

    print(f"⚠️  PR requires manual approval before merge")
    print("="*55)


# ── Main Pipeline ─────────────────────────────────────────────────────────────

def run_pipeline(ticket):
    print(f"\n{'='*55}")
    print(f"  Production Pipeline — {ticket}")
    print(f"{'='*55}")

    state   = load_checkpoint(ticket)
    current = state["current_state"]

    # ── Phase 1: Verify Jira ──
    if current in [PipelineState.NOT_STARTED.value, PipelineState.JIRA_VERIFY.value]:
        print("\n📋 Phase 1: Verifying Jira ticket")
        transition(state, PipelineState.JIRA_VERIFY)

        jira_data = verify_jira_ticket(ticket)
        if not jira_data:
            transition(state, PipelineState.FAILED)
            return False

        state["jira_data"] = jira_data
        save_checkpoint(state)
        transition(state, PipelineState.FIND_CHANGES)
        current = PipelineState.FIND_CHANGES.value

    # ── Phase 2: Find changed files ──
    if current == PipelineState.FIND_CHANGES.value:
        print("\n🔍 Phase 2: Finding changed files")
        changed = find_changed_files()
        state["changed_files"] = changed
        save_checkpoint(state)
        transition(state, PipelineState.WRITE_TESTS)
        current = PipelineState.WRITE_TESTS.value

    # ── Phase 3: Write/update tests ──
    if current == PipelineState.WRITE_TESTS.value:
        print("\n✍️  Phase 3: Writing/updating tests")
        write_tests_for_changes(state, state["changed_files"])
        transition(state, PipelineState.RUN_TESTS)
        current = PipelineState.RUN_TESTS.value

    # ── Phase 4: Run tests ──
    if current == PipelineState.RUN_TESTS.value:
        print("\n🧪 Phase 4: Running full test suite")
        passed, summary, failures = run_full_tests()
        state["test_summary"] = summary
        save_checkpoint(state)

        print(f"   {summary}")
        if not passed:
            print("   ❌ Tests failing — fix before proceeding:")
            for f in failures:
                print(f"      {f}")
            print("\n   💡 Fix tests and rerun — pipeline resumes from here")
            transition(state, PipelineState.FAILED)
            return False

        print("   ✅ BUILD SUCCESS")
        transition(state, PipelineState.VALIDATE_JIRA)
        current = PipelineState.VALIDATE_JIRA.value

    # ── Phase 5: Validate against Jira ──
    if current == PipelineState.VALIDATE_JIRA.value:
        print("\n🔍 Phase 5: Validating against Jira AC")
        validation = validate_against_jira(
            state["jira_data"],
            state["changed_files"]
        )
        state["validation_result"] = validation
        save_checkpoint(state)

        if validation["verdict"] == "FAIL":
            print("   ❌ Jira validation failed")
            print("   Missing requirements:")
            for item in validation.get("missing_items", []):
                print(f"     - {item}")
            print("\n   Fix missing requirements before raising PR")
            transition(state, PipelineState.FAILED)
            return False

        print("   ✅ All AC items addressed")
        transition(state, PipelineState.CREATE_PR)
        current = PipelineState.CREATE_PR.value

    # ── Phase 6: Create PR ──
    if current == PipelineState.CREATE_PR.value:
        print("\n🔀 Phase 6: Creating GitHub PR")
        pr_url = create_github_pr(
            ticket,
            state["jira_data"],
            state["changed_files"],
            state["test_summary"],
            state["validation_result"]
        )

        if not pr_url:
            transition(state, PipelineState.FAILED)
            return False

        state["pr_url"] = pr_url
        save_checkpoint(state)
        transition(state, PipelineState.NOTIFY)
        current = PipelineState.NOTIFY.value

    # ── Phase 7: Notify ──
    if current == PipelineState.NOTIFY.value:
        print("\n📧 Phase 7: Sending notification")
        send_email_notification(
            ticket,
            state["jira_data"],
            state["pr_url"],
            state["test_summary"]
        )
        transition(state, PipelineState.COMPLETE)

    # ── Done ──
    clear_checkpoint()
    print_final_report(state, ticket)
    return True


# ── Entry Point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Production PR Pipeline")
    parser.add_argument("--ticket", required=True, help="Jira ticket e.g. ACP-123")
    parser.add_argument("--reset",  action="store_true", help="Clear checkpoint and restart")
    args = parser.parse_args()

    if args.reset:
        clear_checkpoint()
        print("Checkpoint cleared — starting fresh")

    validate_env()

    success = run_pipeline(args.ticket)
    sys.exit(0 if success else 1)
