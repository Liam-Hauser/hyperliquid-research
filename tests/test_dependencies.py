"""constraints.txt pins every requirement with ==, at a version the requirement files allow. Only the direct
requirements are checked here; that the pins cover the whole dependency closure needs a real resolver
(`pip install --dry-run --ignore-installed -r requirements-dev.txt -c constraints.txt`)."""
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def _requirements(path: Path) -> list[Requirement]:
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line.startswith("-r"):
            found += _requirements(path.parent / line[2:].strip())
        elif line:
            found.append(Requirement(line))
    return found


def test_constraints_pin_every_requirement_within_its_range():
    pinned = {}
    for pin in _requirements(ROOT / "constraints.txt"):
        (spec,) = pin.specifier
        assert spec.operator == "==", f"constraints.txt must pin exactly: {pin}"
        pinned[canonicalize_name(pin.name)] = spec.version
    for req in _requirements(ROOT / "requirements-dev.txt"):
        version = pinned.get(canonicalize_name(req.name))
        assert version is not None, f"{req.name} is not pinned in constraints.txt"
        assert req.specifier.contains(version, prereleases=True), f"{req.name}=={version} breaks {req}"
