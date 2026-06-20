# Testing slikk in Claude Code

A hands-on checklist for exercising slikk — especially the `migrate` tool —
from the Claude Code CLI. Read the whole **Safety first** section before you run
anything against your real skills.

## Safety first

- **Back up before any real move:** `cp -R ~/.claude/skills ~/.claude/skills.bak`
- **Use `copy=true` on the first apply.** It leaves your originals in place so a
  mistake costs you nothing.
- **`migrate`'s destination is always `SKILLS_DIR`.** Set `SKILLS_DIR` to the
  NEW home you want before testing — not a value you'll regret skills landing in.
- Prefer the **throwaway sandbox** below for your first end-to-end run, then
  point at real folders once you trust it.

## Prerequisites

- Python 3.10+ on your PATH (or a venv) with the deps installed:
  ```bash
  pip install -r requirements.txt   # mcp, pyyaml
  ```
- Note the absolute path to `server.py`. (The repo folder may still be named
  `skill-resolver` on disk — that's fine; only the path matters.)
- **Windows:** run everything inside **WSL** — Claude Code on Windows is a Linux
  environment, so the WSL paths (`~/.claude/skills`, etc.) apply as-is.

---

## Option A — Throwaway sandbox (recommended first run)

Proves the full plan → apply → rollback loop without touching real skills.

### 1. Build a fake skills dir with a deliberately stale reference

```bash
mkdir -p /tmp/slikk-test/old/alpha/scripts /tmp/slikk-test/old/beta/scripts
cat > /tmp/slikk-test/old/alpha/SKILL.md <<'EOF'
---
name: alpha
description: test skill that references another skill
---
Run `python3 ~/.claude/skills/beta/scripts/util.py` to do the thing.
EOF
echo "HELPER='~/.claude/skills/beta/scripts/util.py'" > /tmp/slikk-test/old/alpha/scripts/run.py
printf -- '---\nname: beta\ndescription: helper\n---\nbody\n' > /tmp/slikk-test/old/beta/SKILL.md
echo "pass" > /tmp/slikk-test/old/beta/scripts/util.py
```

### 2. Register a sandbox instance (destination = the NEW dir)

```bash
claude mcp add slikk-test \
  -e SKILLS_DIR=/tmp/slikk-test/new \
  -e ENABLE_MIGRATE=1 -e ENABLE_DOCTOR=1 \
  -- python3 /ABSOLUTE/PATH/TO/server.py
```

In a Claude Code session, `/mcp` should show **slikk-test** connected with the
`resolve_skill`, `doctor`, and `migrate` tools.

### 3. Drive it with natural language

1. **Dry-run:**
   > "Use the slikk-test migrate tool to plan a migration with source `/tmp/slikk-test/old`. Don't apply — just show the plan."

   Expect: 2 skills would move into `/tmp/slikk-test/new`; the stale
   `~/.claude/skills/beta/...` references in both `alpha/SKILL.md` and
   `alpha/scripts/run.py` flagged for rewrite; `src_will_be_empty: true`.

2. **Apply as a copy (safe):**
   > "Now apply it with copy=true and source `/tmp/slikk-test/old`."

   Expect: skills copied into `/tmp/slikk-test/new`, references rewritten,
   a `.slikk-migration.json` manifest written; originals still in `old`.

3. **Verify on disk:**
   ```bash
   grep -r "claude/skills" /tmp/slikk-test/new   # should print NOTHING
   cat /tmp/slikk-test/new/alpha/scripts/run.py  # path now points into /tmp/slikk-test/new/beta/...
   ```

4. **Rollback:**
   > "Roll that migration back."

   Expect: the copy in `/tmp/slikk-test/new` removed, manifest consumed.

5. **(Optional) real move + empty source:** repeat step 3 without `copy=true`.
   Then `ls /tmp/slikk-test/old` should have no skills left; rollback moves
   them back.

### 4. Clean up

```bash
claude mcp remove slikk-test
rm -rf /tmp/slikk-test
```

---

## Option B — Real skills (after you trust it)

This is the actual install flow: relocate your real skills out of the default
folder so Claude Code loads nothing at startup.

### 1. Back up

```bash
cp -R ~/.claude/skills ~/.claude/skills.bak
```

### 2. Register slikk with `SKILLS_DIR` = your chosen new home

```bash
claude mcp add slikk \
  -e SKILLS_DIR=~/Downloads/claude-code-skills \
  -e ENABLE_MIGRATE=1 -e ENABLE_DOCTOR=1 \
  -- python3 /ABSOLUTE/PATH/TO/server.py
```

### 3. Migrate (source defaults to `~/.claude/skills`)

1. > "Plan a slikk migration." — review the moves + rewrites.
2. > "Apply it with copy=true." — verify the copy looks right in the new dir.
3. > "Apply it." — the real move; `~/.claude/skills` ends up empty.
4. > "Roll it back." — if anything looks wrong.

### 4. Confirm the payoff

After the real move, a fresh Claude Code session should load **zero** skills at
startup from the default dir, and `resolve_skill` (reading `SKILLS_DIR`) should
still find every skill by name.

---

## Expected behaviors / guards

| Situation | What slikk does |
|---|---|
| `SKILLS_DIR` still equals the source (e.g. both `~/.claude/skills`) | Refuses with a "configure a destination first" message — no no-op move |
| `source` doesn't exist | Returns a clear `source '<path>' does not exist` error |
| A skill of the same name already exists in `SKILLS_DIR` | Reports a **collision**; resolve it before applying |
| Bundled `scripts/*.py`, `config/*.json`, etc. with stale paths | Rewritten alongside `SKILL.md` |
| Binary assets (images, etc.) | Left byte-for-byte untouched |
| Anything went wrong | `rollback=true` restores the original tree from the manifest |

## Troubleshooting

- **Tool doesn't appear in `/mcp`:** usually the interpreter path or a missing
  `mcp`/`pyyaml`. Run `python3 /ABSOLUTE/PATH/TO/server.py` directly — it should
  start without import errors (Ctrl-C to exit).
- **`migrate` missing but others present:** `ENABLE_MIGRATE=1` wasn't set on the
  `claude mcp add` command.
- **Reset a registration:** `claude mcp remove <name>` then re-add.

## Running the unit tests (no Claude Code needed)

The core logic (plan/apply/rollback, bundled-file rewrite, guards) is plain
Python and can be tested directly — see the project's test scripts, run with the
repo on `PYTHONPATH`:

```bash
PYTHONPATH="$(pwd)" python3 path/to/test_migrate.py
```
