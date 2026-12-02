#!/usr/bin/env python3
"""Pre-push validator — catches Dropbox file corruption before it ships.

Background
----------
The project rules in CLAUDE.md describe Dropbox's habit of corrupting
.repo/.git/ during sync. What we hit in May 2026 (~5 broken commits in
one afternoon) is the WORSE failure mode: Dropbox truncating the actual
source files mid-edit, then the truncated copy getting `cp`'d into the
fresh-clone push directory and shipped to origin/main without anyone
noticing the file is shorter than it was supposed to be.

Examples we've seen:
  - app.py lost the bottom 10 lines (broke the imports of new auth code)
  - sync_inventory.py lost the bottom 65 lines (lost the REPRINT logic)
  - templates/index.html lost </script></body></html>, breaking ALL JS
    on the page — blank dashboard, dead tab clicks

These all PARSED as valid Python (because the cut happened at a line
boundary mid-function and Python is lenient), or in the HTML case
LOOKED fine until rendered. Cheap checks would have caught every one.

Usage
-----
From the fresh push clone, after `cp`'ing files in from Dropbox:

    python scripts/safe_push.py
        Check every file changed vs origin/main.

    python scripts/safe_push.py app.py templates/index.html
        Check specific files.

Exits 0 if all checks pass, non-zero with a per-file error report
otherwise. The recommended push flow becomes:

    cp $DROPBOX_FILES .
    python scripts/safe_push.py  &&  git add -A  &&  git commit -m '...'  &&  git push

Checks per file
---------------
*.py           - python -m py_compile
*.html         - script-tag open/close balance,
                 inline JS parses with `node --check`,
                 CSS brace balance inside <style>,
                 presence of </body></html>
*.js           - `node --check`
*.json         - json.load
*.yaml / *.yml - yaml.safe_load (PyYAML; required in CI, optional locally)
all text files - NO NUL BYTES. Dropbox's other corruption mode pads a file
                 with \x00 (templates/index.html carried 1,668 trailing NULs
                 on origin/main from 2026-06-10 to 2026-10-08 and served them
                 to every browser; every earlier check passed).
all files      - line-count drop vs --ref (default origin/main) flagged
                 when >5% (Dropbox truncations usually take 1-50%+ off the
                 tail)
all text files - TAIL check vs --ref: when the last 15 non-blank lines of
                 the ref version are gone from the candidate and the only
                 change at the end of the file is a pure cut (nothing, or a
                 partial line, in their place), it fails -- however small
                 the cut. A 98-line cut off a 6,000-line module is 1.6%
                 and used to pass the size check.
*.py           - must end with a newline (a mid-line cut never does), and a
                 changed module must import (subprocess, repo root on
                 sys.path, scratch cwd so nothing lands in data/). scripts/
                 and tests/ run code at import, so they get py_compile + ast
                 only. A missing THIRD-PARTY package is reported, not failed.
Deliberately deleting the end of a file? --skip-size-check skips both the
size and the tail check.
New (untracked) files are validated too, not only files modified vs origin/main.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def _run(cmd: list[str]) -> tuple[int, str, str]:
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode, res.stdout, res.stderr


def py_compile_check(path: Path) -> list[str]:
    code, _, err = _run([sys.executable, "-m", "py_compile", str(path)])
    return [] if code == 0 else [f"py_compile failed: {err.strip()[:400]}"]


_TEXT_SUFFIXES = (".py", ".html", ".htm", ".js", ".css", ".json", ".yaml",
                  ".yml", ".md", ".txt", ".cfg", ".ini", ".toml", ".csv",
                  ".liquid", ".cmd", ".ps1", ".sh")


def nul_check(path: Path) -> list[str]:
    """A text file must not contain NUL bytes (Dropbox NUL padding)."""
    if not path.name.lower().endswith(_TEXT_SUFFIXES):
        return []
    data = path.read_bytes()
    n = data.count(b"\x00")
    if not n:
        return []
    first = data.find(b"\x00")
    where = "trailing" if data[first:].strip(b"\x00") == b"" else "embedded"
    return [f"{n} NUL byte(s) ({where}, first at offset {first}) -- Dropbox "
            "padding; strip them (python: data[:data.find(b'\\x00')]) and "
            "re-run"]


def js_check(path: Path) -> list[str]:
    code, _, err = _run(["node", "--check", str(path)])
    if code == 0:
        return []
    first_err = err.strip().splitlines()[:5]
    return ["node --check failed:\n        " + "\n        ".join(first_err)]


def json_check(path: Path) -> list[str]:
    import json
    try:
        json.loads(path.read_text(encoding="utf-8"))
        return []
    except Exception as exc:  # noqa: BLE001
        return [f"not valid JSON: {exc}"]


def _yaml_required() -> bool:
    import os
    flag = (os.environ.get("SAFE_PUSH_REQUIRE_YAML") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(flag) or (os.environ.get("CI") or "").lower() == "true"


def yaml_check(path: Path) -> list[str]:
    try:
        import yaml  # type: ignore
    except ImportError:
        # Skipping quietly meant the YAML check had never once run in CI
        # (PyYAML is not an app dependency), so a truncated render.yaml or
        # workflow file would have passed. In CI -- or wherever
        # SAFE_PUSH_REQUIRE_YAML is set -- a missing PyYAML is an error.
        if _yaml_required():
            return ["PyYAML is not installed, so this file was NOT checked "
                    "(pip install pyyaml)"]
        return []
    try:
        yaml.safe_load(path.read_text(encoding="utf-8"))
        return []
    except Exception as exc:  # noqa: BLE001
        return [f"not valid YAML: {exc}"]


def html_check(path: Path) -> list[str]:
    """Sanity-check an HTML template that has inline <script> and <style>."""
    src = path.read_text(encoding="utf-8", errors="replace")
    errors: list[str] = []

    # 1) Script tag balance — the failure mode that black-screened the app.
    opens = len(re.findall(r"<script\b[^>]*>", src, re.IGNORECASE))
    closes = len(re.findall(r"</script[^>]*>", src, re.IGNORECASE))
    if opens != closes:
        errors.append(
            f"<script> tags unbalanced: {opens} open vs {closes} close "
            "(likely truncated tail)"
        )

    # 2) Inline JS must parse. Extract every non-`src=` script body and run
    # `node --check` on it. Jinja expressions get stubbed so they don't
    # confuse the parser.
    pat = re.compile(
        r"<script\b(?P<attrs>[^>]*)>(?P<body>.*?)</script[^>]*>",
        re.DOTALL | re.IGNORECASE,
    )
    for i, m in enumerate(pat.finditer(src)):
        if "src=" in (m.group("attrs") or ""):
            continue
        body = m.group("body")
        if not body.strip():
            continue
        cleaned = re.sub(r"\{\{[^}]*\}\}", '"__JINJA__"', body)
        cleaned = re.sub(r"\{%[^%]*%\}", "", cleaned)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".js", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(cleaned)
            tmp_path = tmp.name
        try:
            code, _, err = _run(["node", "--check", tmp_path])
        finally:
            Path(tmp_path).unlink(missing_ok=True)
        if code != 0:
            # Surface the first failure line for fast triage.
            first_err = err.strip().splitlines()[:5]
            errors.append(
                f"inline JS block #{i} fails node --check:\n        "
                + "\n        ".join(first_err)
            )

    # 3) CSS brace balance inside <style>.
    for m in re.finditer(r"<style[^>]*>(.*?)</style>", src, re.DOTALL):
        css = m.group(1)
        o, c = css.count("{"), css.count("}")
        if o != c:
            errors.append(f"<style> braces unbalanced: {o} open vs {c} close")

    # 4) Document must close. Truncations love eating the tail.
    if "</body>" not in src.lower() or "</html>" not in src.lower():
        errors.append("missing </body> and/or </html> — file truncated at tail?")

    return errors


def _ref_text(rel: str, ref: str):
    """The file as it is at `ref`, or None when it does not exist there."""
    code, out, _ = _run(["git", "show", f"{ref}:{rel}"])
    return out if code == 0 else None


def size_drop_check(path: Path, rel: str, ref: str = "origin/main") -> list[str]:
    """Flag any file that's shrunk by more than 5% vs `ref`.

    Real edits add or remove a few percent of lines at most. A 10%+
    sudden drop is almost always Dropbox eating the tail.
    """
    out = _ref_text(rel, ref)
    if out is None:
        return []  # new file, no baseline
    prev = out.count("\n")
    cur = path.read_text(encoding="utf-8", errors="replace").count("\n")
    if prev == 0:
        return []
    drop_pct = (prev - cur) / prev * 100.0
    if drop_pct > 5.0:
        return [
            f"line count dropped {prev} -> {cur} ({drop_pct:.1f}% — looks like "
            "Dropbox truncation; restore from origin/main and re-apply edits "
            "via Python script instead of the Edit tool)"
        ]
    return []


TAIL_LINES = 15


def _contains_run(hay: list[str], needle: list[str]) -> bool:
    n = len(needle)
    if not n:
        return True
    first = needle[0]
    for i in range(len(hay) - n + 1):
        if hay[i] == first and hay[i:i + n] == needle:
            return True
    return False


def tail_check(path: Path, rel: str, ref: str = "origin/main") -> list[str]:
    """Fail a cut-off tail, however small a share of the file it is.

    Truncated = (a) the ref's last TAIL_LINES non-blank lines no longer
    appear (as one run) anywhere in the candidate, AND (b) the diff's last
    hunk is a pure cut at the end of the file: ref lines removed with
    nothing -- or only a partial copy of the first removed line -- in their
    place. A real edit near the end replaces or moves those lines, so (a) or
    (b) does not hold for it."""
    if not path.name.lower().endswith(_TEXT_SUFFIXES):
        return []
    old = _ref_text(rel, ref)
    if old is None:
        return []
    import difflib
    new = path.read_text(encoding="utf-8", errors="replace")
    old_lines = [ln.rstrip("\r\n") for ln in old.splitlines()]
    new_lines = [ln.rstrip("\r\n") for ln in new.splitlines()]
    tail = [ln.strip() for ln in old_lines if ln.strip()][-TAIL_LINES:]
    if not tail:
        return []
    cand = [ln.strip() for ln in new_lines if ln.strip()]
    if _contains_run(cand, tail):
        return []
    ops = difflib.SequenceMatcher(None, old_lines, new_lines,
                                  autojunk=False).get_opcodes()
    if not ops:
        return []
    tag, i1, i2, j1, j2 = ops[-1]
    if tag not in ("delete", "replace") or i2 != len(old_lines) \
            or j2 != len(new_lines):
        return []
    added = [ln for ln in new_lines[j1:j2] if ln.strip()]
    partial = (len(added) == 1 and old_lines[i1:i2]
               and any(o.startswith(added[0].rstrip()) or
                       o.strip().startswith(added[0].strip())
                       for o in old_lines[i1:i2] if o.strip()))
    if added and not partial:
        return []
    removed = sum(1 for ln in old_lines[i1:i2] if ln.strip())
    return [f"the last {removed} non-blank line(s) of {ref}:{rel} are gone "
            f"and nothing replaced them (file now ends at line {len(new_lines)}"
            f" of {len(old_lines)}) -- looks like Dropbox cut the tail. If you "
            "really meant to delete the end of the file, re-run with "
            "--skip-size-check"]


def py_newline_check(path: Path) -> list[str]:
    """A Python source always ends with a newline; a mid-line cut doesn't."""
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        return ["does not end with a newline -- the last line looks cut "
                "mid-way (Dropbox truncation?)"]
    return []


def _repo_root() -> Path:
    code, out, _ = _run(["git", "rev-parse", "--show-toplevel"])
    return Path(out.strip()) if code == 0 and out.strip() else Path.cwd()


def _module_name(path: Path, root: Path):
    """Dotted module name for a repo file, or None when it must not be
    imported (outside the repo, scripts/, tests/, not a package path)."""
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    parts = list(rel.with_suffix("").parts)
    if not parts or parts[0] in ("scripts", "tests", "docs") \
            or any(p.startswith(".") for p in parts):
        return None
    if not all(p.isidentifier() for p in parts):
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else None


def ast_check(path: Path) -> list[str]:
    import ast
    try:
        ast.parse(path.read_bytes(), filename=str(path))
        return []
    except SyntaxError as exc:
        return [f"does not parse: {exc}"]


_IMPORT_PROBE = (
    "import importlib, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "try:\n"
    "    importlib.import_module(sys.argv[2])\n"
    "except ModuleNotFoundError as exc:\n"
    "    top = (exc.name or '').split('.')[0]\n"
    "    import os\n"
    "    local = top and (os.path.exists(os.path.join(sys.argv[1], top + '.py'))\n"
    "                     or os.path.isdir(os.path.join(sys.argv[1], top)))\n"
    "    if local:\n"
    "        raise\n"
    "    print('MISSING-THIRD-PARTY ' + (exc.name or '?'))\n"
)


def import_check(path: Path, root: Path | None = None) -> list[str]:
    """Import a changed module in a fresh interpreter. A truncated module can
    still compile (a cut at a line boundary) and only fail when a name it
    lost is used at import time -- this is where that shows."""
    root = root or _repo_root()
    mod = _module_name(path, root)
    if mod is None:
        return ast_check(path)
    with tempfile.TemporaryDirectory(prefix="safe_push_import_") as scratch:
        res = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, str(root.resolve()), mod],
            capture_output=True, text=True, cwd=scratch, timeout=120)
    if res.returncode == 0:
        if "MISSING-THIRD-PARTY" in res.stdout:
            print(f"  note: {path} not import-checked "
                  f"({res.stdout.strip().split(' ', 1)[-1]} not installed here)")
        return []
    last = [ln for ln in res.stderr.strip().splitlines() if ln.strip()][-3:]
    return [f"import {mod} failed:\n        " + "\n        ".join(last)]


def main() -> int:
    p = argparse.ArgumentParser(
        description="Validate files before `git push` — catches Dropbox truncation.",
    )
    p.add_argument(
        "files",
        nargs="*",
        help="Files to check. Default: every file modified vs origin/main.",
    )
    p.add_argument(
        "--ref",
        default="origin/main",
        help="Git ref to compare line counts against (default: origin/main).",
    )
    p.add_argument(
        "--skip-size-check",
        action="store_true",
        help="Skip the >5%% line-count-drop check (CI on a branch that "
             "legitimately deletes code).",
    )
    p.add_argument(
        "--no-import-check",
        action="store_true",
        help="Do not import changed Python modules (py_compile + ast only).",
    )
    args = p.parse_args()

    files = args.files
    root = _repo_root()
    if not files:
        # Pull the latest origin/main so the comparison is fresh
        _run(["git", "fetch", "--quiet", "origin", "main"])
        code, out, _ = _run(["git", "diff", "--name-only", args.ref])
        files = [f for f in out.splitlines() if f.strip()]
        # Brand-new files never showed up here, so a new module or test went
        # out unchecked.
        _, out2, _ = _run(["git", "ls-files", "--others", "--exclude-standard"])
        files += [f for f in out2.splitlines() if f.strip() and f not in files]

    if not files:
        print("safe_push: nothing to check — no diff vs", args.ref)
        return 0

    print(f"safe_push: validating {len(files)} file(s) vs {args.ref}")
    all_errors: dict[str, list[str]] = {}
    for f in files:
        path = Path(f)
        if not path.exists():
            all_errors[f] = ["does not exist on disk"]
            continue
        errs: list[str] = []
        errs.extend(nul_check(path))
        rel = f
        try:
            rel = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
        if not args.skip_size_check:
            errs.extend(size_drop_check(path, rel, args.ref))
            errs.extend(tail_check(path, rel, args.ref))
        if f.endswith(".py"):
            errs.extend(py_newline_check(path))
            compiled = py_compile_check(path)
            errs.extend(compiled)
            if not compiled and not args.no_import_check:
                errs.extend(import_check(path, root))
        elif f.endswith((".html", ".htm")):
            errs.extend(html_check(path))
        elif f.endswith(".js"):
            errs.extend(js_check(path))
        elif f.endswith(".json"):
            errs.extend(json_check(path))
        elif f.endswith((".yaml", ".yml")):
            errs.extend(yaml_check(path))
        if errs:
            all_errors[f] = errs
        else:
            print(f"  OK  {f}")

    if all_errors:
        print("\nFAILED — do not push:\n")
        for f, errs in all_errors.items():
            print(f"  {f}")
            for e in errs:
                # indent multi-line entries cleanly
                first, *rest = e.split("\n", 1)
                print(f"    - {first}")
                for line in rest:
                    print(f"      {line}")
            print()
        print(
            "Recover by either:\n"
            "  1. git checkout origin/main -- <file>  (revert to last known good)\n"
            "     then re-apply edits via a Python script that uses str.replace,\n"
            "     never the Edit tool against a Dropbox path.\n"
            "  2. Read the Dropbox file via the Read tool — if it looks intact\n"
            "     in the tool but truncated on disk, force a re-sync from Dropbox\n"
            "     before re-running this validator."
        )
        return 1

    print("\nsafe_push: all checks pass — safe to commit and push.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
