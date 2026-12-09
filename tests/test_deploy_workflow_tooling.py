"""The deploy workflow skips release, build and GitOps for non-image changes only (#283)."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

# Mirrors `non_image_paths` in config/sensitive-paths.json of the umbrella repository
# (PetroSa2/petrosa). Change both together.
NON_IMAGE_PATHS = ["**/*.md", "docs/**", "tests/**", ".github/**"]


def _deploy() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def _image_filter() -> list[str]:
    step = next(
        s
        for s in _deploy()["jobs"]["detect-changes"]["steps"]
        if s.get("id") == "filter"
    )
    assert step["with"]["predicate-quantifier"] == "every"
    patterns: list[str] = yaml.safe_load(step["with"]["filters"])["image"]
    return patterns


def _glob(pattern: str) -> "re.Pattern[str]":
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


def _is_image(path: str, patterns: list[str]) -> bool:
    # "every" quantifier: a file counts when it matches all patterns.
    return all(
        bool(_glob(p.lstrip("!")).match(path)) != p.startswith("!") for p in patterns
    )


def test_image_filter_negations_equal_pinned_non_image_paths() -> None:
    patterns = _image_filter()
    assert patterns[0] == "**"
    assert all(p.startswith("!") for p in patterns[1:])
    assert [p[1:] for p in patterns[1:]] == NON_IMAGE_PATHS


def test_release_build_and_gitops_wait_on_the_image_filter() -> None:
    jobs = _deploy()["jobs"]
    assert jobs["detect-changes"]["outputs"]["image"]
    release = jobs["create-release"]
    assert release["needs"] == "detect-changes"
    assert release["if"] == "needs.detect-changes.outputs.image == 'true'"
    # build and GitOps depend on the release without always(), so they skip with it,
    # and also when detect-changes or create-release fail
    assert "create-release" in jobs["build-and-push"]["needs"]
    assert "if" not in jobs["build-and-push"]
    assert "create-release" in jobs["gitops-update"]["needs"]
    assert "always()" not in jobs["gitops-update"]["if"]


def test_notify_and_cleanup_do_not_run_for_a_skipped_release() -> None:
    jobs = _deploy()["jobs"]
    assert (
        jobs["notify"]["if"] == "always() && needs.create-release.result != 'skipped'"
    )
    assert (
        jobs["cleanup"]["if"] == "always() && needs.build-and-push.result != 'skipped'"
    )


def test_changed_file_table() -> None:
    patterns = _image_filter()
    deploys = [
        "strategies/base.py",
        "strategies/market_logic/signals.py",
        "data_manager_client/client.py",
        "constants.py",
        "requirements.txt",
        "uv.lock",
        "requirements-dev.txt",
        "Dockerfile",
        "pyproject.toml",
        "scripts/run.sh",
        "dashboards/overview.json",
        "Makefile",
        "README.markdown",
    ]
    skips = [
        "README.md",
        "REFERENCE.md",
        "AGENTS.md",
        "docs/a/b.md",
        "docs/diagram.png",
        "tests/test_x.py",
        "tests/fixtures/x.json",
        ".github/workflows/deploy.yml",
        "strategies/NOTES.md",
    ]
    for path in deploys:
        assert _is_image(path, patterns), path
    for path in skips:
        assert not _is_image(path, patterns), path
    # A push is image when any changed file is an image file (mixed push).
    assert any(_is_image(p, patterns) for p in ["tests/test_x.py", "constants.py"])


def _copy_sources() -> list[str]:
    sources = []
    for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if (
            not parts
            or parts[0] != "COPY"
            or any(p.startswith("--from") for p in parts)
        ):
            continue
        args = [p for p in parts[1:] if not p.startswith("--")]
        sources.extend(args[:-1])
    return sources


def test_every_dockerfile_copy_input_still_triggers() -> None:
    patterns = _image_filter()
    sources = _copy_sources()
    assert "uv.lock" in sources and "." in sources
    for src in sources:
        if src == ".":
            continue  # the whole tree: checked per top-level entry below
        probe = src + "x.py" if src.endswith("/") else src
        assert _is_image(probe, patterns), src


def test_whole_tree_copy_triggers_for_every_top_level_image_entry() -> None:
    patterns = _image_filter()
    entries = [e for e in ROOT.iterdir() if e.name not in (".git", ".venv", "venv")]
    assert any(e.name == "strategies" for e in entries)
    for entry in entries:
        probe = entry.name + "/x.py" if entry.is_dir() else entry.name
        non_image = any(_glob(p).match(probe) for p in NON_IMAGE_PATHS)
        assert _is_image(probe, patterns) is (not non_image), probe


def test_the_dockerfile_and_dependency_files_are_image_inputs() -> None:
    patterns = _image_filter()
    for path in ("Dockerfile", "requirements.txt", "uv.lock", "pyproject.toml"):
        assert _is_image(path, patterns), path


@pytest.mark.parametrize(
    ("workflow", "version_ref"),
    [
        ("deploy.yml", "${{ steps.version.outputs.version }}"),
        ("manual-deploy.yml", "${{ steps.bump_version.outputs.new_version }}"),
    ],
)
def test_every_image_push_is_followed_by_the_guard_step(
    workflow: str, version_ref: str
) -> None:
    """Every pushed image gets only a candidate tag, and the guard promotes the version tag (shared-workflows#39)."""
    import yaml

    root = next(
        p
        for p in Path(__file__).resolve().parents
        if (p / ".github" / "workflows" / workflow).exists()
    )
    deploy = yaml.safe_load((root / ".github" / "workflows" / workflow).read_text())
    pins = "PetroSa2/petrosa-shared-workflows/.github/actions/guard-image-tag@"
    pushes = 0
    for job in deploy["jobs"].values():
        steps = job.get("steps", [])
        for index, step in enumerate(steps):
            if "docker/build-push-action" not in step.get("uses", ""):
                continue
            if step["with"].get("push") is not True:
                continue
            pushes += 1
            tags = str(step["with"]["tags"])
            assert "candidate-${{ github.run_id }}-${{ github.run_attempt }}" in tags
            assert "steps.version.outputs.version" not in tags
            assert "steps.bump_version.outputs.new_version" not in tags
            assert "steps.meta.outputs.tags" not in tags
            assert ":latest" not in tags
            guard = steps[index + 1]
            assert guard["uses"].startswith(pins)
            assert len(guard["uses"].split("@")[1]) == 40
            assert guard["with"]["target-tag"] == version_ref
            assert guard["with"]["candidate-tag"].startswith("candidate-")
            assert "if" not in guard
            assert "continue-on-error" not in guard
            assert job["concurrency"]["cancel-in-progress"] is False
    assert pushes >= 1
