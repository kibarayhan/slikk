"""
slikk_core.py

Pure logic for slikk's skill resolution: parsing SKILL.md frontmatter, building
an in-memory index, and resolving a name (exact or fuzzy) to skill metadata.

Deliberately has NO knowledge of MCP transport — kept separate so it can be
unit tested without the mcp package, and reused if the transport ever changes.
"""

from __future__ import annotations

import difflib
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Captures (opening fence, yaml block, closing fence) so callers that only want
# the parsed data and callers that need to rewrite the block in place (doctor)
# can share one regex. group(2) is the YAML body.
FRONTMATTER_RE = re.compile(r"^(---\s*\n)(.*?)(\n---\s*\n?)", re.DOTALL)


def split_frontmatter(text: str) -> tuple[dict | None, str | None, str]:
    """Split a markdown document into (frontmatter_dict, error, body).

    `frontmatter_dict` is None on any failure, in which case `error` describes
    why (no block / unparseable YAML / not a mapping). `body` is the text after
    the frontmatter block (the whole text when there is no block). The single
    source of truth for what a SKILL.md frontmatter block looks like."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return None, "no frontmatter block found", text
    body = text[match.end():]
    try:
        data = yaml.safe_load(match.group(2))
    except yaml.YAMLError as e:
        return None, f"yaml parse error: {e}", body
    if not isinstance(data, dict):
        return None, "frontmatter did not parse to a mapping", body
    return data, None, body


@dataclass
class SkillRecord:
    """A resolved skill. Fields mirror the frontmatter keys that Claude Code
    actually recognizes at runtime — plus id/path derived from the folder.

    Deliberately does NOT carry the custom convention fields (executable,
    entrypoint, permissions, depends_on, gated_by, calls_next,
    requires_confirmation): Claude Code ignores those, and runtime dependencies
    are driven by the SKILL.md *body* instructions, not structured metadata."""
    id: str
    path: str
    description: str = ""
    # Real Claude Code frontmatter fields:
    allowed_tools: list[str] | str | None = None   # allowed-tools
    user_invocable: bool = True                     # user-invocable
    argument_hint: str | None = None                # argument-hint
    model: str | None = None
    raw_frontmatter: dict[str, Any] = field(default_factory=dict)
    parse_error: str | None = None

    def read_content(self) -> tuple[str | None, str | None]:
        """Read the raw SKILL.md text (frontmatter + body), the same bytes a
        Read of skill_md_path would return. Returns (text, None) on success or
        (None, error) on an OS failure — never raises."""
        try:
            text = (Path(self.path) / "SKILL.md").read_text(
                encoding="utf-8", errors="replace"
            )
            return text, None
        except OSError as e:
            return None, f"read failed: {e}"

    def to_resolution_dict(self, include_content: bool = False) -> dict[str, Any]:
        """What gets returned to Claude on a successful resolve. Minimal by
        design — skill_md_path is all Claude needs; read it for everything else.

        include_content=True additionally inlines the SKILL.md body so the
        caller can execute without a second Read round-trip. The path is kept
        alongside the content so relative references inside the skill (sibling
        files, scripts) still resolve. A read failure is reported via
        content_error rather than dropping the (still-valid) path result."""
        result: dict[str, Any] = {
            "found": True,
            "id": self.id,
            "skill_md_path": str(Path(self.path) / "SKILL.md"),
        }
        if include_content:
            content, error = self.read_content()
            if error:
                result["content_error"] = error
            else:
                result["content"] = content
        return result


# The slash-command stub written per skill by sync_commands.
#
# Line 1 is the stub's *description* — Claude Code surfaces it in the
# always-loaded available-skills list, once per stub. Keep it a bare marker, not
# a sentence, so the catalog footprint stays near the bare-name floor. The
# execution guidance lives in the body (lines 2+), injected only when the
# command is actually invoked.
#
# A `/skillname` is an exact, known id, so the stub instructs a DIRECT Read of
# the skill's SKILL.md — no resolve_skill round-trip on the hot path. slikk's
# resolve_skill is named only as the fallback if that file is missing/moved.
# Lives in slikk_core (pure logic) so it can be rendered/asserted without
# importing the env-gated MCP server.
COMMAND_STUB_TEMPLATE = (
    'slikk skill\n'
    'Do NOT call the Skill tool. Read {skill_md_path} and follow its '
    'instructions. (If that file is missing, call '
    'mcp__slikk__resolve_skill(name="{id}") and Read the returned '
    'skill_md_path instead.) Arguments: $ARGUMENTS\n'
)


def render_command_stub(skill_id: str, skill_path: str) -> str:
    """Render the slash-command stub body for one skill.

    skill_path is the skill's directory (SkillRecord.path); the stub points at
    the SKILL.md inside it, matching the skill_md_path resolve_skill returns."""
    skill_md_path = str(Path(skill_path) / "SKILL.md")
    return COMMAND_STUB_TEMPLATE.format(id=skill_id, skill_md_path=skill_md_path)


def parse_skill_md(skill_md_path: Path) -> dict[str, Any]:
    """Parse the YAML frontmatter block out of a SKILL.md file.
    Returns {} (with no raise) if frontmatter is missing/malformed —
    callers should treat that as 'unparseable, skip or flag'."""
    try:
        text = skill_md_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return {"__error__": f"read failed: {e}"}

    data, error, _body = split_frontmatter(text)
    if error:
        return {"__error__": error}
    return data


def build_record(skill_dir: Path) -> SkillRecord:
    skill_md = skill_dir / "SKILL.md"
    fm = parse_skill_md(skill_md)

    if "__error__" in fm:
        return SkillRecord(
            id=skill_dir.name,
            path=str(skill_dir),
            parse_error=fm["__error__"],
        )

    return SkillRecord(
        id=skill_dir.name,
        path=str(skill_dir),
        description=str(fm.get("description", "")).strip(),
        allowed_tools=fm.get("allowed-tools", fm.get("allowed_tools")),
        user_invocable=bool(fm.get("user-invocable", fm.get("user_invocable", True))),
        argument_hint=fm.get("argument-hint", fm.get("argument_hint")),
        model=fm.get("model"),
        raw_frontmatter=fm,
    )


class SkillIndex:
    """In-memory index over a skills directory. Rebuilt on a cache-miss or
    on explicit refresh — not watched/streamed, since skill counts here are
    in the tens-to-hundreds, not large enough to need anything fancier."""

    def __init__(self, skills_dir: Path, cache_ttl_seconds: float = 30.0):
        self.skills_dir = Path(skills_dir)
        self.cache_ttl_seconds = cache_ttl_seconds
        self._records: dict[str, SkillRecord] = {}
        self._last_built: float = 0.0

    def _is_stale(self) -> bool:
        return (time.time() - self._last_built) > self.cache_ttl_seconds

    def _scan(self) -> dict[str, SkillRecord]:
        records: dict[str, SkillRecord] = {}
        if not self.skills_dir.exists():
            return records
        for entry in sorted(self.skills_dir.iterdir()):
            if not entry.is_dir():
                continue
            if (entry / "SKILL.md").exists():
                rec = build_record(entry)
                records[rec.id] = rec
        return records

    def refresh(self, force: bool = False) -> int:
        if force or self._is_stale() or not self._records:
            self._records = self._scan()
            self._last_built = time.time()
        return len(self._records)

    def get(self, skill_id: str) -> SkillRecord | None:
        self.refresh()
        return self._records.get(skill_id)

    def all_records(self) -> list[SkillRecord]:
        self.refresh()
        return list(self._records.values())

    def resolve(self, name: str, fuzzy_cutoff: float = 0.6, max_suggestions: int = 5,
                include_content: bool = False) -> dict[str, Any]:
        """Exact match first (case-insensitive), then fuzzy fallback against
        both skill ids and description text.

        include_content only affects the successful-resolution shape (it inlines
        the SKILL.md body); failed/ambiguous results are unchanged so the cheap
        disambiguation probe stays cheap."""
        self.refresh()

        if not name or not name.strip():
            return {"found": False, "error": "empty name", "suggestions": []}

        name_norm = name.strip().lower()

        # lowercase each id exactly once; first-wins on a case-only collision,
        # matching the previous in-order exact-match loop.
        lower_to_id: dict[str, str] = {}
        for rec_id in self._records:
            lower_to_id.setdefault(rec_id.lower(), rec_id)

        # 1. exact id match
        exact_id = lower_to_id.get(name_norm)
        if exact_id is not None:
            rec = self._records[exact_id]
            if rec.parse_error:
                return {
                    "found": False,
                    "error": f"skill '{exact_id}' exists but SKILL.md is unparseable: {rec.parse_error}",
                    "suggestions": [],
                }
            return rec.to_resolution_dict(include_content=include_content)

        # 2. fuzzy match against ids
        close = difflib.get_close_matches(name_norm, list(lower_to_id), n=max_suggestions, cutoff=fuzzy_cutoff)
        if close:
            # map back to original-cased ids, preserving record order
            close_ids = [rid for low, rid in lower_to_id.items() if low in close]
            # if there's a single unambiguous best match, resolve it directly
            if len(close_ids) == 1:
                rec = self._records[close_ids[0]]
                if not rec.parse_error:
                    result = rec.to_resolution_dict(include_content=include_content)
                    result["matched_via"] = "fuzzy"
                    result["query"] = name
                    return result
            return {
                "found": False,
                "error": f"no exact match for '{name}'",
                "suggestions": close_ids,
            }

        # 3. fallback: substring search over descriptions
        desc_matches = [
            rec.id for rec in self._records.values()
            if name_norm in rec.description.lower()
        ][:max_suggestions]
        if desc_matches:
            return {
                "found": False,
                "error": f"no exact match for '{name}'",
                "suggestions": desc_matches,
                "matched_via": "description_substring",
            }

        return {"found": False, "error": f"no skill found matching '{name}'", "suggestions": []}

    def list_all(self) -> list[dict[str, Any]]:
        """Cheap listing — id + description only, used for an empty-query
        search/browse case. Never includes full body or permissions detail."""
        self.refresh()
        return [
            {"id": r.id, "description": r.description}
            for r in self._records.values()
            if not r.parse_error
        ]
