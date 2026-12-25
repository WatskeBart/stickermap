#!/usr/bin/env python3
"""Carry out one step of a release and check that it worked.

    python3 .claude/skills/fix-dependabot/scripts/release.py <step> [version]

The steps, in order. Each is a separate action that the project owner allows or not:

    commit   commit the release files on develop
    develop  push develop and wait for its image builds
    main     merge develop into main, push main and wait for its image builds
    tag      tag main, push the tag and wait for the images, the Helm chart and the draft release
    publish  compare the draft with CHANGELOG.md, check the images and chart, publish the release

`status` shows how far a release is and changes nothing. A step that is already done is
recognised, so after a failure the same step can simply be run again. Without a version,
`commit` and `develop` handle a fix that isn't released yet.

Run this with `python3`, not with `uv run`: the project settings let `uv run` through without
asking, and commits and pushes have to ask. Only the standard library is used for that reason.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
FILES = [
    "CHANGELOG.md",
    "backend/Dockerfile",
    "backend/main.py",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "database_migrations/Dockerfile",
    "database_migrations/pyproject.toml",
    "database_migrations/uv.lock",
    "frontend/Dockerfile",
    "frontend/package.json",
    "frontend/pnpm-lock.yaml",
    "frontend/pnpm-workspace.yaml",
    "frontend/src/app/core/models/changelog.model.ts",
    "helm/stickermap/Chart.yaml",
]
IMAGES = ["frontend", "backend", "database_migrations"]
MESSAGE = re.compile(r"(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)!?: [^A-Z\s].*[^.\s]")
NO_REPLY = "@users.noreply.github.com"
POLL_SECONDS = 10
CI_TIMEOUT_SECONDS = 30 * 60


class Stop(Exception):
    """A reason not to continue, worded for whoever reads the output."""


def run(*cmd: str, cwd: Path = ROOT) -> str:
    done = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if done.returncode:
        shown = " ".join(c for c in cmd if not c.startswith("user.email="))
        raise Stop(f"`{shown}` failed:\n{(done.stderr or done.stdout).strip()[-2000:]}")
    return done.stdout.strip()


def git(*args: str, cwd: Path = ROOT) -> str:
    return run("git", *args, cwd=cwd)


def is_ancestor(older: str, newer: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=ROOT).returncode == 0


def push(refspec: str, cwd: Path = ROOT) -> None:
    """Push with the login of the `gh` command, for this one command only. Never forces."""
    login = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    git(*login, "push", "origin", refspec, cwd=cwd)


def author() -> list[str]:
    """Keep a private address out of the public history; GitHub refuses pushes that contain one."""
    if git("config", "user.email").endswith(NO_REPLY):
        return []
    print("Using your GitHub no-reply address for this commit; your git settings stay as they are.")
    user = json.loads(run("gh", "api", "user"))
    return ["-c", f"user.email={user['id']}+{user['login']}{NO_REPLY}"]


# ── Checks ───────────────────────────────────────────────────────────────────────────────


def version_problems(version: str, read) -> list[str]:
    """What still doesn't say `version`; `read` returns the text of a file."""
    wanted = {
        "frontend/package.json": f'"version": "{version}"',
        "helm/stickermap/Chart.yaml": f'appVersion: "{version}"',
        "backend/main.py": f'version="{version}"',
        "frontend/src/app/core/models/changelog.model.ts": f"version: '{version}'",
    }
    for folder in ("backend", "database_migrations"):
        wanted[f"{folder}/pyproject.toml"] = f'\nversion = "{version}"'
        wanted[f"{folder}/uv.lock"] = f'\nversion = "{version}"\nsource = {{ virtual = "." }}'
    problems = [path for path, text in wanted.items() if text not in read(path)]
    section = re.search(rf"^## \[{re.escape(version)}\].*?(?=^## \[|\Z)", read("CHANGELOG.md"), re.M | re.S)
    if not section or not re.search(r"^### Highlights\s+- ", section[0], re.M):
        problems.append("CHANGELOG.md (needs a section for this version with Highlights)")
    return problems


def require_version(version: str, ref: str | None = None) -> None:
    def read(path: str) -> str:
        return git("show", f"{ref}:{path}") if ref else (ROOT / path).read_text(encoding="utf-8")

    if problems := version_problems(version, read):
        raise Stop(
            f"{ref or 'The working folder'} is not ready to be {version}. Look at: {', '.join(problems)}.\n"
            f"Run general/scripts/bump-version.py {version}, then `uv lock` in backend and database_migrations."
        )


def remote_tag(version: str) -> str | None:
    found = git("ls-remote", "origin", f"refs/tags/{version}")
    return found.split()[0] if found else None


def ci_runs(ref: str, sha: str) -> list[dict]:
    fields = "name,headBranch,event,status,conclusion,url"
    found = json.loads(run("gh", "run", "list", "--commit", sha, "--limit", "50", "--json", fields))
    # The same commit can carry runs of another branch or tag, and runs GitHub starts by itself.
    return [r for r in found if r["headBranch"] == ref and r["event"] == "push"]


def require_ci(ref: str, sha: str) -> None:
    runs = ci_runs(ref, sha)
    if not runs:
        raise Stop(f"No workflow has run for {ref} at {sha[:7]} yet.")
    if bad := [r for r in runs if r["conclusion"] != "success"]:
        listed = "\n".join(f"  {r['name']}: {r['conclusion'] or r['status']}  {r['url']}" for r in bad)
        verdict = "have not all succeeded" if all(r["conclusion"] for r in bad) else "are not finished"
        raise Stop(f"The workflows for {ref} at {sha[:7]} {verdict}:\n{listed}")
    print(f"Workflows for {ref} at {sha[:7]} succeeded: {', '.join(sorted(r['name'] for r in runs))}")


def wait_for_ci(ref: str, sha: str) -> None:
    print(f"Waiting for the workflows of {ref} at {sha[:7]} ...", flush=True)
    deadline, seen = time.monotonic() + CI_TIMEOUT_SECONDS, -1
    while time.monotonic() < deadline:
        runs = ci_runs(ref, sha)
        # One push starts several workflows, and they don't all appear at the same moment.
        if runs and len(runs) == seen and all(r["status"] == "completed" for r in runs):
            return require_ci(ref, sha)
        seen = len(runs)
        time.sleep(POLL_SECONDS)
    raise Stop(f"The workflows of {ref} were not finished after {CI_TIMEOUT_SECONDS // 60} minutes.")


# ── Steps ────────────────────────────────────────────────────────────────────────────────


def commit(version: str | None, message: str | None, also: list[str]) -> None:
    default = f"chore: release {version} with security dependency updates"
    message = message or (default if version else "fix: update dependencies with known vulnerabilities")
    if not MESSAGE.fullmatch(message):
        raise Stop(f"Not a commit message in this project's style (`type: description`, no scope): {message}")
    if (branch := git("branch", "--show-current")) != "develop":
        raise Stop(f"You are on branch {branch or '(none)'}, and releases are committed on develop.")
    git("fetch", "origin")
    if not is_ancestor("origin/develop", "develop"):
        raise Stop("GitHub has commits on develop that are not here yet. Pull them first.")
    if version:
        require_version(version)
        if remote_tag(version):
            raise Stop(f"Version {version} already has a tag on GitHub.")

    files = set(FILES) | set(also)
    if foreign := set(git("diff", "--cached", "--name-only").splitlines()) - files:
        raise Stop(f"Other work is already staged and would end up in this commit: {', '.join(sorted(foreign))}")
    changed = set(git("diff", "HEAD", "--name-only").splitlines())
    changed |= set(git("ls-files", "--others", "--exclude-standard").splitlines())
    if not changed & files:
        raise Stop("There is nothing to commit.")
    if others := sorted(changed - files):
        print(f"Left out, because these are not release files: {', '.join(others)}")
    options = author()
    git("add", "--", *sorted(changed & files))
    git(*options, "commit", "-m", message)
    print(git("show", "--stat", "--format=Committed %h %s", "HEAD"))


def develop(version: str | None, earlier: bool) -> None:
    git("fetch", "origin")
    if version:
        require_version(version, "develop")
    if not is_ancestor("origin/develop", "develop"):
        raise Stop("GitHub has commits on develop that are not here yet. Pull them first.")
    commits = git("log", "--format=%h %s", "origin/develop..develop").splitlines()
    if len(commits) > 1 and not earlier:
        raise Stop(
            "This would publish more than the last commit:\n  " + "\n  ".join(commits) + "\n"
            "If the owner agrees to push all of these, add --include-earlier-commits."
        )
    if commits:
        push("refs/heads/develop:refs/heads/develop")
        print("Pushed to develop:\n  " + "\n  ".join(commits))
    else:
        print("develop is already on GitHub.")
    wait_for_ci("develop", git("rev-parse", "develop"))


def main_branch(version: str) -> None:
    git("fetch", "origin")
    released = git("rev-parse", "origin/develop")
    require_version(version, "origin/develop")
    if git("rev-parse", "develop") != released:
        raise Stop("develop here and develop on GitHub differ. Finish the step `develop` first.")
    require_ci("develop", released)
    if is_ancestor(released, "origin/main"):
        print("develop is already merged into main.")
    else:
        # A separate folder, so that the files the owner has open don't change underneath them.
        with tempfile.TemporaryDirectory(prefix="stickermap-merge-") as tmp:
            tree = Path(tmp) / "main"
            git("worktree", "add", "--detach", str(tree), "origin/main")
            try:
                git(*author(), "merge", "--no-ff", released, "-m", "Merge branch 'develop'", cwd=tree)
                if different := git("diff", "--name-only", released, "HEAD", cwd=tree):
                    raise Stop(
                        "main contains changes that develop doesn't have, so this mix was never tested: "
                        f"{', '.join(different.splitlines())}. Nothing was pushed."
                    )
                push("HEAD:refs/heads/main", cwd=tree)
            finally:
                git("worktree", "remove", "--force", str(tree))
        print("Merged develop into main and pushed it.")
        git("fetch", "origin")
    # Bring a local main along, but only if that is a plain fast-forward.
    subprocess.run(["git", "fetch", "origin", "main:main"], cwd=ROOT, capture_output=True)
    wait_for_ci("main", git("rev-parse", "origin/main"))


def tag(version: str) -> None:
    git("fetch", "origin")
    target = git("rev-parse", "origin/main")
    existing = remote_tag(version)
    if existing and existing != target:
        raise Stop(f"Tag {version} already exists on GitHub at {existing[:7]}, not at main ({target[:7]}).")
    if existing:
        print(f"Tag {version} is already on GitHub.")
    else:
        require_version(version, "origin/main")
        require_ci("main", target)
        if git("tag", "--list", version):
            if (local := git("rev-parse", f"{version}^{{commit}}")) != target:
                raise Stop(f"Tag {version} already exists here at {local[:7]}, not at main ({target[:7]}).")
        else:
            git("tag", version, target)
        push(f"refs/tags/{version}")
        print(f"Tagged {target[:7]} as {version} and pushed the tag.")
    wait_for_ci(version, target)
    draft = release(version)
    print(f"{'Draft release' if draft['isDraft'] else 'Release'}: {draft['url']}")


def release(version: str) -> dict:
    return json.loads(run("gh", "release", "view", version, "--json", "isDraft,body,url"))


def fetch(url: str, headers: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=30) as answer:
        return answer.read().decode(), {k.lower(): v for k, v in answer.headers.items()}


def digest(image: str, label: str) -> str | None:
    """The published image behind a label, asked for the way any visitor would; None if absent."""
    kinds = ["oci.image.index.v1", "oci.image.manifest.v1"]
    accept = [f"application/vnd.{k}+json" for k in kinds]
    accept += [f"application/vnd.docker.distribution.manifest.{k}+json" for k in ("list.v2", "v2")]
    try:
        login = json.loads(fetch(f"https://ghcr.io/token?scope=repository:{image}:pull")[0])["token"]
        headers = {"Authorization": f"Bearer {login}", "Accept": ", ".join(accept)}
        return fetch(f"https://ghcr.io/v2/{image}/manifests/{label}", headers)[1].get("docker-content-digest")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403, 404):
            return None
        raise


def require_artifacts(version: str) -> None:
    owner, name = json.loads(run("gh", "repo", "view", "--json", "nameWithOwner"))["nameWithOwner"].lower().split("/")
    problems = []
    for image in IMAGES:
        published = digest(f"{owner}/{name}/stickermap-{image}", version)
        if not published:
            problems.append(f"image stickermap-{image}:{version} can't be downloaded")
        elif published != digest(f"{owner}/{name}/stickermap-{image}", "latest"):
            problems.append(f"image stickermap-{image}:latest is not {version}")
    if not digest(f"{owner}/{name}/stickermap-helm/stickermap", version):
        problems.append("the Helm chart is missing from the image registry")
    index, _ = fetch(f"https://{owner}.github.io/{name}/index.yaml")
    if not re.search(rf"^\s+version: [\"']?{re.escape(version)}[\"']?$", index, re.M):
        problems.append("the Helm chart is missing from the website (it can lag a few minutes behind)")
    if problems:
        raise Stop("Not published, because " + "; ".join(problems) + ".")
    print(f"The {len(IMAGES)} images and the Helm chart of {version} can be downloaded.")


def publish(version: str, as_is: bool) -> None:
    draft = release(version)
    if draft["isDraft"]:
        notes = run(sys.executable, "general/scripts/bump-version.py", version, "--release-notes")
        ours, theirs = notes.split("\n"), draft["body"].replace("\r\n", "\n").strip().split("\n")
        if ours != theirs and not as_is:
            changes = "\n".join(difflib.unified_diff(ours, theirs, "CHANGELOG.md", "draft", lineterm="", n=0))
            raise Stop(f"The draft differs from CHANGELOG.md. To publish it as it is, add --as-is.\n{changes[:3000]}")
        require_artifacts(version)
        run("gh", "release", "edit", version, "--draft=false")
    else:
        print("The release was already published.")
    newest = json.loads(run("gh", "api", "repos/{owner}/{repo}/releases/latest"))["tag_name"]
    print(f"Published: {release(version)['url']}")
    print(f"GitHub shows {newest} as the latest release{'.' if newest == version else f', not {version}!'}")


def status(version: str) -> None:
    git("fetch", "origin")

    def line(step: str, check) -> None:
        try:
            print(f"{step:<9}{check()}")
        except Stop as reason:
            print(f"{step:<9}not yet: {str(reason).splitlines()[0]}")

    def committed() -> str:
        require_version(version, "develop")
        return "done"

    def on_branch(branch: str) -> str:
        require_version(version, f"origin/{branch}")
        results = [r["conclusion"] or r["status"] for r in ci_runs(branch, git("rev-parse", f"origin/{branch}"))]
        return f"on GitHub, workflows: {', '.join(results) or 'none'}"

    def tagged() -> str:
        if not (sha := remote_tag(version)):
            raise Stop("no tag on GitHub")
        return f"at {sha[:7]}, workflows: {', '.join(r['conclusion'] or r['status'] for r in ci_runs(version, sha))}"

    line("commit", committed)
    line("develop", lambda: on_branch("develop"))
    line("main", lambda: on_branch("main"))
    line("tag", tagged)
    line("publish", lambda: "draft is waiting" if (r := release(version))["isDraft"] else f"done, {r['url']}")
    if waiting := git("log", "--format=%h %s", "origin/develop..develop"):
        print("Commits on develop that are not on GitHub yet:\n  " + waiting.replace("\n", "\n  "))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=["status", "commit", "develop", "main", "tag", "publish"])
    parser.add_argument("version", nargs="?", help="X.Y.Z; may be left out for commit and develop")
    parser.add_argument("--message", help="commit: another message than the default")
    parser.add_argument("--also", nargs="+", default=[], metavar="FILE", help="commit: more files to include")
    parser.add_argument("--include-earlier-commits", action="store_true", help="develop: push older commits too")
    parser.add_argument("--as-is", action="store_true", help="publish: accept a draft that was edited on GitHub")
    args = parser.parse_args()
    if args.version and not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        parser.error(f"{args.version} is not a version like 1.25.1")
    if not args.version and args.step not in ("commit", "develop"):
        parser.error(f"{args.step} needs a version")
    try:
        match args.step:
            case "status":
                status(args.version)
            case "commit":
                commit(args.version, args.message, args.also)
            case "develop":
                develop(args.version, args.include_earlier_commits)
            case "main":
                main_branch(args.version)
            case "tag":
                tag(args.version)
            case "publish":
                publish(args.version, args.as_is)
    except Stop as reason:
        print(f"STOPPED: {reason}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
