import os
import pathlib
import re
import tomllib

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
# Root of a bot-flow checkout; the canonical workflows are in its `workflows` folder.
BOT_FLOW_DIR = os.environ.get("BOT_FLOW_DIR")
REPOSITORY = "https://github.com/rolfsimoes/hub-client"
RELEASE_VERSION = "0.1.0"
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "release.yml"


@pytest.fixture(scope="module")
def pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def project(pyproject):
    return pyproject["project"]


def test_name_and_version(project):
    assert project["name"] == "hub-client"
    assert project["version"] == RELEASE_VERSION


def test_python_requirement(project):
    assert project["requires-python"] == ">=3.11"


def test_console_script_is_hub(project):
    assert project["scripts"] == {"hub": "hubclient.cli:main"}


def test_no_runtime_dependencies(project):
    assert not project.get("dependencies")
    assert "dependencies" not in project.get("dynamic", [])


def test_test_extra_has_the_tools(project):
    names = {
        re.split(r"[<>=!~ \[]", item, maxsplit=1)[0]
        for item in project["optional-dependencies"]["test"]
    }
    assert {"pytest", "pytest-asyncio", "pytest-timeout", "pytest-cov", "ruff"} <= names
    assert {"aiohttp", "trustme"} <= names


def test_packages_are_found_by_name(pyproject):
    assert pyproject["tool"]["setuptools"]["packages"]["find"]["include"] == ["hubclient*"]


def test_pytest_configuration(pyproject):
    options = pyproject["tool"]["pytest"]["ini_options"]
    assert options["asyncio_mode"] == "auto"
    assert options["testpaths"] == ["tests"]
    assert "--timeout=10" in options["addopts"]
    assert "--strict-markers" in options["addopts"]
    markers = {item.split(":", 1)[0] for item in options["markers"]}
    assert markers == {"unit", "integration"}


def test_ruff_configuration(pyproject):
    ruff = pyproject["tool"]["ruff"]
    assert ruff["line-length"] == 100
    assert ruff["target-version"] == "py311"
    assert ruff["lint"]["select"] == ["E", "F", "W", "I", "B", "UP"]


def test_license_is_declared_as_pep_639_mit(project):
    assert project["license"] == "MIT"
    assert "LICENSE" in project["license-files"]


def test_build_backend_supports_pep_639(pyproject):
    requirements = pyproject["build-system"]["requires"]
    minimums = []
    for requirement in requirements:
        match = re.match(r"\s*setuptools\s*>=\s*(\d+)", requirement)
        if match:
            minimums.append(int(match.group(1)))
    assert minimums, requirements
    assert max(minimums) >= 77


def test_authors(project):
    authors = project["authors"]
    assert authors
    assert all(isinstance(author.get("name"), str) and author["name"] for author in authors)


def test_keywords(project):
    keywords = project["keywords"]
    assert isinstance(keywords, list)
    assert keywords
    assert all(isinstance(keyword, str) and keyword for keyword in keywords)


def test_classifiers_are_present_and_without_license(project):
    classifiers = project["classifiers"]
    assert "Programming Language :: Python :: 3" in classifiers
    assert "Programming Language :: Python :: 3.11" in classifiers
    assert "Development Status :: 3 - Alpha" in classifiers
    assert not [entry for entry in classifiers if entry.startswith("License ::")]


def test_classifiers_are_valid_trove_classifiers(project):
    trove = pytest.importorskip("trove_classifiers")
    invalid = [entry for entry in project["classifiers"] if entry not in trove.classifiers]
    assert invalid == []


def test_urls_point_to_the_public_mirror(project):
    urls = project["urls"]
    assert urls["Homepage"].rstrip("/") == REPOSITORY
    for key in ("Homepage", "Repository", "Issues"):
        assert key in urls
        assert urls[key].startswith(REPOSITORY)


def test_license_file():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert lines[0] == "MIT License"
    assert re.search(r"^Copyright \(c\) \d{4} \S", text, re.MULTILINE)
    assert "Permission is hereby granted, free of charge" in text


def test_gitignore_excludes_build_artifacts():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    lines = [line.strip() for line in lines]
    for entry in ("/build/", "/dist/", "*.egg-info/"):
        assert entry in lines


# --- release workflow ---


def _workflow():
    assert WORKFLOW.is_file(), f"missing {WORKFLOW}"
    return WORKFLOW.read_text(encoding="utf-8")


def _workflow_code():
    lines = _workflow().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_release_workflow_triggers_only_on_version_tags():
    text = _workflow_code()
    match = re.search(r"^on:\s*\n((?:[ \t]+.*\n?|\n)+)", text, re.MULTILINE)
    assert match, "no on: block"
    block = match.group(1)
    assert re.search(r"^\s+push:", block, re.MULTILINE)
    assert re.search(r"""^\s+tags:\s*\n\s+-\s*["']?v\*["']?\s*$""", block, re.MULTILINE)
    assert "branches" not in block
    assert "pull_request" not in text
    assert "workflow_dispatch" not in text
    assert "schedule" not in text


def test_release_workflow_has_build_and_publish_jobs():
    text = _workflow_code()
    assert re.search(r"^  build:", text, re.MULTILINE)
    assert re.search(r"^  publish:", text, re.MULTILINE)
    assert re.search(r"needs:\s*\[?\s*build\s*\]?", text)


def test_release_workflow_uses_trusted_publishing():
    text = _workflow_code()
    assert re.search(r"^\s+id-token:\s*write\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+environment:\s*pypi\s*$", text, re.MULTILINE)
    assert re.search(r"uses:\s*pypa/gh-action-pypi-publish@\S+", text)


def test_release_workflow_has_no_secrets():
    text = _workflow_code()
    assert "secrets." not in text
    assert not re.search(r"^\s*password\s*:", text, re.MULTILINE)
    assert "PYPI_API_TOKEN" not in text


def test_release_workflow_builds_and_checks_the_distribution():
    text = _workflow_code()
    assert "python -m build" in text
    assert re.search(r"twine check\s+--strict", text)
    assert "actions/upload-artifact" in text
    assert "actions/download-artifact" in text


def test_release_workflow_compares_tag_with_project_version():
    text = _workflow_code()
    assert "GITHUB_REF_NAME" in text or "github.ref_name" in text
    assert "pyproject.toml" in text
    assert re.search(r"\$\{\w+#v\}", text) or "lstrip" in text or "removeprefix" in text


def test_release_jobs_run_only_for_the_public_owner():
    text = _workflow_code()
    guard = re.compile(
        r"^    if:\s*github\.repository_owner\s*==\s*['\"]rolfsimoes['\"]\s*$", re.MULTILINE
    )
    for job in ("build", "publish"):
        match = re.search(rf"^  {job}:\n((?:    .*\n|\n)+)", text, re.MULTILINE)
        assert match, f"no {job} job"
        assert guard.search(match.group(1)), f"{job} job lacks the repository_owner guard"


def test_release_workflow_names_no_package_of_another_project():
    text = _workflow_code()
    assert "hub-terminal" not in text
    assert "hubterm" not in text


# --- fork workflows ---


def test_workflows_are_the_expected_files():
    names = sorted(path.name for path in WORKFLOWS.glob("*"))
    assert names == ["mirror.yml", "release.yml", "sync-fork.yml", "upstream-pr.yml"]


@pytest.mark.parametrize("name", ["sync-fork.yml", "upstream-pr.yml", "mirror.yml"])
def test_fork_workflow_is_the_canonical_copy(name):
    if not BOT_FLOW_DIR:
        pytest.skip("BOT_FLOW_DIR is not set; it names the root of a bot-flow checkout")
    canonical = pathlib.Path(BOT_FLOW_DIR) / "workflows" / name
    assert canonical.is_file(), f"missing {canonical}"
    assert (WORKFLOWS / name).read_bytes() == canonical.read_bytes()


def test_agents_documents_the_mirror_workflow_and_secret():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "mirror.yml" in text
    assert "MIRROR_TOKEN" in text


@pytest.mark.parametrize("name", ["sync-fork.yml", "upstream-pr.yml", "mirror.yml"])
def test_fork_workflow_is_bot_flow_v6(name):
    first = (WORKFLOWS / name).read_text(encoding="utf-8").splitlines()[0]
    assert first == "# bot-flow v6"


def test_release_checks_out_full_history():
    text = _workflow_code()
    assert re.search(r"fetch-depth:\s*0\b", text)


def test_release_requires_the_tagged_commit_on_the_default_branch_before_build():
    text = _workflow_code()
    match = re.search(
        r"git merge-base --is-ancestor[^\n]*origin/"
        r"(?:\$\{\{\s*github\.event\.repository\.default_branch\s*\}\}|main)",
        text,
    )
    assert match, "no ancestor check against origin/<default branch>"
    build = text.find("python -m build")
    assert build != -1
    assert match.start() < build, "the branch check must come before the build"


def test_agents_says_mirror_copies_are_bot_flow_v6():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "bot-flow v6" in text
    assert "bot-flow v5" not in text
    assert "bot-flow v4" not in text


def test_agents_says_mirror_leaves_out_agent_files_and_fork_workflows():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "mirror" in text.lower()
    assert "AGENTS.md" in text
    assert "CLAUDE.md" in text
    assert "llms.txt" in text
    assert "left out" in text or "leaves out" in text


def test_agents_says_release_publishes_only_a_tag_on_main():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    release = text[text.index("## Release") :]
    assert "tag" in release
    assert re.search(r"on `main`", release)
    assert re.search(r"refuses|only", release)


def test_changelog_mirror_line_does_not_push_main():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "mirror.yml" in text
    assert "pushes `main` and the `v*` tags" not in text
