"""Regression checks for the production image's source and dependency contract."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_installs_locked_runtime_and_copies_full_source() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert (
        "FROM python:3.14-slim@sha256:"
        "a7fb1e634c4a578f9e0bd6327f11a3cde11b7a9395f48e24360c0988bcc5c2bc" in dockerfile
    )
    assert (
        "ghcr.io/astral-sh/uv@sha256:"
        "2d890623d310b57771ce840f0da5eed5fc6d657da05ffaa45d82797b53fa3abc" in dockerfile
    )
    assert "UV_PROJECT_ENVIRONMENT=/opt/venv" in dockerfile
    copy_lock = "COPY pyproject.toml uv.lock ./"
    install_runtime = "RUN uv sync --frozen --no-dev --no-install-project"
    copy_source = "COPY . /app/"
    assert dockerfile.index(copy_lock) < dockerfile.index(install_runtime)
    assert dockerfile.index(install_runtime) < dockerfile.index(copy_source)
    assert "GIT_REF" not in dockerfile
    assert "git+" not in dockerfile
    assert "uv pip install" not in dockerfile
    assert 'CMD ["python", "app.py"]' in dockerfile


def test_uv_lock_uses_only_public_release_dependencies() -> None:
    with (ROOT / "uv.lock").open("rb") as lock_file:
        packages = tomllib.load(lock_file)["package"]

    for package in packages:
        source = package["source"]
        expected = (
            {"editable": "."}
            if package["name"] == "orrery"
            else {"registry": "https://pypi.org/simple"}
        )
        assert source == expected, package["name"]


def test_dockerignore_keeps_runtime_roots_in_the_build_context() -> None:
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    ignored_patterns = {
        line.strip() for line in ignored if line.strip() and not line.startswith("#")
    }

    required_roots = {
        "app.py",
        "catalog",
        "commerce",
        "trust",
        "stars",
        "pages",
        "static",
    }
    assert not required_roots & ignored_patterns
    assert "*" not in ignored_patterns
    assert {
        ".git",
        ".env",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        ".idea",
        ".vscode",
    } <= ignored_patterns
