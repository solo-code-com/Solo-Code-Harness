#!/usr/bin/env python3
"""Unit tests for the control-path check shared by the delegation wrappers."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import control_paths  # noqa: E402


def test_changed_paths_parses_modified_untracked_and_renamed_entries():
    porcelain = " M a.py\n?? b.md\nR  old.py -> new.py\n"

    assert control_paths.changed_paths(porcelain) == [
        "a.py",
        "b.md",
        "old.py",
        "new.py",
    ]


def test_changed_paths_keeps_a_quoted_name_holding_the_rename_arrow():
    """An arrow inside a quoted name is content: only the real one splits."""
    porcelain = 'R  "src/x -> y.py" -> tools/z.py\n'

    assert control_paths.changed_paths(porcelain) == ["src/x -> y.py", "tools/z.py"]
    assert control_paths.violations(porcelain) == ["tools/z.py"]


def test_violations_reports_control_paths_only():
    porcelain = " M tools/x.py\n?? src/app.py\n M AGENTS.md\n"

    assert control_paths.violations(porcelain) == ["AGENTS.md", "tools/x.py"]


def test_violations_de_duplicates_and_sorts():
    porcelain = "?? tools/z.py\n M tools/a.py\n?? tools/z.py\n M tools/a.py\n"

    assert control_paths.violations(porcelain) == ["tools/a.py", "tools/z.py"]


def test_is_harness_repo_needs_all_markers(tmp_path):
    for marker in control_paths.HARNESS_REPO_MARKERS:
        path = tmp_path / marker
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    assert control_paths.is_harness_repo(tmp_path) is True

    (tmp_path / control_paths.HARNESS_REPO_MARKERS[0]).unlink()

    assert control_paths.is_harness_repo(tmp_path) is False


def test_control_paths_are_repo_relative():
    for entry in control_paths.CONTROL_PATHS:
        assert not entry.startswith(("/", "\\")), entry
        assert not re.match(r"^[A-Za-z]:", entry), entry


def test_new_violations_ignores_pre_existing_dirt():
    """A dirty tree the operator already had is not the worker's fault."""
    before = " M tools/old_edit.py\n"
    after = before + " M tools/new_edit.py\n"
    assert control_paths.new_violations(before, after) == ["tools/new_edit.py"]


def test_dot_slash_prefix_is_normalised():
    """git can spell a tracked path with a leading ./ segment."""
    assert control_paths.violations(" M ./tools/x.py\n") == ["tools/x.py"]


def test_backslash_separator_is_normalised():
    """A Windows caller may hand us a backslash separator."""
    assert control_paths.violations(" M tools\\x.py\n") == ["tools/x.py"]
    assert control_paths.violations(" M ./tools\\x.py\n") == ["tools/x.py"]


def test_upper_case_tools_is_not_a_control_path():
    """Case folding is deliberately NOT applied, and that is a trade-off.

    Folding would catch a worker that spelled the directory `Tools/`, but on
    a case-sensitive filesystem `Tools/x` is a different directory that the
    harness does not own, so folding would report a violation for a path the
    repo legitimately tracks. A false positive breaks honest delegations,
    while the missed spelling is unreachable through git, which always emits
    the real on-disk name. The loss is accepted, not overlooked.
    """
    assert control_paths.violations(" M Tools/x.py\n") == []


# --- the escape and quote branches the ratchet found unexercised ------------


def test_a_porcelain_line_shorter_than_the_status_columns_is_skipped():
    """A blank or truncated line names no path; indexing [3:] would invent one."""
    assert control_paths.changed_paths(" M\n\n M tools/x.py\n") == ["tools/x.py"]


def test_a_quoted_name_with_an_escaped_quote_is_one_token():
    """git escapes a quote inside the name, so the closing quote is the last one."""
    porcelain = r'?? "tools/a\"b.py"' + "\n"

    assert control_paths.changed_paths(porcelain) == ['tools/a"b.py']
    assert control_paths.violations(porcelain) == ['tools/a"b.py']


def test_an_unterminated_quote_keeps_the_rest_as_one_token():
    """git never emits this; the parser must still terminate and not loop."""
    assert control_paths.changed_paths('?? "tools/x.py') == ['"tools/x.py']


def test_closing_quote_walks_past_an_escape_and_reports_an_unclosed_span():
    assert control_paths._closing_quote(r'"a\"b"', 0) == 5
    assert control_paths._closing_quote('"abc', 0) is None


def test_an_octal_escape_decodes_to_the_byte_git_wrote():
    porcelain = r'?? "tools/\303\251.py"' + "\n"
    expected = "tools/" + chr(0o303) + chr(0o251) + ".py"

    assert control_paths.changed_paths(porcelain) == [expected]
    assert control_paths.violations(porcelain) == [expected]


def test_c_escapes_decode_and_an_unknown_sequence_is_kept_verbatim():
    assert control_paths._unescape(r"a\tb") == "a\tb"
    assert control_paths._unescape(r"a\\b") == "a\\b"
    assert control_paths._unescape(r"a\"b") == 'a"b'
    # Not a sequence git emits: keep it rather than invent a character.
    assert control_paths._unescape(r"a\zb") == r"a\zb"
