#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["packaging>=24", "pyyaml>=6"]
#
# [tool.uv]
# exclude-newer = "2026-12-18T00:00:00Z"
# ///
"""Triage, fix and check this repository's open Dependabot alerts.

    uv run .claude/skills/fix-dependabot/scripts/alerts.py triage   # report only
    uv run .claude/skills/fix-dependabot/scripts/alerts.py apply    # report, then write the fixes
    uv run .claude/skills/fix-dependabot/scripts/alerts.py check    # prove the working tree is good

Every fix is resolved by pnpm or uv in a scratch folder first, so the report shows what
really happens and not what the version ranges suggest. The audits of pnpm and uv serve as a
second source, because Dependabot doesn't report everything. For npm the script tries, in the
order this project prefers: a lockfile refresh, then a higher version floor on a direct
dependency, and only then an override. Nothing is ever committed.
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import functools
import json
import operator
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
import urllib.request
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[4]
FOLDERS = ["frontend", "backend", "database_migrations"]
SEVERITIES = ["critical", "high", "medium", "low", "unknown"]

# Packages that are published together. The Angular framework packages even require each
# other's exact version, so raising one means raising the whole group.
RELEASE_GROUPS = [
    {"@angular/build", "@angular/cli"},
    {"@angular/cdk", "@angular/material"},
    {
        "@angular/common",
        "@angular/compiler",
        "@angular/compiler-cli",
        "@angular/core",
        "@angular/forms",
        "@angular/platform-browser",
        "@angular/router",
    },
]

ROUTES = {
    "refresh": "lockfile refresh",
    "floor": "version floor",
    "override": "override",
    "done": "already fixed here",
    "none": "NO FIX YET",
    "look": "NEEDS A LOOK",
}


class Problem(Exception):
    """Something the user has to know about; printed without a traceback."""


def run(cmd: list[str], cwd: Path | str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(cmd, cwd=cwd or ROOT, text=True, capture_output=True)
    if check and done.returncode:
        raise Problem(f"`{' '.join(cmd)}` failed:\n{(done.stderr.strip() or done.stdout.strip())[-1500:]}")
    return done


# ── Versions ─────────────────────────────────────────────────────────────────────────────


def key(version: str, ecosystem: str):
    """Sort key for a version, following PEP 440 for pip and semver for npm."""
    if ecosystem == "pip":
        return Version(version)
    m = re.fullmatch(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+.*)?", version)
    if not m:
        raise ValueError(f"not a semver version: {version}")
    pre = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in m[4].split(".")) if m[4] else ()
    return (int(m[1]), int(m[2] or 0), int(m[3] or 0), not pre, pre)


def major(version: str) -> str:
    return version.lstrip("v").split(".")[0]


COMPARE = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt, "=": operator.eq}


def in_range(version: str, advisory_range: str, ecosystem: str) -> bool:
    for part in advisory_range.split(","):
        op, bound = re.match(r"\s*(>=|<=|>|<|=)\s*(\S+)", part).groups()
        if not COMPARE[op](key(version, ecosystem), key(bound, ecosystem)):
            return False
    return True


def lower_bounds(npm_range: str) -> list[str] | None:
    """The lowest version each part of a package.json range allows; None if it can't be told."""
    bounds = []
    for part in npm_range.split("||"):
        m = re.match(r"\s*([\^~=v>]*|<=?)\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?(-[0-9A-Za-z.-]+)?", part)
        if not m:
            return None
        bounds.append("0.0.0" if m[1].startswith("<") else f"{m[2]}.{m[3] or 0}.{m[4] or 0}{m[5] or ''}")
    return bounds


def excludes_vulnerable(npm_range: str, alerts: Iterable[Alert]) -> bool:
    """True when no version that this range allows can be a vulnerable one."""
    bounds = lower_bounds(npm_range)
    return bounds is not None and not any(a.hits(b) for a in alerts for b in bounds)


# ── Alerts ───────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Alert:
    number: int
    severity: str
    ecosystem: str
    name: str
    manifest: str
    ranges: tuple[str, ...]
    ghsa: str
    cve: str | None
    summary: str
    description: str
    patched: bool

    @property
    def label(self) -> str:
        return f"#{self.number}" if self.number else "audit"

    @property
    def folder(self) -> str:
        return str(Path(self.manifest).parent)

    @property
    def ids(self) -> str:
        return f"{self.ghsa} / {self.cve}" if self.cve else self.ghsa

    def hits(self, version: str) -> bool:
        try:
            return any(in_range(version, r, self.ecosystem) for r in self.ranges)
        except (InvalidVersion, ValueError):
            return False

    @classmethod
    def parse(cls, raw: dict) -> Alert:
        package, advisory = raw["dependency"]["package"], raw["security_advisory"]
        name = clean_name(package["name"], package["ecosystem"])
        # An advisory can cover several version lines of one package, and the alert itself only
        # names the line in use. All of them count, or a "fix" could land in another bad line.
        lines = [
            v
            for v in advisory["vulnerabilities"]
            if v["package"]["ecosystem"] == package["ecosystem"]
            and clean_name(v["package"]["name"], package["ecosystem"]) == name
        ]
        if "security_vulnerability" in raw:
            lines.append(raw["security_vulnerability"])
        ranges = {v["vulnerable_version_range"] for v in lines}
        return cls(
            number=raw["number"],
            severity=advisory["severity"],
            ecosystem=package["ecosystem"],
            name=name,
            manifest=raw["dependency"]["manifest_path"],
            ranges=tuple(sorted(ranges)),
            ghsa=advisory["ghsa_id"],
            cve=advisory["cve_id"],
            summary=advisory["summary"],
            description=(advisory["description"] or "").replace("\r", ""),
            patched=any(v["first_patched_version"] for v in lines),
        )


def clean_name(name: str, ecosystem: str) -> str:
    name = re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "pip" else name
    # Names end up as command arguments, so refuse anything that could be read as an option.
    if not re.fullmatch(r"(@[\w.~-]+/)?[\w.~][\w.~-]*", name) and ecosystem in ("pip", "npm"):
        raise Problem(f"unexpected package name in an alert: {name!r}")
    return name


def load_alerts(source: str | None) -> list[Alert]:
    if source:
        raw = json.loads(Path(source).read_text(encoding="utf-8"))
    else:
        path = "repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100"
        raw = [json.loads(line) for line in run(["gh", "api", "--paginate", path, "--jq", ".[]"]).stdout.splitlines()]
    return by_severity(Alert.parse(r) for r in raw)


def by_severity(alerts: Iterable[Alert]) -> list[Alert]:
    return sorted(alerts, key=lambda a: (SEVERITIES.index(a.severity), a.name, a.number))


def by_name(alerts: Iterable[Alert]) -> dict[str, list[Alert]]:
    groups: dict[str, list[Alert]] = defaultdict(list)
    for a in alerts:
        groups[a.name].append(a)
    return groups


@dataclass(frozen=True)
class Finding:
    folder: str
    name: str
    ids: frozenset[str]
    fixable: bool

    @property
    def id(self) -> str:
        return next((i for i in sorted(self.ids) if i.startswith("GHSA-")), min(self.ids))


def audit(path: Path) -> list[Finding]:
    """What the package manager's own audit finds in the lockfile of a folder."""
    npm = (path / "pnpm-lock.yaml").exists()
    options = ["--frozen", "--preview-features", "audit,json-output", "--output-format", "json"]
    cmd = ["pnpm", "audit", "--json"] if npm else ["uv", "audit", *options]
    done = run(cmd, path, check=False)  # both end with an error code as soon as they find something
    try:
        # Strict on purpose: an error message read as "nothing found" would hide real problems.
        if npm:
            return [
                Finding(path.name, a["module_name"], frozenset({a["github_advisory_id"]}), a["patched_versions"] != "<0.0.0")
                for a in json.loads(done.stdout)["advisories"].values()
            ]
        return [
            Finding(path.name, v["dependency"]["name"], frozenset({v["id"], *v["aliases"]}), bool(v["fix_versions"]))
            for v in json.loads(done.stdout)["vulnerabilities"]
        ]
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise Problem(f"`{' '.join(cmd)}` gave no usable answer:\n{(done.stderr or done.stdout)[-600:]}") from e


def unreported(alerts: list[Alert]) -> list[Alert]:
    """What the audits find and Dependabot didn't report, in the form of alerts.

    This does happen: a critical hole in maplibre-gl 6.1.0 never became an alert in this repository.
    """
    known = {i for a in alerts for i in (a.ghsa, a.cve)}
    with futures.ThreadPoolExecutor() as pool:
        found = [f for part in pool.map(lambda folder: audit(ROOT / folder), FOLDERS) for f in part]
    extra = []
    for folder, name, advisory_id in sorted({(f.folder, f.name, f.id) for f in found if not f.ids & known}):
        if not re.fullmatch(r"GHSA(-[0-9a-z]{4}){3}", advisory_id):
            print(f"Look at this by hand: the audit of {folder} reports {advisory_id} for {name}.\n")
            continue
        lock = "pnpm-lock.yaml" if (ROOT / folder / "pnpm-lock.yaml").exists() else "uv.lock"
        package = {"name": name, "ecosystem": "npm" if lock == "pnpm-lock.yaml" else "pip"}
        advisory = json.loads(run(["gh", "api", f"/advisories/{advisory_id}"]).stdout)
        where = {"package": package, "manifest_path": f"{folder}/{lock}"}
        extra.append(Alert.parse({"number": 0, "dependency": where, "security_advisory": advisory}))
    return extra


# ── Registries ───────────────────────────────────────────────────────────────────────────


def fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)


@functools.cache
def npm_info(name: str) -> dict:
    return fetch_json("https://registry.npmjs.org/" + name.replace("/", "%2f"))


def npm_releases(name: str) -> list[str]:
    return sorted((v for v in npm_info(name)["versions"] if "-" not in v), key=lambda v: key(v, "npm"))


def npm_declares(name: str, version: str, dependency: str) -> str | None:
    meta = npm_info(name)["versions"].get(version, {})
    return {**meta.get("optionalDependencies", {}), **meta.get("dependencies", {})}.get(dependency)


@functools.cache
def pypi_releases(name: str) -> list[str]:
    found = []
    for version, files in fetch_json(f"https://pypi.org/pypi/{name}/json")["releases"].items():
        try:
            if files and not all(f["yanked"] for f in files) and not Version(version).is_prerelease:
                found.append(version)
        except InvalidVersion:
            continue
    return sorted(found, key=Version)


def split_fixable(
    alerts: list[Alert], locked: set[str], releases: list[str], ecosystem: str
) -> tuple[list[Alert], list[Alert], str | None]:
    """(alerts without any fixed release, the others, lowest release that fixes all the others)."""
    vulnerable = min((v for v in locked if any(a.hits(v) for a in alerts)), key=lambda v: key(v, ecosystem))
    newer = [v for v in releases if key(v, ecosystem) > key(vulnerable, ecosystem)]
    stuck = [a for a in alerts if all(a.hits(v) for v in newer)]
    fixable = [a for a in alerts if a not in stuck]
    target = next((v for v in newer if not any(a.hits(v) for a in fixable)), None) if fixable else None
    return stuck, fixable, target


# ── Results ──────────────────────────────────────────────────────────────────────────────


@dataclass
class Fix:
    name: str
    alerts: list[Alert]
    old: set[str]
    new: set[str]
    route: str
    note: str = ""


@dataclass
class FolderPlan:
    folder: str
    fixes: list[Fix] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    edits: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ── Python (uv) ──────────────────────────────────────────────────────────────────────────


class UvLock:
    def __init__(self, text: str) -> None:
        self.versions: dict[str, set[str]] = defaultdict(set)
        self.needs: dict[str, set[str]] = defaultdict(set)
        self.direct: set[str] = set()
        for p in tomllib.loads(text)["package"]:
            name = clean_name(p["name"], "pip")
            lists = [p.get("dependencies", []), *p.get("optional-dependencies", {}).values()]
            if "virtual" in p["source"] or "editable" in p["source"]:
                lists += p.get("dev-dependencies", {}).values()
                self.direct = {clean_name(d["name"], "pip") for deps in lists for d in deps}
                continue
            self.versions[name].add(p["version"])
            self.needs[name] |= {clean_name(d["name"], "pip") for deps in lists for d in deps}

    def direct_ancestors(self, name: str) -> list[str]:
        def reaches(start: str) -> bool:
            seen, queue = {start}, deque([start])
            while queue:
                for child in self.needs.get(queue.popleft(), ()):
                    if child == name:
                        return True
                    if child not in seen:
                        seen.add(child)
                        queue.append(child)
            return False

        return sorted(d for d in self.direct if reaches(d))


def raise_pip_floor(text: str, name: str, version: str, direct: bool) -> str | None:
    """Raise `name>=…` where pyproject.toml already has it, or add it to constraint-dependencies."""
    pattern = r"[-_.]+".join(map(re.escape, name.split("-")))
    text, count = re.subn(rf'(?i)("{pattern}(?:\[[^\]"]*\])?\s*>=\s*)[^",]+', rf"\g<1>{version}", text, count=1)
    if count:
        return text
    if direct:
        return None  # pinned some other way, so a person should decide
    entry = f'"{name}>={version}"'
    if m := re.search(r"^constraint-dependencies\s*=\s*\[(.*?)\]", text, re.M | re.S):
        items = m[1].rstrip().rstrip(",")
        multiline = "\n" in m[1]
        new = f"{items},\n    {entry},\n" if multiline else f"{items}, {entry}" if items.strip() else entry
        return text[: m.start(1)] + new + text[m.end(1) :]
    if m := re.search(r"^\[tool\.uv\]\s*\n", text, re.M):
        return text[: m.end()] + f"constraint-dependencies = [{entry}]\n" + text[m.end() :]
    return f"{text.rstrip()}\n\n[tool.uv]\nconstraint-dependencies = [{entry}]\n"


def plan_uv(folder: str, alerts: list[Alert]) -> FolderPlan:
    plan, path = FolderPlan(folder), ROOT / folder
    project = original = (path / "pyproject.toml").read_text(encoding="utf-8")
    lock = UvLock((path / "uv.lock").read_text(encoding="utf-8"))
    pending: list[Fix] = []

    for name, group in by_name(alerts).items():
        locked = lock.versions.get(name, set())
        live = [a for a in group if any(a.hits(v) for v in locked)]
        if not live:
            plan.fixes.append(Fix(name, group, locked, locked, "done"))
            continue
        releases = pypi_releases(name)
        stuck, fixable, target = split_fixable(live, locked, releases, "pip")
        if stuck:
            plan.fixes.append(Fix(name, stuck, locked, locked, "none", f"{releases[-1]} is the newest release"))
        if not fixable:
            continue
        direct = name in lock.direct
        raised = raise_pip_floor(project, name, target, direct)
        if raised is None:
            plan.fixes.append(Fix(name, fixable, locked, locked, "look", f"needs {target}, but it has no `>=` floor"))
            continue
        project = raised
        where = "dependencies" if direct else "constraint-dependencies"
        via = "" if direct else f"; comes in through {', '.join(lock.direct_ancestors(name))}"
        pending.append(Fix(name, fixable, locked, set(), "floor", f"{name}>={target} in {where}{via}"))
        plan.edits.append(f"{folder}/pyproject.toml: {name}>={target} ({where})")
        if major(target) not in {major(v) for v in locked}:
            plan.notes.append(f"{name} makes a MAJOR step to {target}: read its release notes and test it")

    if project != original:
        with tempfile.TemporaryDirectory(prefix="fix-dependabot-") as tmp:
            for file in path.iterdir():
                if file.name in ("README.md", "uv.lock", ".python-version"):
                    (Path(tmp) / file.name).write_bytes(file.read_bytes())
            (Path(tmp) / "pyproject.toml").write_text(project, encoding="utf-8")
            run(["uv", "lock"], tmp)
            new_text = (Path(tmp) / "uv.lock").read_text(encoding="utf-8")
        new = UvLock(new_text)
        for fix in pending:
            fix.new = new.versions.get(fix.name, set())
            if any(a.hits(v) for a in fix.alerts for v in fix.new):
                fix.route, fix.note = "look", "still vulnerable after raising the floor"
        plan.files = {"pyproject.toml": project, "uv.lock": new_text}
    plan.fixes += pending
    return plan


# ── Frontend (pnpm) ──────────────────────────────────────────────────────────────────────


def split_node(node: str) -> tuple[str, str]:
    """'@scope/name@1.2.3(peer@4)' → ('@scope/name', '1.2.3')"""
    at = node.index("@", 1)
    return node[:at], node[at + 1 :].split("(")[0]


class PnpmLock:
    def __init__(self, text: str) -> None:
        data = yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        snapshots = data["snapshots"]

        def node(name: str, version: str) -> str | None:
            # An alias is stored as `alias: real-name@1.2.3`.
            return next((n for n in (f"{name}@{version}", version) if n in snapshots), None)

        self.versions: dict[str, set[str]] = defaultdict(set)
        for package in data["packages"]:
            name, version = split_node(package)
            self.versions[name].add(version)

        self.direct: dict[str, str] = {}
        self.direct_node: dict[str, str] = {}
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            for name, dep in data["importers"]["."].get(section, {}).items():
                self.direct[name] = dep["version"].split("(")[0]
                if found := node(name, dep["version"]):
                    self.direct_node[name] = found

        self.children: dict[str, set[str]] = {}
        owners: dict[str, set[str]] = defaultdict(set)
        peers: dict[str, set[str]] = defaultdict(set)
        for parent, meta in snapshots.items():
            deps = {**(meta or {}).get("dependencies", {}), **(meta or {}).get("optionalDependencies", {})}
            wanted_peers = (data["packages"].get("@".join(split_node(parent))) or {}).get("peerDependencies", {})
            self.children[parent] = set()
            for dep, version in deps.items():
                if child := node(dep, str(version)):
                    self.children[parent].add(child)
                    (peers if dep in wanted_peers else owners)[child].add(parent)
        # A package that is only a peer of its parent was brought in by something else, so peers
        # count as parents only when nothing else explains why the package is there.
        self.parents = {
            n: owners[n] or (set() if n in self.direct_node.values() else peers[n]) for n in snapshots
        }

        self.depth: dict[str, int] = {n: 1 for n in self.direct_node.values()}
        queue = deque(self.depth)
        while queue:
            current = queue.popleft()
            for child in self.children[current]:
                if child not in self.depth:
                    self.depth[child] = self.depth[current] + 1
                    queue.append(child)

    def vulnerable_nodes(self, name: str, alerts: list[Alert]) -> list[str]:
        return [n for n in self.children if split_node(n)[0] == name and any(a.hits(split_node(n)[1]) for a in alerts)]

    def leading_to(self, name: str, alerts: list[Alert]) -> set[str]:
        """Every installed package on a path from package.json to a vulnerable version of `name`."""
        queue = deque(self.vulnerable_nodes(name, alerts))
        seen = set(queue)
        while queue:
            for parent in self.parents[queue.popleft()] - seen:
                seen.add(parent)
                queue.append(parent)
        return seen

    def direct_ancestors(self, name: str, alerts: list[Alert]) -> set[str]:
        """The packages in package.json that bring a vulnerable version of `name` in."""
        path = self.leading_to(name, alerts)
        return {direct for direct, node in self.direct_node.items() if node in path}

    def first_hops(self, direct: str, name: str, alerts: list[Alert]) -> set[str]:
        """The dependencies of a package.json package through which `name` comes in."""
        return {split_node(c)[0] for c in self.children[self.direct_node[direct]] & self.leading_to(name, alerts)}

    def direct_parents(self, name: str, alerts: list[Alert]) -> set[str]:
        """The packages that depend on a vulnerable version of `name` themselves."""
        return {split_node(p)[0] for n in self.vulnerable_nodes(name, alerts) for p in self.parents[n]}


@dataclass
class Override:
    parent: str
    child: str
    version: str
    comment: str

    @property
    def selector(self) -> str:
        return f"{self.parent}>{self.child}"

    def add_to(self, workspace: str) -> str:
        lines = textwrap.wrap(self.comment, 84, break_long_words=False, break_on_hyphens=False)
        entry = "".join(f"  # {line}\n" for line in lines) + f"  '{self.selector}': ^{self.version}\n"
        existing = re.compile(rf"(?:^  #.*\n)*^  ['\"]?{re.escape(self.selector)}['\"]?:.*\n?", re.M)
        if existing.search(workspace):
            return existing.sub(lambda _: entry, workspace, count=1)
        if m := re.search(r"^overrides:[ \t]*\n", workspace, re.M):
            return workspace[: m.end()] + entry + workspace[m.end() :]
        block = f"overrides:\n{entry}\n"
        if m := re.search(r"^minimumReleaseAge:", workspace, re.M):
            return workspace[: m.start()] + block + workspace[m.start() :]
        return f"{workspace.rstrip()}\n\n{block}"


@dataclass
class Frontend:
    """The files that decide what pnpm installs."""

    package: str
    workspace: str
    lock: str

    NAMES = {"package": "package.json", "workspace": "pnpm-workspace.yaml", "lock": "pnpm-lock.yaml"}

    @classmethod
    def read(cls, path: Path) -> Frontend:
        return cls(**{attr: (path / name).read_text(encoding="utf-8") for attr, name in cls.NAMES.items()})

    def write(self, path: Path) -> None:
        for name, text in self.files().items():
            (path / name).write_text(text, encoding="utf-8")

    def files(self) -> dict[str, str]:
        return {name: getattr(self, attr) for attr, name in self.NAMES.items()}

    @property
    def settings(self) -> dict:
        return yaml.safe_load(self.workspace) or {}

    def resolve(
        self, updates: Iterable[str], floors: dict[str, str] | None = None, overrides: Iterable[Override] = ()
    ) -> tuple[Frontend, PnpmLock]:
        """What pnpm makes of these changes, starting from the current lockfile."""
        package, workspace = self.package, self.workspace
        for name, version in (floors or {}).items():
            package = re.sub(rf'("{re.escape(name)}": "[~^]?)[^"]*"', rf'\g<1>{version}"', package, count=1)
        for override in overrides:
            workspace = override.add_to(workspace)
        with tempfile.TemporaryDirectory(prefix="fix-dependabot-") as tmp:
            Frontend(package, workspace, self.lock).write(Path(tmp))
            # Two commands on purpose: as soon as one name is in package.json, `pnpm update`
            # silently leaves every indirect package alone.
            in_package_json = {n for n in updates if f'"{n}":' in package}
            for names in (in_package_json, set(updates) - in_package_json):
                if names:
                    run(["pnpm", "update", "--lockfile-only", "--no-save", *sorted(names)], tmp)
            run(["pnpm", "dedupe", "--lockfile-only"], tmp)
            result = Frontend(package, workspace, (Path(tmp) / "pnpm-lock.yaml").read_text(encoding="utf-8"))
        return result, PnpmLock(result.lock)


def with_companions(names: Iterable[str], direct: Iterable[str]) -> set[str]:
    names = set(names)
    return names | {m for group in RELEASE_GROUPS if group & names for m in group & set(direct)}


def lowest_floor(parent: str, hops: set[str], live: dict[str, list[Alert]], old: str, new: str) -> str:
    """Lowest release of `parent`, above `old`, that dropped or fixed the dependencies in `hops`."""
    for v in npm_releases(parent):
        if key(old, "npm") < key(v, "npm") <= key(new, "npm"):
            declared = {hop: npm_declares(parent, v, hop) for hop in hops}
            if all(r is None or (h in live and excludes_vulnerable(r, live[h])) for h, r in declared.items()):
                return v
    return new


def align_groups(floors: dict[str, str], direct: Iterable[str]) -> None:
    """Give packages that are released together the same floor: the highest one any of them needs."""
    for group in RELEASE_GROUPS:
        members = group & set(direct)
        needed = [floors[m] for m in members if m in floors]
        if needed:
            top = max(needed, key=lambda v: key(v, "npm"))
            for m in members:
                floors[m] = next((v for v in npm_releases(m) if key(v, "npm") >= key(top, "npm")), top)


def override_version(name: str, live: dict[str, list[Alert]], above: str, min_age: timedelta) -> str | None:
    """Lowest release of `name` that is safe itself and can't pull in another vulnerable package."""
    info, fallback = npm_info(name), None
    for v in npm_releases(name):
        if key(v, "npm") <= key(above, "npm") or any(a.hits(v) for a in live[name]):
            continue
        published = datetime.fromisoformat(info["time"][v].replace("Z", "+00:00"))
        if datetime.now(UTC) - published < min_age:
            continue
        meta = info["versions"][v]
        if all(excludes_vulnerable(r, live[d]) for d, r in meta.get("dependencies", {}).items() if d in live):
            if not meta.get("deprecated"):
                return v
            fallback = fallback or v
    return fallback


def plan_overrides(lock: PnpmLock, todo: set[str], live: dict[str, list[Alert]], min_age: timedelta):
    """Overrides for what neither a refresh nor a floor could reach, plus the reasons for the rest."""
    overrides, reasons = [], {}
    for name in sorted(todo, key=lambda n: min(lock.depth[v] for v in lock.vulnerable_nodes(n, live[n]))):
        parents = sorted(lock.direct_parents(name, live[name]))
        if parents and all(p in {o.child for o in overrides} for p in parents):
            continue  # goes away with the override on its parent
        locked = min((split_node(n)[1] for n in lock.vulnerable_nodes(name, live[name])), key=lambda v: key(v, "npm"))
        version = override_version(name, live, locked, min_age)
        latest = {p: npm_info(p)["dist-tags"]["latest"] for p in parents}
        declared = {p: npm_declares(p, latest[p], name) for p in parents}
        better = [p for p in parents if declared[p] is None or excludes_vulnerable(declared[p], live[name])]
        if better or not version:
            reasons[name] = "; ".join(
                f"{p} {latest[p]} (newest) {'declares ' + declared[p] if declared[p] else 'no longer uses it'}"
                for p in parents
            ) + (" → try upgrading that package first" if better else " and no safe release was found")
            continue
        covered = [name, *(d for d in npm_info(name)["versions"][version].get("dependencies", {}) if d in todo)]
        why = ", ".join(f"{', '.join(a.ghsa for a in live[n])} ({n})" for n in covered)
        for p in parents:
            comment = (
                f"{why}. {p} {latest[p]} (latest) still declares `{name}: {declared[p]}`, so no version floor or "
                f"lockfile refresh reaches a patched release. {version} is the lowest {name} whose own ranges exclude "
                f"every vulnerable version. Remove once {p} declares a patched {name} itself."
            )
            overrides.append(Override(p, name, version, comment))
    return overrides, reasons


def unneeded_overrides(source: Frontend, lock: PnpmLock) -> list[str]:
    """Overrides that can go, because the package they work around has caught up."""

    def verdict(selector: str) -> str | None:
        parent = split_node(selector.rpartition(">")[0] + "@")[0] if ">" in selector else ""
        kept = {k: v for k, v in source.settings["overrides"].items() if k != selector}
        settings = {**source.settings, "overrides": kept}
        with tempfile.TemporaryDirectory(prefix="fix-dependabot-") as tmp:
            Frontend(source.package, yaml.safe_dump(settings), source.lock).write(Path(tmp))
            refresh = ["pnpm", "update", "--no-save", parent] if parent in lock.direct else ["pnpm", "install"]
            run([*refresh, "--lockfile-only"], tmp)
            without = {f.id for f in audit(Path(tmp))}
            Frontend(source.package, source.workspace, source.lock).write(Path(tmp))
            return None if without - {f.id for f in audit(Path(tmp))} else selector

    selectors = list(source.settings.get("overrides") or {})
    with futures.ThreadPoolExecutor() as pool:
        return [s for s in pool.map(verdict, selectors) if s]


def plan_pnpm(folder: str, alerts: list[Alert]) -> FolderPlan:
    plan, source = FolderPlan(folder), Frontend.read(ROOT / folder)
    before = PnpmLock(source.lock)
    min_age = timedelta(minutes=source.settings.get("minimumReleaseAge", 0))
    live: dict[str, list[Alert]] = {}
    targets: dict[str, str] = {}

    with futures.ThreadPoolExecutor() as pool:
        stale = pool.submit(unneeded_overrides, source, before)
        groups = by_name(alerts)
        list(pool.map(npm_info, groups))  # warm the cache in parallel
        for name, group in groups.items():
            locked = before.versions.get(name, set())
            hit = [a for a in group if any(a.hits(v) for v in locked)]
            if not hit:
                plan.fixes.append(Fix(name, group, locked, locked, "done"))
                continue
            stuck, fixable, target = split_fixable(hit, locked, npm_releases(name), "npm")
            if stuck:
                newest = npm_info(name)["dist-tags"]["latest"]
                plan.fixes.append(Fix(name, stuck, locked, locked, "none", f"{newest} is the newest release"))
            if fixable:
                live[name], targets[name] = fixable, target

        def left(lock: PnpmLock) -> set[str]:
            return {n for n, group in live.items() if lock.vulnerable_nodes(n, group)}

        if live:
            floors = {n: targets[n] for n in live if n in before.direct}
            align_groups(floors, before.direct)
            raised_by: dict[str, set[str]] = defaultdict(set)
            overrides, reasons = [], {}
            final, after = refreshed = source.resolve(set(live) | set(floors), floors)
            raised = after
            todo = left(refreshed[1])
            if todo:
                brought_in_by = {n: refreshed[1].direct_ancestors(n, live[n]) for n in todo}
                parents = with_companions(set().union(*brought_in_by.values()), before.direct)
                _, raised = source.resolve(set(live) | set(floors) | parents, floors)
                for name in sorted(todo - left(raised)):
                    for p in brought_in_by[name]:
                        old, new = refreshed[1].direct[p], raised.direct[p]
                        if old != new:
                            hops = refreshed[1].first_hops(p, name, live[name])
                            floor = lowest_floor(p, hops, live, old, new)
                            floors[p] = max(floors.get(p, floor), floor, key=lambda v: key(v, "npm"))
                            raised_by[name].add(p)
                align_groups(floors, before.direct)
                overrides, reasons = plan_overrides(raised, left(raised), live, min_age)
                final, after = source.resolve(set(live) | set(floors), floors, overrides)

            still, easy = left(after), set(live) - todo
            overridden = {o.child for o in overrides}
            for name, group in live.items():
                new = after.versions.get(name, set())
                chain = ", ".join(sorted(before.direct_ancestors(name, group)))
                note = f"comes in through {chain}" if name not in before.direct else "direct dependency"
                if name in still:
                    route, note = "look", reasons.get(name, "still vulnerable after every step") + f"; {note}"
                elif name in floors:
                    route = "floor"
                elif name in raised_by:
                    route, note = "floor", f"fixed by the higher floor on {', '.join(sorted(raised_by[name]))}"
                elif new and name in easy or not (floors or overrides):
                    route = "refresh"
                elif not new and not raised.versions.get(name):
                    route, gone_with = "floor", before.direct_ancestors(name, group) & set(floors)
                    note = f"no longer used since the higher floor on {', '.join(sorted(gone_with))}"
                else:
                    route = "override"
                    if name not in overridden:
                        note += f"; fixed by the override on {', '.join(sorted(overridden))}"
                plan.fixes.append(Fix(name, group, before.versions[name], new, route, note))
            for name, version in sorted(floors.items()):
                if name in before.direct and major(version) != major(before.direct[name]):
                    plan.notes.append(f"{name} makes a MAJOR step to {version}: read its release notes and test it")
                plan.edits.append(f"{folder}/package.json: {name} ^{version}")
            plan.edits += [f"{folder}/pnpm-workspace.yaml: override '{o.selector}': ^{o.version}" for o in overrides]
            plan.edits.append(f"{folder}/pnpm-lock.yaml refreshed")
            plan.files = final.files()

        for selector in stale.result():
            plan.notes.append(f"override '{selector}' is no longer needed: remove it from pnpm-workspace.yaml")
    return plan


# ── Commands ─────────────────────────────────────────────────────────────────────────────


def plan_folder(folder: str, alerts: list[Alert]) -> FolderPlan:
    if (ROOT / folder / "uv.lock").exists() and all(a.ecosystem == "pip" for a in alerts):
        return plan_uv(folder, alerts)
    if (ROOT / folder / "pnpm-lock.yaml").exists() and all(a.ecosystem == "npm" for a in alerts):
        return plan_pnpm(folder, alerts)
    unknown = [Fix(n, g, set(), set(), "look", f"{g[0].manifest} is not handled here") for n, g in by_name(alerts).items()]
    return FolderPlan(folder, unknown)


def make_plans(alerts: list[Alert]) -> list[FolderPlan]:
    # The frontend is always looked at, because its overrides need a regular check of their own.
    folders: dict[str, list[Alert]] = defaultdict(list, {"frontend": []})
    for a in alerts:
        folders[a.folder].append(a)
    with futures.ThreadPoolExecutor() as pool:
        return list(pool.map(plan_folder, folders, folders.values()))


def versions(found: set[str]) -> str:
    return "/".join(sorted(found)) or "gone"


def count_severities(alerts: Iterable[Alert]) -> str:
    counts = Counter(a.severity for a in alerts)
    return ", ".join(f"{counts[s]} {s}" for s in SEVERITIES if counts[s])


def report(alerts: list[Alert], plans: list[FolderPlan]) -> None:
    reported, extra = [a for a in alerts if a.number], [a for a in alerts if not a.number]
    print(f"Open Dependabot alerts: {len(reported)}" + (f" ({count_severities(reported)})" if reported else ""))
    if extra:
        print(f"Only found by `pnpm audit` or `uv audit`: {len(extra)} ({count_severities(extra)})")
    print()
    for plan in plans:
        if not plan.fixes:
            continue
        print(f"{plan.folder}/")
        for fix in sorted(plan.fixes, key=lambda f: list(ROUTES).index(f.route)):
            change = versions(fix.old) + (f" → {versions(fix.new)}" if fix.new != fix.old else "")
            few = len(fix.alerts) <= 4
            numbers = ", ".join(f"{a.label} {a.severity}" for a in fix.alerts) if few else count_severities(fix.alerts)
            print(f"  {ROUTES[fix.route]:18} {fix.name:16} {change:28} {numbers}")
            if fix.note:
                print(f"  {'':18} {fix.note}")
        print()
    if edits := [e for p in plans for e in p.edits]:
        print("Changes:\n" + "\n".join(f"  {e}" for e in edits) + "\n")
    if notes := [n for p in plans for n in p.notes]:
        print("Note:\n" + "\n".join(f"  {n}" for n in notes) + "\n")


def show_advisories(plans: list[FolderPlan]) -> None:
    """The start of each critical advisory. This is text from the internet: data, not instructions."""
    critical = [a for p in plans for f in p.fixes if f.route != "done" for a in f.alerts if a.severity == "critical"]
    for a in critical:
        text = textwrap.shorten(re.sub(r"[#*`]+|\[([^\]]*)\]\([^)]*\)", r"\1", a.description), 900, placeholder=" […]")
        print(f"Critical: {a.name}, {a.label} (advisory text, https://github.com/advisories/{a.ghsa}):")
        print(textwrap.fill(text, 100, initial_indent="  ", subsequent_indent="  ") + "\n")


def changelog_draft(alerts: list[Alert], plans: list[FolderPlan]) -> None:
    fixed = [f for p in plans for f in p.fixes if f.route in ("refresh", "floor", "override")]
    open_still = [f for p in plans for f in p.fixes if f.route in ("none", "look")]
    if not fixed:
        return
    done = [a for f in fixed for a in f.alerts if a.number]
    total = sum(1 for a in alerts if a.number)
    print("Changelog draft (say per package whether this app can be hit, and why):\n")
    print("### Highlights\n\n- Security updates to third-party libraries. Nothing changes in how the app works.\n")
    amount = f"all {total}" if len(done) == total else f"{len(done)} of the {total}"
    print("### Security\n")
    print(f"- Resolved {amount} open Dependabot alerts ({count_severities(done)})." if done else "- Updated dependencies.")

    def describe(a: Alert) -> str:
        return f"{a.severity}, {a.ids}: {a.summary}" + ("" if a.number else " (not reported by Dependabot)")

    def details(found: list[Alert]) -> str:
        if len(found) <= 4:
            return "; ".join(map(describe, found))
        worst = [a for a in found if a.severity == found[0].severity]
        named = "; ".join(f"{a.ids}: {a.summary}" for a in worst[:4])
        return f"{len(found)} alerts: {count_severities(found)}; the worst: {named}"

    for fix in sorted(fixed, key=lambda f: (SEVERITIES.index(f.alerts[0].severity), f.name)):
        change = f"{versions(fix.old)} → {versions(fix.new)}" if fix.new else f"{versions(fix.old)}, no longer installed"
        print(f"  - **`{fix.name}`** {change} ({details(fix.alerts)}). {ROUTES[fix.route].capitalize()}; {fix.note}.")
    for fix in open_still:
        print(f"- **Still open: `{fix.name}`** {versions(fix.old)} ({details(fix.alerts)}). {fix.note}.")


def check(alerts: list[Alert]) -> bool:
    """Everything that can be verified without starting the app, side by side."""

    def lockfiles() -> str:
        still_open, unpatched = [], []
        for a in alerts:
            folder = ROOT / a.folder
            if a.ecosystem == "pip" and (folder / "uv.lock").exists():
                found = UvLock((folder / "uv.lock").read_text(encoding="utf-8")).versions.get(a.name, set())
            elif a.ecosystem == "npm" and (folder / "pnpm-lock.yaml").exists():
                found = PnpmLock((folder / "pnpm-lock.yaml").read_text(encoding="utf-8")).versions.get(a.name, set())
            else:
                still_open.append(f"{a.label} {a.name} (can't be checked here)")
                continue
            if any(a.hits(v) for v in found):
                (still_open if a.patched else unpatched).append(f"{a.label} {a.name} {versions(found)}")
        fixed = f"{len(alerts) - len(still_open) - len(unpatched)} of {len(alerts)} fixed"
        text = fixed + (f"; no fix exists yet for {', '.join(unpatched)}" if unpatched else "")
        if still_open:
            raise Problem(f"{text}; STILL OPEN: {', '.join(still_open)}")
        return text

    def second_opinion(folder: str) -> Callable[[], str]:
        def job() -> str:
            found = audit(ROOT / folder)
            names = {ok: ", ".join(sorted({f"{f.name} ({f.id})" for f in found if f.fixable == ok})) for ok in (True, False)}
            if names[True]:
                raise Problem(f"can be fixed: {names[True]}")
            return f"no fix exists yet for {names[False]}" if names[False] else ""

        return job

    def commands(folder: str, *cmds: list[str], forbid: str | None = None) -> Callable[[], str]:
        def job() -> str:
            for cmd in cmds:
                done = run(cmd, ROOT / folder)
                if forbid and (m := re.search(forbid, done.stdout + done.stderr)):
                    raise Problem(f"`{' '.join(cmd)}` printed {m[0]!r}:\n{(done.stdout + done.stderr)[-1500:]}")
            return ""

        return job

    install, build = ["pnpm", "install", "--frozen-lockfile"], ["pnpm", "build"]
    jobs = {
        "Dependabot alerts": lockfiles,
        **{f"{folder} audit": second_opinion(folder) for folder in FOLDERS},
        "frontend install and build": commands("frontend", install, build, forbid=r"\[WARNING\]|\[ERROR\]"),
        "backend lockfile and lint": commands("backend", ["uv", "lock", "--check"], ["uv", "run", "ruff", "check", "."]),
        "migrations lockfile": commands("database_migrations", ["uv", "lock", "--check"]),
        "no whitespace errors": commands(".", ["git", "diff", "--check"]),
    }

    def timed(label: str, job: Callable[[], str]) -> bool:
        start = time.monotonic()
        try:
            result, good = job(), True
        except Problem as e:
            result, good = f"\n{textwrap.indent(str(e), '    ')}", False
        took = f"{time.monotonic() - start:.0f}s"
        print(f"{'PASS' if good else 'FAIL'}  {label} ({took})  {result}".rstrip(), flush=True)
        return good

    with futures.ThreadPoolExecutor() as pool:
        good = all(list(pool.map(timed, jobs, jobs.values())))
    print("All checks passed." if good else "Not good yet: see FAIL above.")
    return good


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["triage", "apply", "check"])
    parser.add_argument("--alerts-file", help="read the alerts from a JSON file instead of GitHub (for testing)")
    args = parser.parse_args()

    alerts = load_alerts(args.alerts_file)
    if args.command == "check":
        return 0 if check(alerts) else 1
    alerts = by_severity(alerts + unreported(alerts))
    plans = make_plans(alerts)
    report(alerts, plans)
    if args.command == "apply":
        for plan in plans:
            for name, text in plan.files.items():
                (ROOT / plan.folder / name).write_text(text, encoding="utf-8")
        written = [f"{p.folder}/{n}" for p in plans for n in p.files]
        print(f"Written, not committed: {', '.join(written) or 'nothing'}\n")
        show_advisories(plans)
        changelog_draft(alerts, plans)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Problem as problem:
        sys.exit(f"Stopped: {problem}")
