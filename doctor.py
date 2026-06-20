"""
doctor.py

Health-check / lint logic for slikk. Separate from slikk_core
so it stays unit-testable and the resolver's read-only resolve path is never
entangled with the (optionally) file-writing fix path.

What `diagnose` checks, per skill, in roughly "will break at runtime" order:

  1. unloadable        - SKILL.md missing, no frontmatter block, or YAML parse
                         error. The resolver drops these entirely (invisible to
                         list_skills / resolve_skill), so nothing can invoke them.
  2. missing_skill_ref - a reference to another skill that doesn't exist:
                         * permissions.spawns entries
                         * ~/.claude/skills/<other>/... paths (in permissions or body)
  3. missing_local_file- a path the body tells Claude to read/run that should
                         exist in THIS skill's own directory but doesn't
                         (e.g. scripts/foo.py, config/services.json, run.py).

Each missing-file finding is classified hard vs illustrative:
  * hard        - appears inside a fenced code block, or on a line that is an
                  actual read/run instruction (Read/run/cat/python3/bash `path`).
                  These are the ones that fail during invocation.
  * illustrative- appears only in prose, a table, or a comment. Reported at
                  lower severity; likely a false positive for "will break".

Every issue carries a `suggestion`. A subset are flagged `auto_fixable`; when
`apply=True` only those safe fixes are written:
  * unloadable / no-frontmatter  -> prepend a minimal frontmatter block
  * spawn rename                  -> a unique close-match existing skill is
                                    substituted (e.g. ticket-intake ->
                                    ticket-intake-pipeline)
Risky fixes (deleting refs, creating missing skills/files, repointing oracle
paths) are NEVER auto-applied — they stay as suggestions only.
"""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from slikk_core import FRONTMATTER_RE, split_frontmatter

# The conventional Claude skills location, recognized in addition to the actual
# configured SKILLS_DIR so a skill that still hardcodes the old convention is
# flagged and rewritten to the real base.
CONVENTIONAL_SKILLS_BASES = ("~/.claude/skills", "/.claude/skills", ".claude/skills")

# Trailing segment of a referenced skill path: <name>(/<rest>)?
_SKILL_NAME_TAIL = r"([A-Za-z0-9_:.\-]+)((?:/[^\s`'\"]*)?)"

# Default matcher (conventional bases only) — used when no SKILLS_DIR-derived
# matcher is available. build_skill_path_re() produces the real per-run matcher.
SKILL_PATH_RE = re.compile(r"~?/?\.claude/skills/" + _SKILL_NAME_TAIL)


def _home_relative(path: str) -> str | None:
    """The '~'-prefixed form of `path` when it lives under $HOME, else None.
    `path` must already have any trailing slash stripped."""
    home = os.path.expanduser("~").rstrip("/")
    if path == home or path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return None


# The path-derived helpers below are pure functions of skills_dir (constant for
# a whole run), so they're cached — the skill-path regex in particular is
# compiled once instead of once per skill scanned.
@lru_cache(maxsize=None)
def _base_forms(skills_dir: Path) -> tuple[str, ...]:
    """All textual prefixes that denote 'the skills directory' in a reference:
    the configured SKILLS_DIR (absolute and ~-relative forms) plus the
    conventional ~/.claude/skills bases. Longest first so the most specific base
    matches before a shorter conventional one. Each WITHOUT a trailing slash."""
    sd = str(skills_dir).rstrip("/")
    forms = [sd]
    tilde = _home_relative(sd)
    if tilde:
        forms.append(tilde)
    # conventional .claude/skills/<dir-name> forms (correct when the dir lives
    # under ~/.claude/skills), then the bare conventional bases (stale).
    name = Path(skills_dir).name
    if name and name != "skills":
        forms += [b.rstrip("/") + "/" + name for b in CONVENTIONAL_SKILLS_BASES]
    for b in CONVENTIONAL_SKILLS_BASES:
        if b.rstrip("/") not in forms:
            forms.append(b.rstrip("/"))
    # de-dup preserving order, longest-first
    seen, out = set(), []
    for f in sorted(forms, key=len, reverse=True):
        if f not in seen:
            seen.add(f)
            out.append(f)
    return tuple(out)


@lru_cache(maxsize=None)
def build_skill_path_re(skills_dir: Path) -> re.Pattern:
    """A regex matching any reference to a skill living under SKILLS_DIR or the
    conventional ~/.claude/skills, capturing (skill_name, rest_of_path)."""
    alt = "|".join(re.escape(b) for b in _base_forms(skills_dir))
    return re.compile(r"(?:" + alt + r")/" + _SKILL_NAME_TAIL)


@lru_cache(maxsize=None)
def _canonical_base(skills_dir: Path) -> str:
    """The single correct base string to rewrite references to — ~-relative when
    SKILLS_DIR is under $HOME, else absolute. No trailing slash."""
    sd = str(skills_dir).rstrip("/")
    return _home_relative(sd) or sd

# bare relative resource paths a skill bundles in its OWN directory. Restricted
# to directory-prefixed asset paths (scripts/, config/, ...) to avoid flagging
# project files (package.json, CLAUDE.md), generic prose filenames, and outputs
# the skill itself writes (report.md, brief.md).
LOCAL_ASSET_DIRS = "scripts|config|assets|templates|data|bin|lib|prompts|schemas"
LOCAL_PATH_RE = re.compile(
    rf"(?<![\w./~])((?:{LOCAL_ASSET_DIRS})/[A-Za-z0-9_./*\-]+)"
)

# verbs that mean "this file must already exist" (read/execute), as opposed to
# write/create verbs which produce the file and must NOT be flagged.
READ_RUN_RE = re.compile(
    r"\b(read|open|load|cat|source|import|run|exec|execute|python3?|bash|sh|node|"
    r"\./)\b", re.IGNORECASE
)
WRITE_VERB_RE = re.compile(
    r"\b(write|writes|create|creates|created|generate|generates|produce|produces|"
    r"output|outputs|save|saves|persist|persists|append|appends|>>?|tee)\b",
    re.IGNORECASE,
)

# lines that are genuine read/run instructions (used for cross-skill body refs)
HARD_INSTRUCTION_RE = READ_RUN_RE

# a command immediately preceding a bare asset path (e.g. `python3 scripts/x.py`),
# used to require command/backtick context before flagging a missing local file.
_CMD_CTX_RE = re.compile(r"(python3?|bash|sh|node|\./|source|cat)\s*$")

SEVERITY_ORDER = {"unloadable": 0, "dangling_symlink": 1, "missing_skill_ref": 2,
                  "missing_local_file": 3, "stale_prefix": 4}


@dataclass
class Issue:
    skill: str
    category: str            # unloadable | missing_skill_ref | missing_local_file
    severity: str            # critical | high | medium | low
    location: str            # frontmatter | permissions.spawns | permissions.reads | body:line N
    detail: str
    reference: str = ""      # the offending token/path
    classification: str = "" # hard | illustrative | "" (n/a)
    suggestion: str = ""
    auto_fixable: bool = False
    fix_kind: str = ""       # add_frontmatter | rename_spawn | "" (manual)
    fix_payload: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if not d["fix_payload"]:
            d.pop("fix_payload")
        return d


_TEMPLATE_RE = re.compile(r"\{[^}]*\}|\$\{[^}]*\}|<[^>]+>|\$[A-Z_]+|\b[A-Z][A-Z0-9_]{3,}\b")
# dirs a skill creates/writes at runtime — not bundled assets, so absence is normal
_RUNTIME_DIRS = ("memory/", "reports/", "history/", "sessions/", "logs/",
                 "output/", "outputs/", "cache/", "tmp/", "state/", "snapshots/")


def _is_templated(rel: str) -> bool:
    return bool(_TEMPLATE_RE.search(rel))


def _is_runtime_dir(rel: str) -> bool:
    r = rel.lstrip("/")
    return any(r.startswith(d) or f"/{d}" in r for d in _RUNTIME_DIRS)


@lru_cache(maxsize=None)
def _correct_base_prefixes(skills_dir: Path) -> tuple[str, ...]:
    """Prefix strings (with trailing slash) that already point at the configured
    SKILLS_DIR. A reference starting with one of these is already correct and must
    NOT be rewritten (keeps the rewrite idempotent).

    Includes:
      - the literal SKILLS_DIR (absolute and ~-relative forms), and
      - the conventional `.claude/skills/<dir-name>` forms, where <dir-name> is
        SKILLS_DIR's own final component. This covers the common case where the
        dir lives under ~/.claude/skills (e.g. ~/.claude/skills/.archive): a
        reference using that conventional path is already correct, and the
        trailing segment is the directory name — not a skill to flag."""
    sd = str(skills_dir).rstrip("/")
    forms = {sd + "/"}
    tilde = _home_relative(sd)
    if tilde:
        forms.add(tilde + "/")
    name = Path(skills_dir).name
    if name and name != "skills":
        for b in CONVENTIONAL_SKILLS_BASES:
            forms.add(b.rstrip("/") + "/" + name + "/")
    return tuple(forms)


def _stale_base_in(full_path: str, skills_dir: Path) -> str | None:
    """If `full_path` references a skill via a base that is NOT the configured
    SKILLS_DIR (e.g. the conventional ~/.claude/skills when skills actually live
    elsewhere), return that stale base string (no trailing slash). Returns None
    when the path already uses the correct SKILLS_DIR base."""
    if full_path.startswith(_correct_base_prefixes(skills_dir)):
        return None
    # not under a correct base, so any base form that still matches is a stale
    # (conventional) one — a correct base would have returned above.
    for base in _base_forms(skills_dir):
        if full_path.startswith(base + "/"):
            return base
    return None


def _norm(ref: str) -> str:
    return ref.strip().strip("/").strip()


def _known(ref: str, ids: set[str]) -> bool:
    ref = _norm(ref)
    if not ref:
        return True
    if ref in ids:
        return True
    base = ref.split(":")[-1]
    if base in ids:
        return True
    return any(k.split(":")[-1] == ref for k in ids)


def _suggest_skill(ref: str, ids: set[str]) -> str | None:
    """Single unambiguous close match -> that id, else None.

    Prefers a prefix/superset match (ticket-intake -> ticket-intake-pipeline).
    Uses a high fuzzy cutoff so unrelated names (oracle vs trace) are not
    suggested — a wrong rename is worse than no suggestion."""
    pref = [c for c in ids if c == ref + "-pipeline"
            or c.startswith(ref + "-") or c.startswith(ref + ":")]
    if len(pref) == 1:
        return pref[0]
    cands = difflib.get_close_matches(ref, sorted(ids), n=2, cutoff=0.8)
    return cands[0] if len(cands) == 1 else None


# ---------------------------------------------------------------------------
# body scanning
# ---------------------------------------------------------------------------

def _code_fence_lines(body: str) -> set[int]:
    """1-based line numbers that fall inside ``` fenced blocks."""
    inside, fenced = False, set()
    for i, line in enumerate(body.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            inside = not inside
            continue
        if inside:
            fenced.add(i)
    return fenced


def _classify(line: str, lineno: int, fenced: set[int]) -> str:
    if lineno in fenced:
        return "hard"
    return "hard" if HARD_INSTRUCTION_RE.search(line) else "illustrative"


# ---------------------------------------------------------------------------
# core per-skill diagnosis
# ---------------------------------------------------------------------------

def diagnose_skill(skill_dir: Path, ids: set[str],
                   skills_dir: Path | None = None,
                   extra_roots: tuple[Path, ...] = ()) -> list[Issue]:
    sid = skill_dir.name
    skills_dir = Path(skills_dir) if skills_dir is not None else skill_dir.parent

    def _bundled_exists(rel: str) -> bool:
        """A bundled file counts as present if it's in the skill dir, or under
        any extra search root (e.g. ~/.claude/<sid>/rel or ~/.claude/rel) — this
        is how skills that keep their scripts outside SKILLS_DIR still resolve at
        runtime."""
        if (skill_dir / rel).exists():
            return True
        for root in extra_roots:
            if (root / sid / rel).exists() or (root / rel).exists():
                return True
        return False
    # The correct base to rewrite references to (portable ~ form when SKILLS_DIR
    # is under $HOME, else absolute), and the per-run matcher for skill-path refs.
    canonical_base = _canonical_base(skills_dir)        # e.g. ~/Downloads/claude-code-skills
    skill_path_re = build_skill_path_re(skills_dir)
    md = skill_dir / "SKILL.md"
    issues: list[Issue] = []

    def _check_prefix(value: str, target: str, location: str,
                      severity: str, lineno: int | None = None):
        """If `value` references a skill via a base that doesn't match the
        configured SKILLS_DIR (e.g. the conventional ~/.claude/skills when skills
        actually live elsewhere), emit a rewrite issue. Auto-fixable ONLY when
        the target skill actually exists — a correct base pointing at a missing
        skill is not really a fix."""
        m = skill_path_re.search(value)
        if not m:
            return
        stale_base = _stale_base_in(value[m.start():], skills_dir)
        if stale_base is None:
            return  # already uses the correct SKILLS_DIR base (idempotent)
        fixed = value[:m.start()] + canonical_base + value[m.start() + len(stale_base):]
        loc = location if lineno is None else f"{location}:line {lineno}"
        if _known(target, ids):
            issues.append(Issue(
                sid, "stale_prefix", severity, loc,
                f"Base '{stale_base}' does not match SKILLS_DIR; "
                f"skill '{target}' exists, only the base path is wrong.",
                reference=value,
                suggestion=f"Rewrite base to '{canonical_base}' -> {fixed}",
                auto_fixable=True, fix_kind="rewrite_prefix",
                fix_payload={"from": value, "to": fixed},
            ))
        else:
            issues.append(Issue(
                sid, "stale_prefix", severity, loc,
                f"Base '{stale_base}' does not match SKILLS_DIR AND "
                f"skill '{target}' does not exist.",
                reference=value,
                suggestion=(f"Fixing the base alone won't help — '{target}' is "
                            f"missing. Create skill '{target}' or repoint this path, "
                            f"then the base becomes '{canonical_base}'."),
            ))

    if not md.exists():
        return [Issue(sid, "unloadable", "critical", "frontmatter",
                      "SKILL.md does not exist",
                      suggestion="Create a SKILL.md with at least name + description.")]

    # 0. dangling symlinks inside the skill dir --------------------------
    for link in sorted(skill_dir.rglob("*")):
        try:
            if link.is_symlink() and not link.exists():
                rel = link.relative_to(skill_dir)
                tgt = os.readlink(link)
                issues.append(Issue(
                    sid, "dangling_symlink", "high", f"file: {rel}",
                    f"Symlink '{rel}' points to '{tgt}', which does not exist.",
                    reference=str(rel),
                    suggestion=(f"Restore the target ({tgt}) — e.g. create the "
                                f"missing skill it points into — or remove the symlink."),
                ))
        except OSError:
            continue

    text = md.read_text(encoding="utf-8", errors="replace")
    fm, err, body = split_frontmatter(text)

    # 1. unloadable -------------------------------------------------------
    if fm is None:
        if err == "no frontmatter block found":
            issues.append(Issue(
                sid, "unloadable", "critical", "frontmatter",
                "No --- frontmatter block; resolver drops this skill entirely.",
                suggestion=f"Prepend a frontmatter block with name: {sid} and a description.",
                auto_fixable=True, fix_kind="add_frontmatter",
                fix_payload={"name": sid},
            ))
        else:
            issues.append(Issue(
                sid, "unloadable", "critical", "frontmatter",
                f"Frontmatter unparseable ({err}); resolver drops this skill.",
                suggestion="Fix the YAML indentation/structure of the frontmatter block.",
            ))
        # body still scanned below for file refs (best effort)
        fm = {}

    # 2. permissions.spawns ----------------------------------------------
    perms = fm.get("permissions") or {}
    if isinstance(perms, dict):
        spawns = perms.get("spawns")
        spawn_list: list[str] = []
        if isinstance(spawns, list):
            spawn_list = [s for s in spawns if isinstance(s, str)]
        elif isinstance(spawns, str) and spawns.strip().lower() not in ("none", ""):
            spawn_list = [spawns]
        for sp in spawn_list:
            if _known(sp, ids):
                continue
            sug = _suggest_skill(_norm(sp), ids)
            if sug:
                issues.append(Issue(
                    sid, "missing_skill_ref", "high", "permissions.spawns",
                    f"Spawns '{sp}', which is not an existing skill.",
                    reference=sp,
                    suggestion=f"Rename to '{sug}' (closest existing skill).",
                    auto_fixable=True, fix_kind="rename_spawn",
                    fix_payload={"from": sp, "to": sug},
                ))
            else:
                issues.append(Issue(
                    sid, "missing_skill_ref", "high", "permissions.spawns",
                    f"Spawns '{sp}', which does not exist as a skill.",
                    reference=sp,
                    suggestion=f"Create skill '{sp}', remove the spawn, or point it at an existing skill / built-in agent.",
                ))

        # 3a. cross-skill paths in permissions.reads/writes --------------
        for f in ("reads", "writes"):
            vals = perms.get(f) or []
            if isinstance(vals, str):
                vals = [vals]
            for v in vals:
                if not isinstance(v, str):
                    continue
                for mm in skill_path_re.finditer(v):
                    target = mm.group(1)
                    if target == sid:
                        _check_prefix(v, target, f"permissions.{f}", "low")
                        continue
                    if _known(target, ids):
                        # skill exists; the only possible problem is a stale base
                        _check_prefix(v, target, f"permissions.{f}", "low")
                        continue
                    # missing target: flag the path; _check_prefix adds base note
                    _check_prefix(v, target, f"permissions.{f}", "medium")
                    issues.append(Issue(
                        sid, "missing_skill_ref", "medium", f"permissions.{f}",
                        f"References skill '{target}' that does not exist.",
                        reference=v,
                        suggestion=f"Create skill '{target}' or repoint this path. (Note: permissions are not enforced by Claude Code; this is intent-only.)",
                    ))

    # 3b. body: cross-skill paths + local files --------------------------
    fenced = _code_fence_lines(body)
    seen: set[tuple[str, str]] = set()
    for lineno, line in enumerate(body.splitlines(), start=1):
        # cross-skill references
        for mm in skill_path_re.finditer(line):
            target = mm.group(1)
            tail = mm.group(2)
            full = mm.group(0)
            # stale-base check for any skills-folder path (once per path)
            pkey = ("prefix", full)
            if pkey not in seen:
                before_diag = len(issues)
                _check_prefix(full, target, "body", "low" if _known(target, ids) else "medium", lineno)
                if len(issues) > before_diag:
                    seen.add(pkey)
            if _known(target, ids):
                # own-skill or existing skill: if it points to a local file, check existence
                if target == sid and tail:
                    rel = tail.lstrip("/")
                    if (not _is_templated(rel) and not _is_runtime_dir(rel)
                            and "*" not in rel and not _bundled_exists(rel)):
                        key = ("local", rel)
                        if key not in seen:
                            seen.add(key)
                            cls = _classify(line, lineno, fenced)
                            issues.append(Issue(
                                sid, "missing_local_file",
                                "high" if cls == "hard" else "low",
                                f"body:line {lineno}", f"Own file '{rel}' referenced but not found in skill dir.",
                                reference=mm.group(0), classification=cls,
                                suggestion=f"Add {rel} to {sid}/ or remove the reference.",
                            ))
                continue
            key = ("skill", target)
            if key in seen:
                continue
            seen.add(key)
            cls = _classify(line, lineno, fenced)
            sug = _suggest_skill(target, ids)
            issues.append(Issue(
                sid, "missing_skill_ref",
                "high" if cls == "hard" else "low",
                f"body:line {lineno}",
                f"Body references skill '{target}' that does not exist.",
                reference=mm.group(0), classification=cls,
                suggestion=(f"Rename to '{sug}'." if sug
                            else f"Create skill '{target}' or remove the reference."),
            ))

        # bundled local asset paths (scripts/foo.py, config/bar.json). Flagged
        # only when the line reads/runs the file and is NOT writing/creating it,
        # to avoid false positives on outputs the skill produces.
        if READ_RUN_RE.search(line) and not WRITE_VERB_RE.search(line):
            for mm in LOCAL_PATH_RE.finditer(line):
                rel = mm.group(1)
                if "*" in rel or _is_templated(rel) or _is_runtime_dir(rel):
                    continue
                before = line[max(0, mm.start() - 30):mm.start()]
                if ".claude/skills" in before or "/" in before[-1:]:
                    continue
                # require a command/backtick context so prose mentions
                # ("duplicate config/constants") are not flagged
                ctx = line[max(0, mm.start() - 12):mm.start()]
                if "`" not in ctx and not _CMD_CTX_RE.search(ctx):
                    continue
                if _bundled_exists(rel):
                    continue
                key = ("local", rel)
                if key in seen:
                    continue
                seen.add(key)
                issues.append(Issue(
                    sid, "missing_local_file", "high", f"body:line {lineno}",
                    f"Instruction reads/runs bundled file '{rel}' not found in {sid}/.",
                    reference=rel, classification="hard",
                    suggestion=f"Add {rel} to {sid}/, fix the path, or remove the step.",
                ))

    issues.sort(key=lambda i: (SEVERITY_ORDER.get(i.category, 9),
                               {"critical": 0, "high": 1, "medium": 2, "low": 3}.get(i.severity, 9)))
    return issues


# ---------------------------------------------------------------------------
# safe auto-fix application
# ---------------------------------------------------------------------------

def _apply_fix(skill_dir: Path, issue: Issue) -> str | None:
    """Apply one auto-fixable issue in place. Returns a description of what was
    done, or None if nothing was applied."""
    md = skill_dir / "SKILL.md"
    if not md.exists():
        return None
    text = md.read_text(encoding="utf-8", errors="replace")

    if issue.fix_kind == "add_frontmatter":
        if FRONTMATTER_RE.match(text):
            return None  # already has one; don't double up
        name = issue.fix_payload.get("name", skill_dir.name)
        # pull a description from first non-heading paragraph if possible
        desc = ""
        for line in text.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                desc = s
                break
        block = (
            "---\n"
            f"name: {name}\n"
            f"description: {desc or 'TODO: describe when to use this skill.'}\n"
            "---\n\n"
        )
        md.write_text(block + text, encoding="utf-8")
        return f"added frontmatter (name: {name})"

    if issue.fix_kind == "rename_spawn":
        frm = issue.fix_payload["from"]
        to = issue.fix_payload["to"]
        # replace within the frontmatter block only, as a quoted or bare list item
        m = FRONTMATTER_RE.match(text)
        if not m:
            return None
        head, fmblock, tail = m.group(1), m.group(2), m.group(3)
        new_fm = re.sub(
            rf'(["\']?){re.escape(frm)}(["\']?)(?=\s*$|\s*#)',
            rf'\g<1>{to}\g<2>', fmblock, flags=re.MULTILINE)
        if new_fm == fmblock:
            return None
        md.write_text(head + new_fm + tail + text[m.end():], encoding="utf-8")
        return f"renamed spawn '{frm}' -> '{to}'"

    if issue.fix_kind == "rewrite_prefix":
        frm = issue.fix_payload["from"]
        to = issue.fix_payload["to"]
        if frm not in text or frm == to:
            return None
        # rewrite every occurrence of this exact path string in the file
        n = text.count(frm)
        md.write_text(text.replace(frm, to), encoding="utf-8")
        return f"rewrote prefix on '{frm}' -> '{to}'" + (f" ({n}x)" if n > 1 else "")

    return None


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------

def run_doctor(skills_dir: Path, name: str | None = None,
               apply: bool = False,
               extra_roots: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    skills_dir = Path(skills_dir)
    all_dirs = sorted(p for p in skills_dir.iterdir()
                      if p.is_dir() and (p / "SKILL.md").exists()) if skills_dir.exists() else []
    ids = {p.name for p in all_dirs}

    # Extra roots to resolve bundled-file references against, besides the skill
    # dir. Lets skills whose scripts live outside SKILLS_DIR (e.g.
    # ~/.claude/<skill>/scripts/...) still count as resolved. Source order:
    # explicit arg > CLAUDE_EXTRA_ROOTS env (os.pathsep-separated) > default ~/.claude.
    if extra_roots is None:
        env_roots = os.environ.get("CLAUDE_EXTRA_ROOTS", "")
        extra_roots = env_roots.split(os.pathsep) if env_roots else [os.path.expanduser("~/.claude")]
    roots = tuple(Path(os.path.expanduser(r)) for r in extra_roots if r)

    if name:
        target = skills_dir / name
        if not target.exists():
            # tolerate name match ignoring namespace
            match = next((p for p in all_dirs if p.name == name
                          or p.name.split(":")[-1] == name), None)
            if match is None:
                return {"ok": False, "error": f"skill '{name}' not found",
                        "available": sorted(ids)[:10]}
            target = match
        targets = [target]
    else:
        targets = all_dirs

    per_skill: list[dict[str, Any]] = []
    total_issues = 0
    applied_log: list[str] = []

    for d in targets:
        issues = diagnose_skill(d, ids, skills_dir, roots)
        # apply safe fixes, then re-diagnose so the report reflects reality
        if apply and any(i.auto_fixable for i in issues):
            for i in issues:
                if i.auto_fixable:
                    done = _apply_fix(d, i)
                    if done:
                        applied_log.append(f"{d.name}: {done}")
            issues = diagnose_skill(d, ids, skills_dir, roots)
        if issues:
            total_issues += len(issues)
            per_skill.append({
                "skill": d.name,
                "issue_count": len(issues),
                "auto_fixable": sum(1 for i in issues if i.auto_fixable),
                "issues": [i.as_dict() for i in issues],
            })

    result: dict[str, Any] = {
        "ok": True,
        "scope": name or "all",
        "skills_checked": len(targets),
        "skills_with_issues": len(per_skill),
        "total_issues": total_issues,
        "applied": apply,
        "extra_roots": [str(r) for r in roots],
        "results": per_skill,
    }
    if apply:
        result["fixes_applied"] = applied_log
        result["note"] = ("Only safe fixes (frontmatter repair, unambiguous spawn "
                           "renames) are auto-applied. Re-run without apply to review "
                           "remaining manual suggestions.")
    return result
