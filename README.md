# Production PR Pipeline

A fully automated code review and deployment pipeline powered by Claude AI.
Takes a Jira ticket number as input and handles everything — from verifying
requirements to creating a GitHub PR and notifying the reviewer.

---

## What This Pipeline Does

### The System

```
Developer runs the pipeline with a Jira ticket number
         ↓
Pipeline verifies the Jira ticket exists and is IN REVIEW
         ↓
Finds all files changed vs main branch (committed + uncommitted)
         ↓
For each changed Java file — checks if a test exists
If no test → writes new JUnit 5 tests (minimum 3 per class)
If test exists → updates it if the source logic changed
         ↓
Runs the full Maven test suite — must pass 100%
         ↓
Validates code changes against Jira Acceptance Criteria
Uses actual diff — not Claude's memory
         ↓
Creates a GitHub Pull Request with structured description
Title format: PROJ_<TICKET>: <Jira summary>
         ↓
Sends email notification to reviewer via Gmail
         ↓
Pipeline complete — awaits manual approval
```

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────┐
│                    ENTRY POINTS                          │
│                                                          │
│   Command line        /schedule (cron)    CI trigger     │
│   python3 pipeline    automatic nightly   on git push    │
└──────────────────────────┬──────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────┐
│                   ORCHESTRATOR                           │
│              (production_pipeline.py)                    │
│                                                          │
│   Validates env vars before starting                     │
│   Reads checkpoint — resumes if interrupted              │
│   Breaks work into 7 sequential phases                   │
│   Spawns parallel subagents for test writing             │
│   Tracks token budget throughout                         │
│   Manages state machine (never loses progress)           │
└──────┬──────────┬──────────┬──────────┬─────────────────┘
       │          │          │          │
┌──────▼──┐ ┌────▼────┐ ┌───▼────┐ ┌───▼──────────────┐
│  Jira   │ │ GitHub  │ │ Maven  │ │ Gmail SMTP        │
│  API    │ │  API    │ │ (Bash) │ │                   │
│         │ │         │ │        │ │ Notifies reviewer  │
│ verify  │ │ create  │ │ run    │ │ with PR link and  │
│ ticket  │ │   PR    │ │ tests  │ │ Jira details      │
│ read AC │ │ push    │ │ write  │ │                   │
│         │ │ branch  │ │ tests  │ │                   │
└─────────┘ └─────────┘ └────────┘ └───────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────┐
│               RELIABILITY LAYER                          │
│                                                          │
│  Checkpoints   — saves after every file, resumes on     │
│                  crash, never repeats completed work     │
│                                                          │
│  Validation    — programmatic checks after every phase  │
│  Gates           never trusts Claude's claims           │
│                                                          │
│  Token Budget  — tracks context window usage, warns     │
│                  before hitting limits                   │
│                                                          │
│  State Machine — 7 states, always knows exact position  │
│                  JIRA_VERIFY → FIND_CHANGES →           │
│                  WRITE_TESTS → RUN_TESTS →              │
│                  VALIDATE_JIRA → CREATE_PR → NOTIFY     │
└─────────────────────────────────────────────────────────┘
```

---

## The 7 Phases

### Phase 1 — Verify Jira Ticket
- Calls Jira REST API with your credentials
- Confirms ticket exists
- Confirms ticket status is **IN REVIEW** — stops if not
- Extracts Acceptance Criteria and Requirements from description
- Saves ticket data for later phases

### Phase 2 — Find Changed Files
- Runs `git diff main`, `git diff`, and `git diff --staged`
- Combines and deduplicates all changed files
- Categorizes into: Java source files, Java test files, other files
- Reports exactly what changed

### Phase 3 — Write / Update Tests
- For each changed Java source file:
  - Checks if a corresponding `*Test.java` file exists
  - If **missing** → spawns a subagent to write new JUnit 5 tests
  - If **exists** → spawns a subagent to update tests for changed methods
- Runs up to 4 subagents in parallel (configurable)
- Each subagent gets the **actual source code** — never assumes method names
- Minimum 3 tests per class: happyPath, edgeCase, boundary
- Skips: interfaces, abstract classes, data classes (TreeNode, ListNode, Pair)
- Never modifies source files — only writes/edits test files
- Checkpoints after every file — resumes on crash

### Phase 4 — Run Full Test Suite
- Runs `mvn test` on the entire project
- Hard stop if any test fails — does not proceed to PR
- Reports: tests run, failures, errors, skipped
- Only proceeds when `BUILD SUCCESS` with `Failures: 0, Errors: 0`

### Phase 5 — Validate Against Jira AC
- Reads the actual git diff
- Reads the Jira AC and Requirements extracted in Phase 1
- Asks Claude to verify each AC item is addressed in the diff
- Returns structured verdict: PASS or FAIL with specific missing items
- Hard stop if FAIL — lists exactly what is missing

### Phase 6 — Create GitHub PR
- Commits any uncommitted changes
- Pushes current branch to GitHub
- Creates PR via GitHub API with:
  - Title: `PROJ_<TICKET>: <Jira summary>`
  - Jira ticket link
  - AC verification table
  - List of changed files
  - Test results
  - Manual approval warning

### Phase 7 — Send Email Notification
- Sends HTML email via Gmail SMTP to reviewer
- Includes: Jira link, PR link, test summary, AC status
- If email fails — logs the error but does NOT fail the pipeline
- PR URL is always shown even if email fails

---

## Prerequisites

### 1. Python 3.8+
```bash
python3 --version
```

### 2. Maven + Java 21
```bash
mvn --version
java --version
```

### 3. Git configured
```bash
git config --global user.email "you@example.com"
git config --global user.name "Your Name"
```

### 4. Anthropic API Key
Get yours at: https://console.anthropic.com/settings/keys

### 5. GitHub Personal Access Token
1. Go to: https://github.com/settings/tokens/new
2. Note: `pr-pipeline`
3. Expiration: 90 days
4. Scope: check **repo** (full repository access)
5. Click Generate token — copy immediately

### 6. Jira API Token
1. Go to: https://id.atlassian.com/manage-profile/security/api-tokens
2. Click **Create API token**
3. Label: `pr-pipeline`
4. Copy the token immediately

### 7. Gmail App Password
> Note: Regular Gmail password does NOT work. You need an App Password.

1. Go to: https://myaccount.google.com/security
2. Enable **2-Step Verification** if not already on
3. Go to: https://myaccount.google.com/apppasswords
4. Select app: **Mail** → Device: **Other** → name it `pr-pipeline`
5. Copy the 16-character password

---

## Configuration

Set these environment variables before running. Add them to `~/.zshrc`
or `~/.bash_profile` to persist across sessions:

```bash
# Anthropic
export ANTHROPIC_API_KEY="sk-ant-your-key-here"

# GitHub
export GITHUB_TOKEN="ghp_your_token_here"
export GITHUB_REPO_OWNER="your_github_username"
export GITHUB_REPO_NAME="your_repo_name"

# Jira
export JIRA_BASE_URL="https://yourcompany.atlassian.net"
export JIRA_EMAIL="your@email.com"
export JIRA_API_TOKEN="your_jira_api_token"

# Gmail
export GMAIL_USER="your@gmail.com"
export GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx"
export NOTIFY_EMAIL="reviewer@company.com"

# Optional: override project path (defaults to current directory)
export PROJECT_PATH="/path/to/your/java/project"
```

Reload your shell:
```bash
source ~/.zshrc
# or
source ~/.bash_profile
```

Verify all vars are set:
```bash
echo "Anthropic: ${ANTHROPIC_API_KEY:0:10}..."
echo "GitHub:    $GITHUB_REPO_OWNER/$GITHUB_REPO_NAME"
echo "Jira:      $JIRA_BASE_URL"
echo "Gmail:     $GMAIL_USER"
echo "Notify:    $NOTIFY_EMAIL"
```

---

## How to Run

### Basic usage
```bash
cd /path/to/your/java/project
python3 production_pipeline.py --ticket ACP-123
```

### If the pipeline fails midway — just rerun
The pipeline saves a checkpoint after every step. If it crashes at
Phase 4, it resumes from Phase 4 — not from the beginning:
```bash
python3 production_pipeline.py --ticket ACP-123
# Output: Resuming checkpoint for ACP-123
#         State: run_tests
```

### Force restart from scratch
```bash
python3 production_pipeline.py --ticket ACP-123 --reset
```

### Run automatically on a schedule (Claude Code)
Inside Claude Code:
```
/schedule "0 18 * * 1-5" "Run python3 /path/to/production_pipeline.py --ticket $(git branch --show-current | grep -o 'ACP-[0-9]*')"
```

---

## What Happens on Failure

| Phase | Failure | What pipeline does |
|-------|---------|-------------------|
| Phase 1 | Ticket not found | Stops immediately with clear error |
| Phase 1 | Status not IN REVIEW | Stops and shows current status |
| Phase 3 | Test write fails | Logs failure, skips file, continues |
| Phase 4 | Tests failing | Hard stop — lists failing tests |
| Phase 5 | AC not met | Hard stop — lists missing criteria |
| Phase 6 | PR creation fails | Hard stop — check token/repo name |
| Phase 7 | Email fails | Logs warning — pipeline still succeeds |

For Phase 4 failures — fix the tests and rerun:
```bash
# Fix the failing tests manually or ask Claude Code
python3 production_pipeline.py --ticket ACP-123
# Resumes from Phase 4 — skips the completed phases
```

---

## Project Structure

```
.
├── production_pipeline.py    ← main pipeline script
├── README.md                 ← this file
└── .claude/
    ├── settings.json         ← hooks configuration
    └── hooks/
        ├── auto-lint.sh      ← lint after file edits
        ├── block-dangerous.sh← block rm -rf, force push etc
        ├── protect-src.sh    ← prevent editing src/main/java
        ├── session-briefing.sh← inject git context on session start
        └── verify-tests.sh   ← verify tests pass before stopping
```

---

## Troubleshooting

**`ANTHROPIC_API_KEY` not set**
```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```

**Jira returns 401**
```
Your JIRA_API_TOKEN is wrong or expired.
Go to: https://id.atlassian.com/manage-profile/security/api-tokens
Create a new token and update JIRA_API_TOKEN
```

**Jira ticket status wrong**
```
Pipeline stops at Phase 1 with: "Ticket status is 'IN PROGRESS' — expected IN REVIEW"
Move the Jira ticket to IN REVIEW status and rerun.
```

**GitHub PR creation returns 404**
```
Check GITHUB_REPO_OWNER and GITHUB_REPO_NAME are correct.
Check GITHUB_TOKEN has 'repo' scope.
Verify the repo exists at: https://github.com/OWNER/REPO
```

**Gmail authentication failed**
```
Regular Gmail password does not work.
You need an App Password from: https://myaccount.google.com/apppasswords
Make sure 2-Step Verification is enabled first.
```

**Tests failing — pipeline stops at Phase 4**
```
Read the failure output carefully.
Fix the failing tests (in src/test/, never src/main/).
Rerun — pipeline resumes from Phase 4.
```

**Pipeline crashed midway**
```
Just rerun with the same ticket number.
Checkpoint at /tmp/production_pipeline_checkpoint.json will resume it.
To force restart: add --reset flag.
```

---

## Environment Variables Reference

| Variable | Required | Description | Where to get it |
|----------|----------|-------------|-----------------|
| `ANTHROPIC_API_KEY` | ✅ | Claude API key | console.anthropic.com/settings/keys |
| `GITHUB_TOKEN` | ✅ | GitHub PAT with repo scope | github.com/settings/tokens |
| `GITHUB_REPO_OWNER` | ✅ | Your GitHub username | Your GitHub profile |
| `GITHUB_REPO_NAME` | ✅ | Repository name | Your repository |
| `JIRA_BASE_URL` | ✅ | Your Jira domain | https://yourco.atlassian.net |
| `JIRA_EMAIL` | ✅ | Jira login email | Your Atlassian account |
| `JIRA_API_TOKEN` | ✅ | Jira API token | id.atlassian.com/manage-profile/security/api-tokens |
| `GMAIL_USER` | ✅ | Gmail address | Your Google account |
| `GMAIL_APP_PASSWORD` | ✅ | Gmail app password | myaccount.google.com/apppasswords |
| `NOTIFY_EMAIL` | ✅ | Reviewer email | Who should get the PR notification |
| `PROJECT_PATH` | ❌ | Java project root | Defaults to current directory |
