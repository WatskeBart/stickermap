#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright>=1.50", "requests>=2.32"]
#
# [tool.uv]
# exclude-newer = "2026-12-18T00:00:00Z"
# ///
"""Build the real images, run the whole app in an isolated stack and click through it.

    uv run .claude/skills/fix-dependabot/scripts/smoke.py [--keep]

The stack has its own project name, containers and volumes, so the data of the normal
development stack is never touched, and everything it creates is removed afterwards.
`--keep` leaves it running to look around; the next run cleans it up.

The first run downloads a headless browser (about 100 MB) to Playwright's own cache.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as futures
import json
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
import urllib3
from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[4]
IMAGES = ROOT / "general" / "test_images"
VERSION = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))["version"]

PROJECT = "stickermap-smoke"
SERVICES = ["postgis", "keycloak", "migrations", "backend", "frontend"]
BUILDS = {"migrations": "database_migrations", "backend": "backend", "frontend": "frontend"}
PORTS = [5432, 5555, 8080, 8181, 8282]  # Keycloak only accepts redirects to 8282, so these are fixed

BASE = "https://localhost:8282"
API = f"{BASE}/api/v1"
USER, PASSWORD = "smoke", secrets.token_urlsafe(16)

# The map only has to prove that it asks for tiles and draws them, not that a tile server is up.
TILE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
# Printed by angular-auth-oidc-client for every visitor who isn't signed in; harmless.
KNOWN_NOISE = "token '' is not valid"

urllib3.disable_warnings()  # the stack uses Caddy's self-signed certificate
failures: list[str] = []


def check(name: str, passed: bool, detail: object = "") -> None:
    if not passed:
        failures.append(name)
    print(f"{'PASS' if passed else 'FAIL'}  {name}{f'  ({detail})' if detail != '' else ''}", flush=True)


def run(cmd: list[str], ok: bool = True) -> str:
    done = subprocess.run([str(c) for c in cmd], cwd=ROOT, text=True, capture_output=True)
    if ok and done.returncode:
        raise SystemExit(f"Stopped: `{' '.join(map(str, cmd))}` failed:\n{(done.stderr or done.stdout)[-3000:]}")
    return done.stdout + done.stderr


class Stack:
    def __init__(self, folder: Path) -> None:
        self.engine = next((e for e in ("podman", "docker") if shutil.which(e)), None)
        if not self.engine:
            raise SystemExit("Stopped: neither podman nor docker is installed.")
        # An empty env file keeps a personal .env (which may hold a real HQ location) out of the test.
        (folder / "empty.env").write_text("")
        services = {s: {"container_name": f"{PROJECT}-{s}"} for s in SERVICES}
        for service in BUILDS:
            services[service]["image"] = self.image(service)
        (folder / "override.yml").write_text(json.dumps({"services": services}))
        self.base = [self.engine, "compose", "-p", PROJECT, "-f", "compose.yml", "-f", folder / "override.yml"]
        self.base += ["--env-file", folder / "empty.env"]

    @staticmethod
    def image(service: str) -> str:
        return f"localhost/{PROJECT}-{service}:test"

    def build(self, service: str) -> None:
        # Without --layers=false podman keeps every intermediate layer as an untagged image.
        extra = ["--layers=false"] if self.engine == "podman" else []
        run([self.engine, "build", "-q", *extra, "-t", self.image(service), BUILDS[service]])

    def up(self, *services: str) -> None:
        run([*self.base, "up", "-d", "--no-build", *services])

    def remove(self) -> None:
        """Remove what this script made, by its own project name and nothing else."""
        run([*self.base, "down"], ok=False)
        run([self.engine, "rm", "-f", *(f"{PROJECT}-{s}" for s in SERVICES)], ok=False)
        volumes = [v for v in run([self.engine, "volume", "ls", "-q"]).split() if v.startswith(f"{PROJECT}_")]
        if volumes:
            run([self.engine, "volume", "rm", *volumes], ok=False)
        run([self.engine, "rmi", *(self.image(s) for s in BUILDS)], ok=False)

    def python(self, code: str) -> str:
        return run([self.engine, "exec", f"{PROJECT}-backend", "python", "-c", code], ok=False).strip()

    def logs(self) -> str:
        return run([self.engine, "logs", f"{PROJECT}-backend"], ok=False)


def check_ports() -> None:
    busy = []
    for port in PORTS:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                busy.append(port)
    if busy:
        raise SystemExit(
            f"Stopped: port {', '.join(map(str, busy))} is in use, probably by your own development stack. "
            "Stop that first (`podman compose down` keeps its data) and run this again."
        )


def wait_until_up() -> None:
    for _ in range(60):
        try:
            if all(requests.get(u, verify=False, timeout=3).ok for u in (f"{API}/", f"{BASE}/realms/stickermap", BASE)):
                return
        except requests.RequestException:
            pass
        time.sleep(1)
    raise SystemExit("Stopped: the stack did not answer within a minute.")


def token(realm: str, client: str, user: str, password: str) -> dict[str, str]:
    data = {"grant_type": "password", "client_id": client, "username": user, "password": password}
    answer = requests.post(f"{BASE}/realms/{realm}/protocol/openid-connect/token", data=data, verify=False, timeout=15)
    answer.raise_for_status()
    return {"Authorization": f"Bearer {answer.json()['access_token']}"}


def create_admin() -> None:
    user = {
        "username": USER, "email": "smoke@example.invalid", "firstName": "Smoke", "lastName": "Test",
        "enabled": True, "emailVerified": True, "groups": ["/stickermap/sm-admin"],
        "credentials": [{"type": "password", "value": PASSWORD, "temporary": False}],
    }  # fmt: skip
    admin, url = token("master", "admin-cli", "admin", "admin"), f"{BASE}/admin/realms/stickermap/users"
    requests.post(url, json=user, headers=admin, verify=False, timeout=15).raise_for_status()


# ── API ──────────────────────────────────────────────────────────────────────────────────


def call(method: str, path: str, auth: dict | None = None, **kwargs) -> requests.Response:
    return requests.request(method, f"{API}{path}", headers=auth, verify=False, timeout=30, **kwargs)


def api_reads(stack: Stack) -> None:
    """Checks that change nothing, so they can run next to the browser."""
    auth = token("stickermap", "stickermap-client", USER, PASSWORD)
    paths = ["/stats", "/hq", "/leaderboard/distance?period=all", "/categories", "/admin/stats", "/admin/audit"]
    paths += ["/uploaders", "/reports/pending", "/get_all_stickers"]
    bad = {p: status for p in paths if (status := call("GET", p, auth).status_code) != 200}
    check(f"API: {len(paths)} read endpoints answer", not bad, bad or "")
    tampered = {"Authorization": auth["Authorization"][:-6] + "AAAAAA"}
    refused = [call("GET", "/hq").status_code, call("GET", "/hq", tampered).status_code]
    check("API: a missing and a tampered token are refused", refused == [401, 401], refused)
    reported = requests.get("http://localhost:5555/openapi.json", timeout=15).json()["info"]["version"]
    check("API: reports the right version", reported == VERSION, reported)
    code = "import certifi, ssl; print(len(ssl.create_default_context(cafile=certifi.where()).get_ca_certs()))"
    roots = stack.python(code)
    check("backend: the certificate bundle loads", roots.isdigit() and int(roots) > 50, f"{roots} root certificates")


def api_writes(stack: Stack) -> None:
    """Uploads and image processing: the code that handles files from users."""
    auth = token("stickermap", "stickermap-client", USER, PASSWORD)

    def upload(name: str, content: bytes, mime: str) -> requests.Response:
        return call("POST", "/upload", auth, files={"file": (name, content, mime)})

    for name, mime in (("noexif_test-image.png", "image/png"), ("exif_test-image.jpg", "image/jpeg")):
        stored = upload(name, (IMAGES / name).read_bytes(), mime)
        files = [stored.json().get("filename"), stored.json().get("thumbnail")] if stored.ok else []
        served = [requests.get(f"{BASE}/uploads/{f}", verify=False, timeout=15).status_code for f in files]
        check(f"API: {mime} upload is stored with a thumbnail", served == [200, 200], served or stored.status_code)
    refused = upload("fake.jpg", b"this is not an image", "image/jpeg").status_code
    check("API: a file that is not an image is refused", refused == 400, refused)

    location = {"lon": 11.88, "lat": 43.46}
    sticker = {"location": location, "poster": "API Tester", "uploader": "Smoke Test", "image": files[0]}
    sticker |= {"thumbnail": files[1], "post_date": "2026-01-01T12:00:00"}
    created = call("POST", "/create_sticker", auth, json={"stickers": [sticker]}).status_code
    number = next((s[0] for s in call("GET", "/get_all_stickers", auth).json() if s[2] == "API Tester"), None)
    check("API: sticker is created", created == 201 and number is not None, created)

    def size() -> str:
        return stack.python(f"from PIL import Image; print(Image.open('/app/uploads/{files[0]}').size)")

    before = size()
    turned = call("PATCH", f"/stickers/{number}/rotate", auth, json={"direction": "cw"}).status_code
    check("API: rotating turns the photo", turned == 200 and size() != before, f"{before} to {size()}")
    steps = {
        "edit": call("PATCH", f"/sticker/{number}", auth, json={"extra_info": "smoke test"}),
        "export": call("GET", "/stickers/export?format=csv", auth),
        "archive": call("PATCH", f"/stickers/{number}/archive", auth),
        "unarchive": call("PATCH", f"/stickers/{number}/unarchive", auth),
        "generate-thumbnails": call("POST", "/admin/jobs/generate-thumbnails", auth),
        "strip-exif": call("POST", "/admin/jobs/strip-exif", auth),
        "compress-images": call("POST", "/admin/jobs/compress-images", auth),
        "delete": call("DELETE", f"/sticker/{number}", auth),
    }
    bad = {name: r.status_code for name, r in steps.items() if not r.ok}
    check(f"API: {', '.join(steps)}", not bad, bad or "")


# ── Browser ──────────────────────────────────────────────────────────────────────────────


def close_dialogs(page: Page) -> None:
    for _ in range(3):
        button = page.locator("mat-dialog-container button").last
        try:
            button.wait_for(state="visible", timeout=700)
        except Exception:
            return
        button.click()
        page.wait_for_timeout(300)


def browse(shots: Path) -> None:
    problems: set[str] = set()
    tiles: list[str] = []
    worker: list[str] = []
    step = "start"

    def outside(route) -> None:
        url = route.request.url
        if "tile.openstreetmap.org" in url:
            tiles.append(url)
            route.fulfill(body=TILE, content_type="image/png", headers={"access-control-allow-origin": "*"})
        else:
            problems.add(f"{step}: request to an outside server: {url[:150]}")
            route.abort()

    def on_response(response) -> None:
        if "maplibre-gl-worker.mjs" in response.url:
            worker.append(f"{response.status} {response.headers.get('content-type')}")
        if response.status >= 400:
            problems.add(f"{step}: HTTP {response.status} {response.url[:150]}")

    def on_console(message) -> None:
        if message.type == "error" and KNOWN_NOISE not in message.text:
            problems.add(f"{step}: console error: {message.text[:250]}")

    with sync_playwright() as playwright:
        # The map needs WebGL2, which a machine without a GPU only gets from SwiftShader.
        flags = ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
        browser = playwright.chromium.launch(args=flags)
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 1400, "height": 900})
        context.set_default_timeout(20_000)
        context.route(re.compile(r"^https?://(?!localhost:8282/)"), outside)
        page = context.new_page()
        page.on("response", on_response)
        page.on("console", on_console)
        page.on("pageerror", lambda error: problems.add(f"{step}: page error: {str(error)[:250]}"))

        def shot(name: str) -> None:
            page.screenshot(path=shots / f"{name}.png")

        def open_page(path: str) -> None:
            page.goto(BASE + path, wait_until="networkidle")
            close_dialogs(page)

        try:
            step = "home page, not signed in"
            open_page("/")
            text = page.locator("body").inner_text()
            check("home page has no untranslated texts", not re.search(r"\b(landing|nav|fields)\.\w+", text))
            shot("1-home")

            step = "map, not signed in"
            open_page("/map")
            page.locator("canvas.maplibregl-canvas").wait_for()
            page.wait_for_timeout(500)
            check("map worker is served as JavaScript", bool(worker) and "200 text/javascript" in worker[0], worker[:1])
            check("map asks for tiles", len(tiles) > 0, len(tiles))

            step = "sign in"
            page.goto(f"{BASE}/add-sticker")
            page.fill("#username", USER)
            page.fill("#password", PASSWORD)
            page.click("#kc-login")
            page.locator("app-sticker-form").wait_for()
            check("signing in returns to the page that was asked for", "/add-sticker" in page.url)

            step = "add a sticker"
            close_dialogs(page)
            page.set_input_files("input[type=file]", IMAGES / "exif_test-image.jpg")
            page.locator("input[name=poster]").wait_for()
            check("photo upload finds the GPS location", page.locator(".gps-info-card").count() == 1)
            page.fill("input[name=poster]", "Smoke Tester")
            shot("2-add-sticker")
            with page.expect_response(lambda r: "/create_sticker" in r.url) as created:
                page.click("button[type=submit]")
            check("sticker is created from the form", created.value.status == 201, created.value.status)

            step = "map, signed in"
            open_page("/map")
            page.locator(".maplibregl-marker .marker-icon").first.click(force=True)
            popup = page.locator(".maplibregl-popup")
            popup.wait_for()
            check("map popup shows the sticker", "Smoke Tester" in popup.inner_text())
            shot("3-map")

            for path, tag in (
                ("/sticker-overview", "app-sticker-overview"),
                ("/categories", "app-category-management"),
                ("/admin", "app-admin"),
            ):
                step = path
                open_page(path)
                check(f"{path} opens", path in page.url and page.locator(tag).count() == 1)
                shot(f"4{path.replace('/', '-')}")

            step = "home page, signed in"
            open_page("/")
            check("leaderboard lists the sticker", "Smoke Tester" in page.locator(".leaderboard-row").first.inner_text())
            page.locator(".version-row").click()
            shown = page.locator("mat-dialog-container .version-badge").first.inner_text()
            check("\"what's new\" opens with this version", shown == f"v{VERSION}", shown)
            page.wait_for_timeout(400)
            shot("5-whats-new")
            close_dialogs(page)
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(400)
            shot("6-phone")
        except Exception as error:
            check(f"browser stopped at: {step}", False, str(error).splitlines()[0][:300])
            shot("error")
        browser.close()
    check("browser reports no errors or failed requests", not problems, "; ".join(sorted(problems)))


# ── Main ─────────────────────────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="leave the stack running afterwards")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Stopped by a signal."))  # so that `finally` still runs

    started = time.monotonic()

    def phase(name: str) -> None:
        print(f"[{time.monotonic() - started:4.0f}s] {name}", flush=True)

    shots = Path(tempfile.mkdtemp(prefix="stickermap-smoke-"))
    with tempfile.TemporaryDirectory(prefix="stickermap-smoke-") as tmp:
        stack = Stack(Path(tmp))
        stack.remove()  # leftovers of an earlier run
        check_ports()
        try:
            phase(f"building the images of {VERSION} and starting the database and Keycloak")
            with futures.ThreadPoolExecutor() as pool:
                jobs = [pool.submit(stack.build, service) for service in BUILDS]
                jobs.append(pool.submit(stack.up, "postgis", "keycloak"))
                jobs.append(pool.submit(run, [sys.executable, "-m", "playwright", "install", "chromium-headless-shell"]))
                for job in jobs:
                    job.result()
            phase("starting the app")
            stack.up()
            wait_until_up()
            create_admin()
            phase("testing")
            with futures.ThreadPoolExecutor() as pool:
                reads = pool.submit(api_reads, stack)
                browse(shots)
                reads.result()
            api_writes(stack)
            crashes = stack.logs().count("Traceback")
            check("backend log has no crashes", crashes == 0, crashes or "")
        finally:
            if args.keep:
                print(f"Left running at {BASE}, sign in as {USER} / {PASSWORD}")
            else:
                phase("cleaning up")
                stack.remove()
    phase("done")
    print(f"Screenshots: {shots}")
    print(f"{len(failures)} FAILED: {', '.join(failures)}" if failures else "All checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
