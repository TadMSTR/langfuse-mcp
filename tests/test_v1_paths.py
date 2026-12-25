"""No Langfuse v1 read path anywhere in the package.

A Langfuse v4 server cut over to `events_only` answers 404 on /api/public/traces,
/observations, /sessions, /scores, /v2/scores and /metrics. This scans every source file
for `/api/public/...` and fails on anything outside the allowed set, so a v1 path can't
come back through a new tool or a copy-paste.
"""

from __future__ import annotations

import re
from pathlib import Path

import langfuse_mcp
from langfuse_mcp.client import ALLOWED_PATHS

PACKAGE = Path(langfuse_mcp.__file__).parent
_PATH_RE = re.compile(r"/api/public/[A-Za-z0-9_/{}.-]*")
# Named in client.py's module docstring as what is NOT called. Listed exactly, rather than
# loosening the scan to skip docstrings.
_DOCUMENTED_V1 = {
    "/api/public/traces",
    "/api/public/observations",
    "/api/public/sessions",
    "/api/public/scores",
    "/api/public/metrics",
}


def _found(package: Path) -> dict[str, set[str]]:
    hits: dict[str, set[str]] = {}
    for f in sorted(package.rglob("*.py")):
        for m in _PATH_RE.findall(f.read_text()):
            hits.setdefault(m.rstrip("/.,"), set()).add(f.name)
    return hits


def _unexpected(hits: dict[str, set[str]]) -> set[str]:
    return {p for p in hits if p not in ALLOWED_PATHS | _DOCUMENTED_V1}


def test_only_v4_paths_in_the_package() -> None:
    hits = _found(PACKAGE)
    assert set(ALLOWED_PATHS) <= set(hits), "the scan found nothing: is the regex still right?"
    assert not _unexpected(hits), {p: hits[p] for p in _unexpected(hits)}


def test_documented_v1_paths_only_in_the_client_docstring() -> None:
    for path, files in _found(PACKAGE).items():
        if path in _DOCUMENTED_V1:
            assert files == {"client.py"}, (path, files)
    code = (PACKAGE / "client.py").read_text().split('"""', 2)[2]  # after the docstring
    for path in _DOCUMENTED_V1:
        assert path not in code, path


def test_the_check_can_fail(tmp_path) -> None:
    """A planted v1 path is caught: the test is not green by construction."""
    (tmp_path / "bad.py").write_text('URL = "/api/public/traces/{trace_id}"\n')
    (tmp_path / "ok.py").write_text("".join(f'A = "{p}"\n' for p in ALLOWED_PATHS))
    assert _unexpected(_found(tmp_path)) == {"/api/public/traces/{trace_id}"}
