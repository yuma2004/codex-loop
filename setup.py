#!/usr/bin/env python3
"""Setup script for codex-loop (reads pyproject.toml when available)."""

from pathlib import Path

from setuptools import setup

import codex_loop

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None

project: dict = {}
if tomllib:
    pyproject_path = Path(__file__).parent / "pyproject.toml"
    if pyproject_path.exists():
        project = tomllib.loads(pyproject_path.read_text(encoding="utf-8")).get("project", {})

name = project.get("name", "codex-loop")
version = project.get("version", codex_loop.__version__)
description = project.get("description", "Codex CLI loop automation")
readme = project.get("readme", "docs/codex_loop.md")
python_requires = project.get("requires-python", ">=3.10")
classifiers = project.get("classifiers", [])
optional_deps = project.get("optional-dependencies", {})
scripts = project.get("scripts", {})
entry_points = {
    "console_scripts": [f"{name}={target}" for name, target in scripts.items()]
}

readme_file = Path(__file__).parent / readme
long_description = readme_file.read_text(encoding="utf-8") if readme_file.exists() else ""

setup(
    name=name,
    version=version,
    description=description,
    long_description=long_description,
    long_description_content_type="text/markdown",
    author="Codex Loop Contributors",
    license="MIT",
    python_requires=python_requires,
    py_modules=["codex_loop"],
    entry_points=entry_points,
    install_requires=[],
    extras_require=optional_deps,
    include_package_data=True,
    classifiers=classifiers,
)
