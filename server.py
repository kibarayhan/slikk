"""
server.py

MCP server exposing skill resolution over your .claude/skills directory.

Deliberately minimal surface, by design (see conversation that produced this):
  - resolve_skill: the one tool Claude calls when it needs to find a skill.
                    Returns path + metadata by default and never executes
                    anything; with include_content=true it also inlines the
                    SKILL.md body so an intended run skips the extra Read hop.
  - list_skills:   cheap browse/listing fallback (id + description only).
  - refresh_index: force a re-scan if skills changed since the index was built.

resolve_skill returns {found, id, skill_md_path} by default — minimal, so the
disambiguation probe stays cheap. Read skill_md_path (or pass
include_content=true) for description, allowed-tools, model, and the body.
Custom-convention fields (executable, entrypoint, permissions, depends_on,
gated_by, calls_next, requires_confirmation) are never returned — runtime
dependencies are driven by the SKILL.md body instructions, not metadata.

What this server intentionally does NOT do:
  - Execute skills (run_skill). Claude already has bash/file access in
    Claude Code; resolution and execution are kept separate.
  - Auto-chain dependencies. If a skill needs another, its body says so and
    Claude resolves it at runtime (calling resolve_skill as needed) — the
    server never walks a dependency graph.

Configuration:
  SKILLS_DIR env var overrides the default path below.
"""

import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from doctor import run_doctor
from migrate import run_migrate
from slikk_core import SkillIndex

# Defaults to the standard Claude Code skills directory, expanded per-user.
# Override with the SKILLS_DIR env var to point at ANY location where you keep
# skills — a subdir of ~/.claude/skills, or a completely custom folder such as
# ~/Downloads/claude-code-skills. The path is yours to choose.
def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")

DEFAULT_SKILLS_DIR = os.path.expanduser("~/.claude/skills")
SKILLS_DIR = Path(os.path.expanduser(os.environ.get("SKILLS_DIR", DEFAULT_SKILLS_DIR)))
ENABLE_LIST_SKILLS = _env_flag("ENABLE_LIST_SKILLS")
ENABLE_REFRESH_INDEX = _env_flag("ENABLE_REFRESH_INDEX")
ENABLE_DOCTOR = _env_flag("ENABLE_DOCTOR")
ENABLE_SYNC_COMMANDS = _env_flag("ENABLE_SYNC_COMMANDS")
ENABLE_MIGRATE = _env_flag("ENABLE_MIGRATE")

DEFAULT_COMMANDS_DIR = os.path.expanduser("~/.claude/commands")
COMMANDS_DIR = Path(os.environ.get("COMMANDS_DIR", DEFAULT_COMMANDS_DIR))

def _parse_id_list(env_val: str) -> set[str]:
    return {s.strip() for s in env_val.split(",") if s.strip()}

# _parse_id_list already drops empties, so an empty/unset var yields set().
SYNC_WHITELIST: set[str] = _parse_id_list(os.environ.get("SYNC_COMMANDS_WHITELIST", ""))
SYNC_BLACKLIST: set[str] = _parse_id_list(os.environ.get("SYNC_COMMANDS_BLACKLIST", ""))

mcp = FastMCP("slikk")
_index = SkillIndex(SKILLS_DIR, cache_ttl_seconds=30.0)

# The slash-command stub written per skill by sync_commands.
#
# Line 1 is the stub's *description* — Claude Code surfaces it in the
# always-loaded available-skills list, once per stub. Keep it short: a bare
# marker, not a sentence, so the catalog footprint stays near the bare-name
# floor. The verbose execution guidance lives in the body (lines 2+), which is
# only injected when the command is actually invoked.
#
# The stub is the known-name execute case, so it fetches the body inline
# (include_content=true) and skips the separate Read hop; skill_md_path is still
# returned for the skill's own relative refs, read only as a fallback if the
# body can't inline. Module-level so it can be rendered/asserted without
# invoking the MCP tool.
COMMAND_STUB_TEMPLATE = (
    'slikk skill\n'
    'Do NOT call the Skill tool. Call mcp__slikk__resolve_skill(name="{id}", '
    'include_content=true) and follow the returned content. (If content is '
    'absent, Read the returned skill_md_path instead.) Arguments: $ARGUMENTS\n'
)


def render_command_stub(skill_id: str) -> str:
    """Render the slash-command stub body for one skill id."""
    return COMMAND_STUB_TEMPLATE.format(id=skill_id)


@mcp.tool()
def resolve_skill(name: str, include_content: bool = False) -> dict:
    """Resolve a skill name to its SKILL.md path. Exact match first, then fuzzy on names/descriptions.

    Success -> {found: true, id, skill_md_path}. Read skill_md_path for instructions/tools/model.
    Failure -> {found: false, suggestions: [ids]}; retry with a suggestion.

    include_content=false (default): cheap path probe — use to disambiguate or
    check existence; never reads the body or executes anything.
    include_content=true: when you already know the name and intend to run the
    skill, also inlines the SKILL.md body as {content} alongside skill_md_path,
    saving the follow-up Read round-trip. The path is kept so the skill's own
    relative references (sibling files, scripts) still resolve. A read failure
    surfaces as {content_error} with the path still returned.
    """
    return _index.resolve(name, include_content=include_content)


if ENABLE_LIST_SKILLS:
    @mcp.tool()
    def list_skills() -> list[dict]:
        """List all skills as {id, description} pairs. Use to browse when you don't know the name.

        No paths/permissions — call resolve_skill(id) on the relevant one for the full resolution.
        """
        return _index.list_all()


if ENABLE_REFRESH_INDEX:
    @mcp.tool()
    def refresh_index() -> dict:
        """Force a re-scan of the skills directory, bypassing the cache.

        Call after skills are added/removed/edited so resolve_skill reflects it without waiting for the TTL.
        """
        count = _index.refresh(force=True)
        return {"refreshed": True, "skill_count": count, "skills_dir": str(SKILLS_DIR)}


if ENABLE_DOCTOR:
    @mcp.tool()
    def doctor(name: str | None = None, apply: bool = False,
               extra_roots: list[str] | None = None) -> dict:
        """Health-check skills for broken references (missing SKILL.md/frontmatter, missing referenced skills or files), worst-first.

        name: None checks all skills, "<id>" checks one.
        apply=False diagnoses only; apply=True writes only safe fixes, leaving risky ones as suggestions.
        extra_roots: extra dirs to resolve bundled-file refs against; defaults to $CLAUDE_EXTRA_ROOTS or ~/.claude.
        """
        return run_doctor(SKILLS_DIR, name=name, apply=apply, extra_roots=extra_roots)


if ENABLE_SYNC_COMMANDS:
    @mcp.tool()
    def sync_commands() -> dict:
        """Write slash-command stubs so each skill appears in / autocomplete; prunes stubs for removed skills, idempotent.

        Tuned by env only: COMMANDS_DIR (target, default ~/.claude/commands) and
        SYNC_COMMANDS_WHITELIST / SYNC_COMMANDS_BLACKLIST (comma-separated, mutually exclusive).
        """
        if SYNC_WHITELIST and SYNC_BLACKLIST:
            return {
                "error": "Set SYNC_COMMANDS_WHITELIST or SYNC_COMMANDS_BLACKLIST, not both.",
                "whitelist": sorted(SYNC_WHITELIST),
                "blacklist": sorted(SYNC_BLACKLIST),
            }

        COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
        _index.refresh(force=True)
        all_records = _index.all_records()

        if SYNC_WHITELIST:
            records = [r for r in all_records if r.id in SYNC_WHITELIST]
        elif SYNC_BLACKLIST:
            records = [r for r in all_records if r.id not in SYNC_BLACKLIST]
        else:
            records = all_records

        skill_ids: set[str] = set()
        added = updated = unchanged = 0

        for rec in records:
            if rec.parse_error:
                continue
            skill_ids.add(rec.id)
            stub = COMMANDS_DIR / f"{rec.id}.md"
            content = render_command_stub(rec.id)
            if stub.exists():
                if stub.read_text() == content:
                    unchanged += 1
                else:
                    stub.write_text(content)
                    updated += 1
            else:
                stub.write_text(content)
                added += 1

        deleted_ids: list[str] = []
        for stub in COMMANDS_DIR.glob("*.md"):
            if stub.stem not in skill_ids:
                stub.unlink()
                deleted_ids.append(stub.stem)

        return {
            "synced": len(skill_ids),
            "added": added,
            "updated": updated,
            "deleted": len(deleted_ids),
            "unchanged": unchanged,
            "deleted_ids": deleted_ids,
            "commands_dir": str(COMMANDS_DIR),
        }


if ENABLE_MIGRATE:
    @mcp.tool()
    def migrate(source: str | None = None, apply: bool = False,
                copy: bool = False, link: bool = False,
                rollback: bool = False) -> dict:
        """Move skills INTO the configured SKILLS_DIR, rewriting stale path refs so nothing breaks. Destination is always SKILLS_DIR. Re-runnable with different sources.

        source: where skills are now; defaults to ~/.claude/skills.
        apply=False (default): dry-run plan, no changes. apply=True: place + rewrite, appends an undo record.
        Placement: move (default), copy=True (duplicate, originals kept), or link=True (symlink in place; originals untouched, no rewrite; for another harness's folder). copy/link mutually exclusive.
        rollback=True: undo the most recent run; run again to undo earlier ones.
        Result includes claude_md_suggestion: a block to add to the GLOBAL ~/.claude/CLAUDE.md so Claude Code knows skills now live in SKILLS_DIR. slikk does not write it; offer to apply it after the user reviews.
        """
        return run_migrate(SKILLS_DIR, source=source, apply=apply,
                           copy=copy, link=link, rollback=rollback)


def main() -> None:
    """Console entry point (the `slikk` command runs the MCP server)."""
    mcp.run()


if __name__ == "__main__":
    main()
