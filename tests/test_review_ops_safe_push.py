"""scripts/safe_push.py: small tail cuts, missing final newline, import
check, and --ref honoured by the size/tail checks."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "safe_push.py"


@pytest.fixture
def sp():
    spec = importlib.util.spec_from_file_location("safe_push_review_ops", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t",
                        "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})


def _big_module(n=2000):
    out = ['"""big module."""', "import os", ""]
    for i in range(n):
        out += [f"def f{i}(x):", f"    return x + {i}", ""]
    out += ["", "VALUE = os.sep", ""]
    return "\n".join(out)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "big.py").write_text(_big_module())
    (r / "page.html").write_text("<html><body>\n" + "<p>x</p>\n" * 300
                                 + "<footer>end</footer>\n</body></html>\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "base")
    _git(r, "branch", "base")
    return r


def _run(repo, *args):
    res = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo,
                         capture_output=True, text=True)
    return res.returncode, res.stdout + res.stderr


def test_small_tail_cut_fails_even_under_5_percent(repo):
    lines = (repo / "big.py").read_text().splitlines(keepends=True)
    (repo / "big.py").write_text("".join(lines[:-98]))          # ~1.6 %
    code, out = _run(repo, "--ref", "base", "big.py")
    assert code == 1, out
    assert "nothing replaced them" in out


def test_tail_cut_in_html_fails_too(repo):
    lines = (repo / "page.html").read_text().splitlines(keepends=True)
    (repo / "page.html").write_text("".join(lines[:-2]))
    code, out = _run(repo, "--ref", "base", "--no-import-check", "page.html")
    assert code == 1 and "nothing replaced them" in out


def test_edit_at_the_end_of_a_file_passes(repo):
    p = repo / "big.py"
    s = p.read_text().replace("VALUE = os.sep\n", "VALUE = os.pathsep\nOTHER = 1\n")
    p.write_text(s)
    code, out = _run(repo, "--ref", "base", "big.py")
    assert code == 0, out


def test_removing_lines_in_the_middle_passes(repo):
    lines = (repo / "big.py").read_text().splitlines(keepends=True)
    (repo / "big.py").write_text("".join(lines[:100] + lines[160:]))
    code, out = _run(repo, "--ref", "base", "big.py")
    assert code == 0, out


def test_python_file_without_final_newline_fails(repo):
    p = repo / "big.py"
    p.write_text(p.read_text() + "X = 1")
    code, out = _run(repo, "--ref", "base", "big.py")
    assert code == 1 and "end with a newline" in out


def test_module_that_fails_to_import_fails(repo):
    p = repo / "big.py"
    p.write_text(p.read_text() + "Y = undefined_name\n")
    code, out = _run(repo, "--ref", "base", "big.py")
    assert code == 1 and "import big failed" in out and "NameError" in out
    code, out = _run(repo, "--ref", "base", "--no-import-check", "big.py")
    assert code == 0, out


def test_scripts_are_not_imported_only_parsed(repo):
    (repo / "scripts").mkdir()
    s = repo / "scripts" / "job.py"
    s.write_text("raise SystemExit('ran on import')\n")
    code, out = _run(repo, "--ref", "base", "scripts/job.py")
    assert code == 0, out


def test_missing_third_party_dependency_is_only_a_note(repo):
    p = repo / "uses_dep.py"
    p.write_text("import surely_not_installed_pkg_xyz\n")
    code, out = _run(repo, "--ref", "base", "uses_dep.py")
    assert code == 0 and "not import-checked" in out


def test_ref_is_used_by_the_size_check(repo):
    """Before: size_drop_check always read origin/main, which this repo does
    not have, so the 50 % cut below passed with --ref base."""
    lines = (repo / "big.py").read_text().splitlines(keepends=True)
    (repo / "big.py").write_text("".join(lines[:len(lines) // 2]) + "\n")
    code, out = _run(repo, "--ref", "base", "big.py")
    assert code == 1 and "line count dropped" in out


def test_tail_check_unit(sp, repo, monkeypatch):
    monkeypatch.chdir(repo)
    p = repo / "big.py"
    lines = p.read_text().splitlines(keepends=True)
    p.write_text("".join(lines[:-30]))
    assert sp.tail_check(p, "big.py", "base")
    # a cut in the middle of the final line counts as a pure cut too
    p.write_text("".join(lines[:-2]) + lines[-2][:5])
    assert sp.tail_check(p, "big.py", "base")
    p.write_text("".join(lines))
    assert sp.tail_check(p, "big.py", "base") == []
