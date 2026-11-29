"""The project's shape: one program, no runtime dependency, module boundaries."""

import ast
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent
SOURCE = ROOT / "src" / "kaban_dispatcher"


def test_placeholder() -> None:
    assert SOURCE.is_dir()


def test_one_script_and_no_runtime_dependency() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert set(project["scripts"]) == {"kaban-dispatcher"}
    assert project["scripts"]["kaban-dispatcher"] == "kaban_dispatcher.__main__:main"
    assert project["dependencies"] == []


def imports_of(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def test_only_the_standard_library_and_the_package() -> None:
    for path in SOURCE.rglob("*.py"):
        for name in imports_of(path):
            top = name.split(".")[0]
            assert top == "kaban_dispatcher" or top in sys.stdlib_module_names, (
                f"{path.name} imports {name}"
            )


def test_dispatch_does_not_know_the_command_adapter() -> None:
    forbidden = {"kaban_dispatcher.adapters.command", "kaban_dispatcher.process"}
    for name in ("dispatch.py", "held_run.py", "outcomes.py", "rules.py"):
        found = imports_of(SOURCE / name) & forbidden
        assert not found, f"{name} imports {found}"
