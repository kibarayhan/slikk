"""
migrate.py

Safe relocation of skills from one SKILLS_DIR to another — the action that
slikk's relocate-and-resolve model actually needs. Moving (or copying) skills
to a new home is exactly where things break: any SKILL.md that hardcodes the old
base (e.g. ~/.claude/skills/<other>/...) becomes a stale reference relative to
the new home. This module couples the move with the reference rewrite and a
manifest so the operation is previewable, applied atomically per file, and
fully reversible.

Three modes, one entry point (`run_migrate`):
  - plan (apply=False, default): no filesystem change. Reports every dir that
    would move and every reference that would be rewritten, computed against the
    DESTINATION as the new SKILLS_DIR. This reuses doctor's stale-base detection
    verbatim (build_skill_path_re + _stale_base_in + _canonical_base): relative
    to the new home, the old base IS stale, so doctor's own logic produces the
    rewrite plan. No new detection code.
  - apply (apply=True): move (or copy, when copy=True) each skill dir into dest,
    rewrite every planned reference, sync nothing else. Writes a manifest
    (.slikk-migration.json in dest) recording every move + rewrite so it can be
    undone. Verifies + reports whether the source dir ends up empty (the whole
    point: an empty default dir means Claude Code loads zero skills at startup).
  - rollback (rollback=True): replay the newest manifest backwards — restore the
    original reference text, then move each skill dir back to its source.

Reference rewrites run over EVERY skill (movers and stayers alike), so a skill
you are NOT moving that points into one you ARE moving is fixed too — otherwise
migration would fix the movers and silently break the stayers.

Deliberately has NO knowledge of MCP transport — kept separate and unit-testable
like slikk_core / doctor.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from doctor import (
    _canonical_base,
    _stale_base_in,
    build_skill_path_re,
)

MANIFEST_NAME = ".slikk-migration.json"

# Where skills most commonly live before relocation — Claude Code's default
# skills folder. Used as the `source` default so the typical user need not pass
# it: they configured SKILLS_DIR (the destination) at install time, and migrate
# pulls their existing skills into it from here.
DEFAULT_SOURCE = "~/.claude/skills"

# Bundled files we will scan for stale base references. A skill's own scripts /
# config can hardcode the old base just like SKILL.md, and moving the skill
# breaks them too — so they must be rewritten in lockstep. Restricted to text
# formats by extension; anything else (and anything that fails to decode as
# UTF-8) is left untouched so we never corrupt a binary asset.
TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".py", ".js", ".ts", ".tsx", ".jsx",
    ".sh", ".bash", ".zsh", ".json", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".conf", ".env", ".xml", ".html", ".css", ".rb", ".pl",
    ".lua", ".r", ".sql", ".tpl", ".template", ".jinja", ".j2",
}
MAX_SCAN_BYTES = 2 * 1024 * 1024  # skip absurdly large files (e.g. data blobs)


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------

def _skill_dirs(d: Path) -> list[Path]:
    """Immediate subdirs of `d` that are loadable skills (have a SKILL.md)."""
    if not d.exists():
        return []
    return sorted(p for p in d.iterdir() if p.is_dir() and (p / "SKILL.md").exists())


def _scan_files(skill_dir: Path) -> list[Path]:
    """Every bundled text file in a skill worth scanning for stale references —
    SKILL.md plus scripts/config/etc. Ordered with SKILL.md first for readable
    plans. Symlinks are skipped (their target moves with the dir or is external;
    rewriting through a link would edit the wrong file)."""
    out: list[Path] = []
    md = skill_dir / "SKILL.md"
    if md.exists():
        out.append(md)
    for p in sorted(skill_dir.rglob("*")):
        if p == md or p.is_symlink() or not p.is_file():
            continue
        if p.suffix.lower() not in TEXT_EXTS:
            continue
        try:
            if p.stat().st_size > MAX_SCAN_BYTES:
                continue
        except OSError:
            continue
        out.append(p)
    return out


def _read_text(p: Path) -> str | None:
    """Read a file as UTF-8, returning None if it isn't decodable text (so binary
    assets that slipped past the extension filter are never rewritten)."""
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _planned_rewrites(text: str, dest: Path) -> list[dict[str, str]]:
    """Every distinct reference in `text` whose base is stale relative to `dest`,
    paired with its rewritten form. Reuses doctor's matcher + canonicaliser so the
    plan is identical to what `doctor` would auto-fix if dest were the SKILLS_DIR.

    Returns a list of {"from": <full matched path>, "to": <rewritten path>}, with
    each distinct `from` reported once (the apply step replaces all occurrences).
    """
    skill_path_re = build_skill_path_re(dest)
    canonical_base = _canonical_base(dest)
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for m in skill_path_re.finditer(text):
        full = m.group(0)
        if full in seen:
            continue
        stale_base = _stale_base_in(full, dest)
        if stale_base is None:
            continue  # already points at dest (idempotent — nothing to rewrite)
        fixed = canonical_base + full[len(stale_base):]
        if fixed == full:
            continue
        seen.add(full)
        out.append({"from": full, "to": fixed})
    return out


CLAUDE_MD_GLOBAL = "~/.claude/CLAUDE.md"

# Guidance for the consuming agent (Claude Code) on how to apply the suggestion.
CLAUDE_MD_APPLY_HINT = (
    f"Add claude_md_suggestion to the GLOBAL CLAUDE.md ({CLAUDE_MD_GLOBAL}) — the "
    "move is machine-wide, so it belongs at the global level. If that file already "
    "has skill-resolution guidance (a section pointing at a skills dir or slikk), "
    "RECONCILE/UPDATE it in place rather than appending a duplicate. slikk does not "
    "write the file; apply it after the user reviews."
)


def claude_md_snippet(dest: Path) -> str:
    """A ready-to-paste CLAUDE.md block telling Claude Code that skills now live
    in SKILLS_DIR and should be resolved via the slikk MCP, not expected in the
    default ~/.claude/skills. slikk only SUGGESTS this text — the consuming agent
    (Claude Code) writes it to the user's CLAUDE.md on their confirmation.

    Recommended target is the GLOBAL CLAUDE.md (~/.claude/CLAUDE.md): the move is
    machine-wide (the default skills folder is emptied for every project), so the
    guidance belongs at the global level, not in one project's CLAUDE.md."""
    # portable ~-form when under home, else absolute (matches how refs are rewritten)
    shown = _canonical_base(dest)
    return (
        "## Skills (managed by slikk)\n\n"
        "**IMPORTANT — this OVERRIDES the default `/skillname` reflex.** When the "
        "user\n"
        "types `/<skillname>` or otherwise names a skill, do NOT call the built-in\n"
        "`Skill` tool. These custom skills are not in the default "
        "`~/.claude/skills`;\n"
        f"they live in `{shown}/<name>/SKILL.md`. Invoke a skill by reading that\n"
        "file and following it — never via the `Skill` tool.\n\n"
        "For any skill request:\n"
        f"1. If the name is known/exact: `Read {shown}/<name>/SKILL.md` directly.\n"
        "   This is the normal case for an explicit `/<skillname>`. Go STRAIGHT to "
        "the\n"
        "   `Read` as your first action — do NOT `ls`, `Glob`, `find`, or otherwise "
        "list\n"
        f"   `{shown}/` to \"confirm\" the skill exists first. The `Read` itself is\n"
        "   the existence check: if it succeeds, follow the file; if and only if it "
        "fails\n"
        "   (file not found), fall back to rule 2.\n"
        "2. If the name is ambiguous or unknown — OR a direct `Read` from rule 1 "
        "failed:\n"
        "   call the **slikk** MCP's `resolve_skill(name=\"<query>\")` — fuzzy "
        "matching\n"
        "   finds the closest skill, returning its `SKILL.md` path to read. Do not "
        "use\n"
        "   slikk when the name is already exact (rule 1) — just `Read` it.\n"
        "3. Execute the instructions using the allowed tools in the skill's\n"
        "   frontmatter.\n\n"
        "Do not assume skills are loadable from the default folder, and do not\n"
        "call the built-in `Skill` tool for these custom skills.\n"
    )


# Tells the consuming agent how to present + act on next_steps.
NEXT_STEPS_HINT = (
    "Present EVERY step below to the user (don't drop or merge any). For steps "
    "with automatable=true, offer to do it for them — you can edit the slikk MCP "
    "registration JSON (e.g. the user/global ~/.claude.json entry, or the project "
    ".mcp.json) — and apply it after they confirm. Any registration change needs "
    "the slikk server to reconnect (requires_reconnect=true) before it takes "
    "effect; tell the user that."
)


def _next_steps(op: str) -> list[dict[str, Any]]:
    """Suggested follow-ups after a successful migration, as structured objects so
    the consuming agent renders them all and can act on the automatable ones.
    Empty for link runs (those don't change where the user's own skills load from).

    Each step: id, title, detail, automatable (agent can do it by editing the
    registration), action (the concrete config change), requires_reconnect."""
    if op == "link":
        return []
    return [
        {
            "id": "update_claude_md",
            "title": "Add the skills note to your global CLAUDE.md",
            "detail": "Without it Claude Code won't know skills moved out of the "
                      "default folder. See claude_md_suggestion / claude_md_apply_hint.",
            "automatable": True,
            "action": f"Merge claude_md_suggestion into {CLAUDE_MD_GLOBAL} "
                      "(reconcile with any existing skills section, don't duplicate).",
            "requires_reconnect": False,
        },
        {
            "id": "reconnect",
            "title": "Restart / reconnect Claude Code",
            "detail": "A fresh session loads the now-empty default folder and the "
                      "updated CLAUDE.md. Until then this session uses the old layout.",
            "automatable": False,
            "action": "",
            "requires_reconnect": True,
        },
        {
            "id": "verify_doctor",
            "title": "Optional: run doctor to verify nothing broke",
            "detail": "A migration rewrites many references, so a health-check is "
                      "worth it. Anything flagged is most likely a pre-existing "
                      "broken reference, not migration damage.",
            "automatable": True,
            "action": "If ENABLE_DOCTOR isn't set, add ENABLE_DOCTOR=1 to the "
                      "registration (then reconnect); once enabled, run the doctor tool.",
            "requires_reconnect": True,
        },
        {
            "id": "sync_commands",
            "title": "Optional: show migrated skills in / autocomplete",
            "detail": "Migrated skills won't appear in slash-command autocomplete "
                      "until synced.",
            "automatable": True,
            "action": "Add ENABLE_SYNC_COMMANDS=1 to the registration (then "
                      "reconnect), then run the sync_commands tool. Ask the user "
                      "which skills to surface — set SYNC_COMMANDS_WHITELIST for "
                      "only-these, or SYNC_COMMANDS_BLACKLIST to hide noisy ones.",
            "requires_reconnect": True,
        },
        {
            "id": "cleanup_flags",
            "title": "Optional cleanup: trim the tool surface once setup is done",
            "detail": "migrate and doctor are setup/maintenance tools, not needed "
                      "for day-to-day resolution.",
            "automatable": True,
            "action": "In the registration, SET these flags to 0 (do not delete "
                      "the keys — keep them visible so they're easy to flip back "
                      "on): ENABLE_MIGRATE=0 (set to 1 again to migrate another "
                      "source) and/or ENABLE_DOCTOR=0 (set to 1 to re-run the "
                      "health-check), then reconnect.",
            "requires_reconnect": True,
        },
    ]


def plan_migration(src: Path, dest: Path) -> dict[str, Any]:
    """Compute the move + rewrite plan without touching the filesystem.

    Scans EVERY skill under `src` (movers) so references between them are
    rewritten relative to `dest`. Returns a structured, previewable plan."""
    src, dest = Path(src), Path(dest)
    movers = _skill_dirs(src)
    moving_ids = {p.name for p in movers}

    moves: list[dict[str, str]] = []
    rewrites: list[dict[str, Any]] = []
    total_refs = 0

    for sd in movers:
        target = dest / sd.name
        moves.append({"skill": sd.name, "from": str(sd), "to": str(target)})
        for f in _scan_files(sd):
            text = _read_text(f)
            if text is None:
                continue
            refs = _planned_rewrites(text, dest)
            if refs:
                total_refs += len(refs)
                rewrites.append({
                    "skill": sd.name,
                    "file": f.relative_to(sd).as_posix(),  # rel path within the skill
                    "refs": refs,
                })

    collisions = [m["skill"] for m in moves if (dest / m["skill"]).exists()]

    if movers:
        source_note = (
            f"Scanned source '{src}'. To migrate from a different folder instead "
            "(e.g. another harness's skills dir), pass source=\"<path>\"; with no "
            "source it defaults to ~/.claude/skills."
        )
    else:
        source_note = (
            f"No skills found in source '{src}'. If your skills live elsewhere, "
            "re-run with source=\"<that folder>\" — migrate only defaults to "
            "~/.claude/skills."
        )

    return {
        "mode": "plan",
        "src": str(src),
        "dest": str(dest),
        "skill_count": len(movers),
        "source_note": source_note,
        "moving_ids": sorted(moving_ids),
        "moves": moves,
        "rewrites": rewrites,
        "rewrite_count": total_refs,
        "collisions": collisions,
        "src_will_be_empty": _would_src_empty(src, moving_ids),
        "recommended_mode": "move",
        "placement_options": {
            "move (recommended)": "apply=true — relocate the dirs into SKILLS_DIR "
                    "and rewrite stale refs; the source dir ends up empty. This is "
                    "the normal setup; use it unless you have a specific reason not "
                    "to.",
            "copy (only if you want to keep the originals)": "apply=true, copy=true "
                    "— duplicate into SKILLS_DIR and rewrite; leaves a second copy "
                    "behind in the source.",
            "link (only for another harness's skills)": "apply=true, link=true — "
                    "symlink each skill into SKILLS_DIR, leaving the real dir in "
                    "place (originals untouched, refs NOT rewritten). Only for "
                    "skills owned by a different agent harness that you want "
                    "visible without relocating. Not for your own skills.",
        },
        "claude_md_suggestion": claude_md_snippet(dest),
        "claude_md_target": CLAUDE_MD_GLOBAL,
        "claude_md_apply_hint": CLAUDE_MD_APPLY_HINT,
        "note": (
            "Dry run — nothing changed. Completing this migration has TWO parts; "
            "present BOTH to the user, not just the placement choice:\n"
            "(1) PLACEMENT — show ALL THREE modes (move, copy, link) so none is "
            "hidden, mark MOVE as the recommended default, and don't pre-select "
            "copy or link (copy keeps originals; link/symlink is only for importing "
            "another harness's folder). Apply with apply=true (move), "
            "apply=true+copy=true, or apply=true+link=true.\n"
            "(2) CLAUDE.md — after applying, the global ~/.claude/CLAUDE.md must get "
            "the `claude_md_suggestion` block (see claude_md_apply_hint) or Claude "
            "Code won't know where skills went. Mention this as part of the plan, "
            "and offer to apply it once the move is done.\n"
            "A collision means a skill of that name already exists in dest; resolve "
            "it before applying."
        ),
    }


def _would_src_empty(src: Path, moving_ids: set[str]) -> bool:
    """True if moving every skill leaves no skill dirs behind in src (the payoff:
    Claude Code then loads zero skills from the default dir at startup)."""
    remaining = [p for p in _skill_dirs(src) if p.name not in moving_ids]
    return not remaining


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

def _load_manifest(dest: Path) -> dict[str, Any]:
    """Read dest's accumulating manifest, or return a fresh empty one. The manifest
    holds a LIST of runs so multiple migrations into the same SKILLS_DIR (e.g. from
    different source folders) each get their own undoable record."""
    p = dest / MANIFEST_NAME
    if p.exists():
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(m, dict) and isinstance(m.get("runs"), list):
                return m
        except (OSError, ValueError):
            pass
    return {"version": 2, "runs": []}


def apply_migration(src: Path, dest: Path, copy: bool = False,
                    link: bool = False) -> dict[str, Any]:
    """Perform one migration run and append it to dest's manifest.

    Placement op depends on the flags:
      - move (default): relocate each skill dir into dest; src ends up empty.
      - copy=True:      duplicate into dest, leaving originals in place.
      - link=True:      symlink each skill into dest, leaving the real dir where
                        it is. Intended for folders owned by ANOTHER agent harness
                        you want visible in SKILLS_DIR without relocating. The
                        originals are never touched, so references inside them are
                        NOT rewritten (rewriting would edit another tool's files).

    Move/copy rewrite stale path references at the new location; link does not.
    The manifest accumulates one run per call so multi-source migrations each stay
    independently reversible."""
    src, dest = Path(src), Path(dest)
    if copy and link:
        return {"mode": "apply", "ok": False,
                "error": "copy and link are mutually exclusive."}
    plan = plan_migration(src, dest)
    if plan["collisions"]:
        return {
            "mode": "apply",
            "ok": False,
            "error": "destination already contains skills with these names",
            "collisions": plan["collisions"],
            "hint": "Rename/remove the conflicting dest skills, then re-run.",
        }

    op = "link" if link else ("copy" if copy else "move")
    dest.mkdir(parents=True, exist_ok=True)
    manifest_path = dest / MANIFEST_NAME
    manifest = _load_manifest(dest)
    run: dict[str, Any] = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "src": str(src),
        "dest": str(dest),
        "op": op,
        "moves": [],       # {skill, from, to, op}
        "rewrites": [],    # {skill, file, from, to, count}
    }

    def _flush():
        # persist after every step so an interruption still leaves an undoable
        # record; the in-progress run is the last element of runs.
        out = {**manifest, "runs": manifest["runs"] + [run]}
        manifest_path.write_text(json.dumps(out, indent=2), encoding="utf-8")

    # 1. place each skill dir (move / copy / link) ------------------------
    for mv in plan["moves"]:
        frm, to = Path(mv["from"]), Path(mv["to"])
        if to.exists() or to.is_symlink():
            continue  # collision already ruled out; defensive
        if link:
            to.symlink_to(frm, target_is_directory=True)
        elif copy:
            shutil.copytree(frm, to, symlinks=True)
        else:
            shutil.move(str(frm), str(to))
        run["moves"].append({**mv, "op": op})
        _flush()

    # 2. rewrite references — move/copy only. Link leaves originals untouched.
    if not link:
        for rw in plan["rewrites"]:
            fpath = dest / rw["skill"] / rw["file"]
            if not fpath.exists():
                continue
            text = _read_text(fpath)
            if text is None:
                continue
            changed = False
            for ref in rw["refs"]:
                frm, to = ref["from"], ref["to"]
                if frm == to or frm not in text:
                    continue
                n = text.count(frm)
                text = text.replace(frm, to)
                changed = True
                run["rewrites"].append(
                    {"skill": rw["skill"], "file": rw["file"],
                     "from": frm, "to": to, "count": n})
            if changed:
                fpath.write_text(text, encoding="utf-8")
                _flush()

    # commit the completed run
    manifest["runs"].append(run)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    next_steps = _next_steps(op)

    src_empty = _would_src_empty(src, set(plan["moving_ids"])) if op == "move" else False
    note = {
        "move": ("Moved. Source dir now has no skills — Claude Code will load 0 "
                 "skills from it at startup." if src_empty else
                 "Moved, but other skills remain in src."),
        "copy": "Copied — originals left in place; src NOT emptied.",
        "link": ("Symlinked into SKILLS_DIR — originals untouched where they live. "
                 "References inside them were not rewritten."),
    }[op]
    return {
        "mode": "apply",
        "ok": True,
        "op": op,
        "src": str(src),
        "dest": str(dest),
        "skills_placed": len(run["moves"]),
        "refs_rewritten": sum(r["count"] for r in run["rewrites"]),
        "manifest": str(manifest_path),
        "runs_recorded": len(manifest["runs"]),
        "src_empty": src_empty,
        "rollback": (
            "To undo: call migrate with rollback=true — it reverses THIS run (the "
            f"most recent of {len(manifest['runs'])} recorded); call it again to "
            "step back through earlier runs. Note: the CLAUDE.md edit is separate — "
            "slikk doesn't track it, so revert that block by hand if you roll back."
        ),
        "claude_md_suggestion": claude_md_snippet(dest),
        "claude_md_target": CLAUDE_MD_GLOBAL,
        "claude_md_apply_hint": CLAUDE_MD_APPLY_HINT,
        "next_steps": next_steps,
        "next_steps_hint": NEXT_STEPS_HINT if next_steps else "",
        "note": note + " When reporting this result to the user, ALWAYS include "
                "the `rollback` line as a visible 'To undo' callout (don't bury or "
                "omit it). Also surface claude_md_suggestion / claude_md_apply_hint "
                "for the CLAUDE.md update and every entry in next_steps (see "
                "next_steps_hint).",
    }


# ---------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------

def rollback_migration(dest: Path) -> dict[str, Any]:
    """Undo the MOST RECENT migration run recorded in dest's manifest, and remove
    just that run. Repeated calls step back through earlier runs (so multi-source
    migrations unwind one at a time, newest first). The manifest is deleted only
    once no runs remain."""
    dest = Path(dest)
    manifest_path = dest / MANIFEST_NAME
    if not manifest_path.exists():
        return {"mode": "rollback", "ok": False,
                "error": f"no manifest at {manifest_path}"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"mode": "rollback", "ok": False,
                "error": "manifest is unreadable/corrupt."}

    # Support both the v2 accumulating shape and a legacy single-run manifest.
    runs = manifest.get("runs")
    if not isinstance(runs, list):
        runs = [manifest]  # legacy v1: treat the whole doc as one run

    if not runs:
        manifest_path.unlink()
        return {"mode": "rollback", "ok": False, "error": "no runs to undo."}

    run = runs.pop()  # newest first
    op = run.get("op", "move")

    # 1. revert reference rewrites (to -> from) — move/copy runs only -----
    reverted = 0
    for rw in reversed(run.get("rewrites", [])):
        fpath = dest / rw["skill"] / rw.get("file", "SKILL.md")
        if not fpath.exists():
            continue
        text = _read_text(fpath)
        if text is None:
            continue
        if rw["to"] in text:
            text = text.replace(rw["to"], rw["from"])
            fpath.write_text(text, encoding="utf-8")
            reverted += rw.get("count", 1)

    # 2. undo dir placement ----------------------------------------------
    restored = 0
    for mv in reversed(run.get("moves", [])):
        frm, to = Path(mv["from"]), Path(mv["to"])  # frm=original src, to=dest
        mvop = mv.get("op", op)
        if mvop == "link":
            if to.is_symlink():
                to.unlink()  # remove the link; the real dir is untouched
                restored += 1
        elif mvop == "copy":
            if to.exists():
                shutil.rmtree(to)  # original still at src; drop the copy
                restored += 1
        else:  # move
            if to.exists():
                frm.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(to), str(frm))
                restored += 1

    # 3. persist the shrunken manifest, or remove it when empty ----------
    remaining = len(runs)
    if remaining:
        manifest["runs"] = runs
        manifest.setdefault("version", 2)
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    else:
        manifest_path.unlink()

    return {
        "mode": "rollback",
        "ok": True,
        "op": op,
        "skills_restored": restored,
        "refs_reverted": reverted,
        "runs_remaining": remaining,
        "note": (f"Rolled back the most recent run ({op}). "
                 + (f"{remaining} earlier run(s) still recorded — roll back again "
                    "to undo them." if remaining else "Manifest consumed.")),
    }


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------

def run_migrate(dest: Path, source: str | None = None, apply: bool = False,
                copy: bool = False, link: bool = False,
                rollback: bool = False) -> dict[str, Any]:
    """Dispatch to plan / apply / rollback.

    The DESTINATION is fixed: it is the configured SKILLS_DIR — the permanent
    home the user set up at install time and that `resolve_skill` reads from. The
    SOURCE is where the skills currently live (usually Claude Code's default
    folder) and is the only variable; migrate pulls skills from source into the
    configured SKILLS_DIR. Can be run repeatedly with different sources to
    consolidate several folders into one SKILLS_DIR; each run is recorded
    separately and rollback undoes the most recent run first.

    dest     : the configured SKILLS_DIR (the install target). Supplied by the
               server, not the user.
    source   : where skills are now. Defaults to ~/.claude/skills. The user only
               passes this if their skills live somewhere non-standard.
    apply    : False -> dry-run plan; True -> perform the migration.
    copy     : copy instead of move (safer first run; leaves originals intact).
    link     : symlink each skill into SKILLS_DIR instead of moving — leaves the
               real dir where it is (for folders owned by another agent harness).
               Originals are not touched, so their references are not rewritten.
    rollback : undo the most recent migration run recorded in the SKILLS_DIR
               manifest. Run again to step back through earlier runs.
    """
    dest = Path(os.path.expanduser(str(dest)))
    if rollback:
        return rollback_migration(dest)

    src = Path(os.path.expanduser(source if source else DEFAULT_SOURCE))

    if not src.exists():
        return {"ok": False,
                "error": f"source '{src}' does not exist.",
                "hint": "Pass source= the folder where your skills currently live."}
    if dest.resolve() == src.resolve():
        return {
            "ok": False,
            "error": "destination (SKILLS_DIR) is the same as the source.",
            "hint": ("Set SKILLS_DIR to the NEW folder you want skills to live "
                     "in (the install target), then run migrate to pull them "
                     f"there from {src}. Right now both point at the same place, "
                     "so there is nothing to move."),
        }

    if apply:
        return apply_migration(src, dest, copy=copy, link=link)
    return plan_migration(src, dest)
