"""The Agent Skill in skills/geoctl: valid, and true to the command it describes."""

import json
import re
import shlex
import tomllib
from pathlib import Path

import pytest

from geoctl import cli, fix, output

ROOT = Path(__file__).parent.parent
SKILL = ROOT / "skills" / "geoctl"
PAGES = [SKILL / "SKILL.md", *sorted((SKILL / "references").glob("*.md"))]
EXAMPLES = {
    "<name>": "x",
    "<id>": "start",
    "<dump>": "x.dump",
    "<folder>": "x",
    "<folder for data>": "y",
    "<file.zip>": "x.zip",
    "<hash>": "0",
    "[service]": "webapp",
}


def frontmatter() -> dict[str, str]:
    head = (SKILL / "SKILL.md").read_text(encoding="utf-8").split("---\n")[1]
    return dict(line.split(": ", 1) for line in head.splitlines())


def commands(page: Path) -> list[str]:
    """Every `geoctl ...` written as code, and the bare command names of SKILL.md's lists of what needs asking."""
    text = page.read_text(encoding="utf-8")
    found = re.findall(r"^\s*(?:geoctl|uvx geoctl-cli) (.+)$", text, re.M) + re.findall(r"`geoctl ([^`]+)`", text)
    if page.name == "SKILL.md":
        section = text.split("## What you may do without asking")[1].split("## Rules")[0]
        found += [c for c in re.findall(r"`([^`]+)`", section) if c not in ("--yes", "uninstall", "splatnode")]
    return found


def test_the_skill_s_header_keeps_to_the_open_standard() -> None:
    head = frontmatter()
    assert set(head) <= {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
    assert head["name"] == SKILL.name and len(head["description"]) <= 1024 and len(head["compatibility"]) <= 500
    assert all(": " not in v for v in head.values())  # it would not be plain YAML any more
    assert "allowed-tools" not in head  # it grants an agent nothing


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_command_in_the_skill_is_one_geoctl_understands(page: Path) -> None:
    needs_argument = {"adopt": "x", "restore": "x", "plugin install": "x", "fix": "start"}
    for command in commands(page):
        line = command
        for name, example in EXAMPLES.items():
            line = line.replace(name, example)
        line += f" {needs_argument[line]}" if line in needs_argument else ""
        if "--help" in line:
            continue
        cli.build_parser().parse_args(shlex.split(line))


def test_the_skill_s_pages_are_all_linked_and_all_there() -> None:
    linked = set()
    for page in PAGES:
        for target in re.findall(r"\]\(([^)#]+)\)", page.read_text(encoding="utf-8")):
            if not target.startswith("https://"):
                assert (page.parent / target).is_file(), f"{page.name}: {target}"
                linked.add((page.parent / target).resolve())
    assert linked == {p.resolve() for p in PAGES[1:]}


def test_the_skill_names_every_fix_and_only_codes_geoctl_gives() -> None:
    text = (SKILL / "references" / "troubleshoot.md").read_text(encoding="utf-8")
    assert tuple(re.findall(r"^\| `([a-z-]+)` \|", text, re.M)) == fix.FIX_IDS
    source = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py"))
    for page in PAGES:
        for code in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", page.read_text(encoding="utf-8")):
            assert f'"{code}"' in source or f"{code}:" in source, f"{page.name}: {code}"
    codes = f"{output.EXIT_OK} done, {output.EXIT_ERROR} failed, {output.EXIT_USAGE} wrong usage, {output.EXIT_REFUSED}"
    assert codes in (SKILL / "SKILL.md").read_text(encoding="utf-8")


def test_the_plugin_and_the_package_have_one_version() -> None:
    package = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["version"] == package["version"]
    assert package["scripts"]["geoctl"] == package["scripts"]["geoctl-cli"]
