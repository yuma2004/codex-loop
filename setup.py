#!/usr/bin/env python3
"""Setup script for codex-loop"""

from setuptools import setup
from pathlib import Path

# Read the README
readme_file = Path(__file__).parent / "docs" / "codex_loop.md"
long_description = readme_file.read_text(encoding="utf-8") if readme_file.exists() else ""

setup(
    name="codex-loop",
    version="1.0.0",
    description="Codex CLIを使った擬似サブエージェントループ",
    long_description=long_description,
    long_description_content_type="text/markdown",
    author="Codex Loop Contributors",
    license="MIT",
    python_requires=">=3.10",
    py_modules=["codex_loop"],
    entry_points={
        "console_scripts": [
            "codex-loop=codex_loop:main",
        ],
    },
    install_requires=[],
    extras_require={
        "yaml": ["PyYAML>=6.0"],
    },
    classifiers=[
        "Development Status :: 4 - Beta",
        "Intended Audience :: Developers",
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
    ],
)
