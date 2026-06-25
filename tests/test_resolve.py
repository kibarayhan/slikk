"""Tests for resolve_skill's include_content behavior and the sync_commands
stub template. Pure-logic surface (slikk_core) plus the server-side stub
renderer — no MCP transport involved.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slikk_core import SkillIndex  # noqa: E402


SKILL_BODY = """---
description: a test skill for resolving
allowed-tools: Bash
---
# Blink
do the thing
"""


def _make_skill(root: Path, skill_id: str, body: str = SKILL_BODY) -> Path:
    sk = root / skill_id
    sk.mkdir()
    (sk / "SKILL.md").write_text(body)
    return sk


@pytest.fixture
def index(tmp_path: Path) -> SkillIndex:
    _make_skill(tmp_path, "blink")
    _make_skill(tmp_path, "cascade")
    return SkillIndex(tmp_path)


# --- default (path-only probe) ------------------------------------------------

def test_default_returns_path_only(index):
    result = index.resolve("blink")
    assert result["found"] is True
    assert result["id"] == "blink"
    assert result["skill_md_path"].endswith("blink/SKILL.md")
    assert "content" not in result
    assert "content_error" not in result


# --- include_content on exact match ------------------------------------------

def test_exact_match_inlines_content_alongside_path(index):
    result = index.resolve("blink", include_content=True)
    assert result["found"] is True
    assert result["skill_md_path"].endswith("blink/SKILL.md")
    # path is kept alongside content so relative refs still resolve
    assert "content" in result
    assert result["content"] == SKILL_BODY
    assert "content_error" not in result


def test_exact_match_is_case_insensitive_with_content(index):
    result = index.resolve("BLINK", include_content=True)
    assert result["found"] is True
    assert result["id"] == "blink"
    assert result["content"] == SKILL_BODY


# --- include_content on single fuzzy match -----------------------------------

def test_single_fuzzy_match_inlines_content_and_keeps_metadata(index):
    result = index.resolve("blnk", include_content=True)
    assert result["found"] is True
    assert result["id"] == "blink"
    assert result["matched_via"] == "fuzzy"
    assert result["query"] == "blnk"
    assert result["content"] == SKILL_BODY


# --- include_content must NOT affect failure/ambiguous shapes ----------------

def test_miss_stays_a_cheap_probe(index):
    result = index.resolve("zzzznope", include_content=True)
    assert result["found"] is False
    assert "content" not in result
    assert result["suggestions"] == []


def test_ambiguous_fuzzy_returns_suggestions_without_content(tmp_path):
    # two ids equidistant from the query -> suggestions, no single resolve
    _make_skill(tmp_path, "report-foo")
    _make_skill(tmp_path, "report-bar")
    idx = SkillIndex(tmp_path)
    result = idx.resolve("report", include_content=True)
    assert result["found"] is False
    assert "content" not in result
    assert set(result["suggestions"]) == {"report-foo", "report-bar"}


def test_empty_name_is_rejected_without_content(index):
    result = index.resolve("   ", include_content=True)
    assert result["found"] is False
    assert "content" not in result


# --- parse errors -------------------------------------------------------------

def test_unparseable_exact_match_errors_without_content(tmp_path):
    sk = tmp_path / "broken"
    sk.mkdir()
    (sk / "SKILL.md").write_text("no frontmatter here\njust text\n")
    idx = SkillIndex(tmp_path)
    result = idx.resolve("broken", include_content=True)
    assert result["found"] is False
    assert "unparseable" in result["error"]
    assert "content" not in result


# --- content read failure surfaces as content_error, path still returned -----

def test_content_read_failure_returns_content_error_with_path(index, tmp_path):
    # build the index, then delete the SKILL.md so the body read fails while the
    # record (and its path) remain in the cache
    index.refresh(force=True)
    (tmp_path / "blink" / "SKILL.md").unlink()
    result = index.resolve("blink", include_content=True)
    assert result["found"] is True
    assert result["skill_md_path"].endswith("blink/SKILL.md")
    assert "content" not in result
    assert "content_error" in result
    assert "read failed" in result["content_error"]


# --- SkillRecord.read_content directly ---------------------------------------

def test_read_content_success_and_failure(index, tmp_path):
    rec = index.get("blink")
    text, error = rec.read_content()
    assert error is None
    assert text == SKILL_BODY

    (tmp_path / "blink" / "SKILL.md").unlink()
    text, error = rec.read_content()
    assert text is None
    assert "read failed" in error


# --- sync_commands stub template ---------------------------------------------

def test_command_stub_requests_inline_content():
    from server import render_command_stub

    stub = render_command_stub("blink")
    assert 'resolve_skill(name="blink", include_content=true)' in stub
    assert "Do NOT call the Skill tool" in stub
    assert "$ARGUMENTS" in stub
    # no longer instructs an unconditional Read hop; Read is only the fallback
    assert "Read the returned skill_md_path instead" in stub


def test_command_stub_description_line_is_short():
    # Line 1 is the always-loaded description; keep it a bare marker, not a
    # sentence, and don't repeat the id or bury the resolve call there.
    from server import render_command_stub

    first_line = render_command_stub("blink").splitlines()[0]
    assert len(first_line) <= 24
    assert "blink" not in first_line
    assert "resolve_skill" not in first_line
    # execution guidance must still be present, just relocated to the body
    assert "resolve_skill" in render_command_stub("blink")
