"""Guards on the release/automerge workflows.

render.yaml has autoDeploy off, so automerge's post-merge dispatch of ci.yml
is the only thing that deploys a merge. It must fail loudly, not warn.
"""
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _text(name):
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_workflows_parse():
    for name in ("automerge.yml", "release.yml", "ci.yml"):
        assert yaml.safe_load(_text(name))


def test_automerge_dispatch_failure_is_not_swallowed():
    text = _text("automerge.yml")
    assert 'gh workflow run ci.yml --repo "$REPO" --ref main ||' not in text
    assert 'gh workflow run release.yml --repo "$REPO" --ref main ||' not in text
    assert "::warning::no merge commit found" not in text
    assert "dispatch ci.yml" in text
    assert "dispatch release.yml" in text
    assert 'if [ "$dispatched_ok" != true ]; then exit 1; fi' in text


def test_release_runs_only_on_main():
    release = yaml.safe_load(_text("release.yml"))
    assert release["jobs"]["release"]["if"] == "github.ref == 'refs/heads/main'"
