"""Every dependency manifest is covered by ``.github/dependabot.yml`` or excluded on purpose.

A manifest Dependabot is not told about is never updated and nothing says so — the silence
reads as "up to date". So the tracked files are walked and each manifest has to be under an
``updates`` entry or named in ``EXCLUDED`` with its reason, and an entry pointing at a
directory with no manifest is a failure too.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]

#: Manifests deliberately not covered. The reasons are in ``dependabot.yml``'s header too.
EXCLUDED = {
    "ios/Package.swift": "no remote package",
    "site/package.json": "no dependencies and no lockfile",
}


def _ecosystem(path: PurePosixPath) -> str | None:
    """The Dependabot ecosystem that reads this file, or None if it is not a manifest."""
    name = path.name
    if name in {"uv.lock", "pyproject.toml"}:
        return "uv"
    if name == "package.json":
        return "npm"
    if name == "Dockerfile" or name.endswith(".Dockerfile"):
        return "docker"
    if name.startswith(("docker-compose", "compose.")) and path.suffix in {".yml", ".yaml"}:
        return "docker-compose"
    if name in {"Package.swift", "Package.resolved"}:
        return "swift"
    if path.parent == PurePosixPath(".github/workflows") and path.suffix in {".yml", ".yaml"}:
        return "github-actions"
    return None


def _directory(ecosystem: str, path: PurePosixPath) -> str:
    # One lockfile serves the whole uv workspace, and `/` is how Dependabot spells
    # `.github/workflows`.
    if ecosystem in {"uv", "github-actions"} or path.parent == PurePosixPath("."):
        return "/"
    return f"/{path.parent}"


def _updates() -> list[dict[str, Any]]:
    loaded = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    updates = loaded["updates"]
    assert isinstance(updates, list)
    return updates


def _manifests() -> dict[str, tuple[str, str]]:
    listed = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True
    )
    found = {}
    for line in listed.stdout.splitlines():
        path = PurePosixPath(line)
        ecosystem = _ecosystem(path)
        if ecosystem is not None:
            found[line] = (ecosystem, _directory(ecosystem, path))
    return found


def test_every_manifest_is_covered_or_excluded() -> None:
    covered = {(entry["package-ecosystem"], entry["directory"]) for entry in _updates()}
    manifests = _manifests()
    missing = {p for p, key in manifests.items() if key not in covered} - EXCLUDED.keys()
    assert not missing, f"not in .github/dependabot.yml and not excluded: {sorted(missing)}"
    assert covered <= set(manifests.values()), "an entry points at a directory with no manifest"


def test_the_exclusions_are_still_true() -> None:
    assert EXCLUDED.keys() <= _manifests().keys()
    assert ".package(" not in (ROOT / "ios" / "Package.swift").read_text(encoding="utf-8")
    project = ROOT / "ios" / "App" / "Motet.xcodeproj" / "project.pbxproj"
    assert "XCRemoteSwiftPackageReference" not in project.read_text(encoding="utf-8")
    assert "ependencies" not in (ROOT / "site" / "package.json").read_text().replace(
        "no dependencies", ""
    )


def test_every_image_is_named_where_dependabot_looks() -> None:
    """Dependabot reads ``FROM`` lines only, so an image named in ``COPY --from`` is unseen."""
    for path, (ecosystem, _) in _manifests().items():
        if ecosystem == "docker":
            unseen = re.findall(r"^COPY\s.*--from=(\S*[/:]\S*)", (ROOT / path).read_text(), re.M)
            assert not unseen, f"{path}: give {unseen} a FROM stage of its own"


def test_every_ecosystem_waits_a_week_and_never_ignores_a_security_fix() -> None:
    for entry in _updates():
        assert entry["cooldown"]["default-days"] >= 7, entry["package-ecosystem"]
        for rule in entry.get("ignore", []):
            # `update-types` limits version updates alone. `versions` limits security fixes
            # as well, so it is for `docker`, which has none.
            assert "update-types" in rule or entry["package-ecosystem"] == "docker", rule
