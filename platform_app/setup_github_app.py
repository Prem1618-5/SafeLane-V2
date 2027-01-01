"""Create your SafeLane GitHub App with one click.

    python -m platform_app.setup_github_app --url https://safelane.example.com

Opens a page on this computer with a button that takes you to GitHub, where you confirm the name.
GitHub then sends the App's keys back to this computer, and they are written to .env. The keys
are never printed.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

PERMISSIONS = {"checks": "write", "contents": "read", "pull_requests": "read", "metadata": "read"}


def manifest(name: str, url: str, port: int, public: bool) -> dict:
    return {"name": name, "url": url, "public": public, "redirect_url": f"http://127.0.0.1:{port}/done",
            "hook_attributes": {"url": f"{url}/webhooks/github", "active": True},
            "callback_urls": [f"{url}/api/auth/github/callback"], "setup_url": f"{url}/repos",
            "default_permissions": PERMISSIONS, "default_events": ["pull_request", "check_run", "check_suite"]}


def write_env(path: Path, app: dict, url: str) -> None:
    """Set the App's values in .env, keeping every other line. Only the owner can read the file."""
    key = app["pem"].strip().replace("\n", "\\n")
    values = {"GITHUB_APP_ID": str(app["id"]), "GITHUB_APP_SLUG": app["slug"], "GITHUB_APP_PRIVATE_KEY": f'"{key}"',
              "GITHUB_WEBHOOK_SECRET": app["webhook_secret"], "GITHUB_CLIENT_ID": app["client_id"],
              "GITHUB_CLIENT_SECRET": app["client_secret"], "FRONTEND_URL": url, "CORS_ORIGINS": url}
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [x for x in lines if x.split("=", 1)[0].strip() not in values]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write("\n".join([*lines, *(f"{k}={v}" for k, v in values.items())]) + "\n")


def page(body: str) -> bytes:
    return (f"<!doctype html><meta charset=utf-8><title>SafeLane setup</title><body style='font:16px system-ui;"
            f"max-width:36rem;margin:4rem auto;padding:0 1rem'>{body}").encode()


def make_handler(args, env: Path, state: str, convert) -> type[BaseHTTPRequestHandler]:
    target = f"https://github.com/organizations/{args.org}/settings/apps/new" if args.org else "https://github.com/settings/apps/new"

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code: int, body: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(page(body))

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            if parts.path == "/":
                data = html.escape(json.dumps(manifest(args.name, args.url, args.port, args.public)), quote=True)
                return self.reply(200, f"<h1>Create your GitHub App</h1><p>It can read code and pull requests, and write checks. "
                                       f"Nothing else.</p><form method=post action='{target}?state={state}'><input type=hidden name=manifest "
                                       f"value='{data}'><button style='font:inherit;padding:.6rem 1rem'>Continue on GitHub</button></form>")
            if parts.path != "/done":
                return self.reply(404, "Not found")
            code = query.get("code", [""])[0]
            if not secrets.compare_digest(query.get("state", [""])[0].encode(), state.encode()) or not re.fullmatch(r"[A-Za-z0-9_-]+", code):
                return self.reply(400, "This link is not from the setup you started. Go back and try again.")
            try:
                app = convert(code)
                write_env(env, app, args.url)
            except (httpx.HTTPError, KeyError, ValueError, OSError) as e:
                return self.reply(502, f"GitHub did not return the App ({type(e).__name__}). Run the setup again.")
            self.reply(200, f"<h1>Done</h1><p>The keys are in <code>{html.escape(str(env))}</code>. Restart SafeLane, then "
                            f"<a href='https://github.com/apps/{html.escape(app['slug'])}/installations/new'>choose your repositories</a>.</p>")
            self.server.finished = True

        def log_message(self, *a) -> None:
            pass  # the address contains the one-time code

    return Handler


def convert(code: str) -> dict:
    response = httpx.post(f"https://api.github.com/app-manifests/{code}/conversions", timeout=30, headers={"Accept": "application/vnd.github+json"})
    response.raise_for_status()
    return response.json()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True, help="public https address of your SafeLane server")
    parser.add_argument("--name", default=f"SafeLane {secrets.token_hex(2)}", help="must be unique on GitHub")
    parser.add_argument("--org", help="create it in this organization instead of your account")
    parser.add_argument("--public", action="store_true", help="let other accounts install it too")
    parser.add_argument("--env", default=".env", help="file to write the keys to")
    parser.add_argument("--port", type=int, default=8721)
    args = parser.parse_args()
    args.url = args.url.rstrip("/")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", args.url):
        print("--url must be a public https address, such as https://safelane.example.com", file=sys.stderr)
        return 2
    if args.org and not re.fullmatch(r"[A-Za-z0-9-]+", args.org):
        print("--org must be an organization name", file=sys.stderr)
        return 2
    server = HTTPServer(("127.0.0.1", args.port), make_handler(args, Path(args.env).resolve(), secrets.token_urlsafe(24), convert))
    server.finished = False
    print(f"Open http://127.0.0.1:{args.port} in a browser on this computer.", flush=True)
    webbrowser.open(f"http://127.0.0.1:{args.port}")
    while not server.finished:
        server.handle_request()
    print(f"Done. Keys written to {args.env}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
