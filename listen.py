"""Host-side T3 shell listener. Runs next to Nightly, not on the paused bot box.

Subscribes to orchestration.subscribeShell (protocol 2), keeps only threads in
this plugin's delegation journals (or --tag, matched against creationSource),
and POSTs request.opened / request.resolved / thread.finished to a Grok Bot
routine webhook. Secrets are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape

import certifi
import httpx
from websockets.exceptions import WebSocketException

from client import Client, Credentials, PinnedSocket, load_targets
from domain import excerpt, thread_id as valid_thread_id, thread_urls


SKIP_KINDS = {"dynamic_tool_call", "auth_refresh"}
ACTIVE = {"queued", "preparing", "starting", "running", "waiting"}
ENDED = {"completed", "failed", "cancelled", "interrupted", "rolled_back"}
LABEL = "com.t3-lab.listen"
UNIT = "t3-lab-listen.service"
WEBHOOK_URL = "GROKBOT_WEBHOOK_URL"
WEBHOOK_SECRET = "GROKBOT_WEBHOOK_SECRET"
WEBHOOK_HEADER = "GROKBOT_WEBHOOK_HEADER"
BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0)


def config_dir(environ=None):
    environ = os.environ if environ is None else environ
    return Path(environ.get("T3_LAB_V2_CONFIG_DIR") or Path.home() / ".config/t3-lab/v2")


def state_dir(environ=None):
    environ = os.environ if environ is None else environ
    return Path(environ.get("T3_LAB_V2_STATE_DIR") or Path.home() / ".local/state/t3-lab-v2/chats")


def listen_dir(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("T3_LAB_V2_LISTEN_DIR"):
        return Path(environ["T3_LAB_V2_LISTEN_DIR"])
    return state_dir(environ).parent / "listen"


def event_id(event, thread_id, ref):
    """Stable id so the receiver and this process can dedupe retries."""
    return hashlib.sha256(f"{event}|{thread_id}|{ref}".encode()).hexdigest()[:32]


def keychain(name):
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(["security", "find-generic-password", "-s", name, "-w"],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.rstrip("\n") or None


def secret(name, environ):
    value = environ.get(name)
    if isinstance(value, str) and value:
        return value
    return keychain(name)


def webhook_headers(environ):
    header = secret(WEBHOOK_HEADER, environ)
    token = secret(WEBHOOK_SECRET, environ)
    if header:
        line = header.strip()
        if line.lower().startswith("authorization:"):
            return {"Authorization": line.split(":", 1)[1].strip()}
        return {"Authorization": line}
    if token:
        return {"Authorization": token if token.lower().startswith("bearer ") else "Bearer " + token}
    raise ValueError("Set GROKBOT_WEBHOOK_SECRET or GROKBOT_WEBHOOK_HEADER (env or macOS Keychain).")


def webhook_url(environ):
    url = secret(WEBHOOK_URL, environ)
    if not url:
        raise ValueError("Set GROKBOT_WEBHOOK_URL (env or macOS Keychain).")
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.fragment or not parsed.hostname:
        raise ValueError("GROKBOT_WEBHOOK_URL must be an https URL without credentials or fragment.")
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return url
    raise ValueError("GROKBOT_WEBHOOK_URL must be https (http is allowed only on loopback).")


def redact(value, environ):
    text = str(value)
    secrets = [secret(WEBHOOK_URL, environ), secret(WEBHOOK_SECRET, environ), secret(WEBHOOK_HEADER, environ)]
    for item in secrets:
        if item and len(item) > 3:
            text = text.replace(item, "[redacted]")
            for part in item.split():
                if len(part) > 7:
                    text = text.replace(part, "[redacted]")
    return text


def journal_threads(root):
    """Every launch/attach thread across owner journals under the state dir."""
    found = {}
    for file in Path(root).glob("*/journal.sqlite"):
        if file.is_symlink() or not file.is_file():
            continue
        try:
            db = sqlite3.connect(f"file:{file}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT thread_id, target, environment, intent FROM operations "
                              "WHERE kind IN ('launch','attach') AND state!='refused'").fetchall()
        except sqlite3.Error:
            continue
        finally:
            db.close()
        for row in rows:
            try:
                thread = valid_thread_id(row["thread_id"])
            except ValueError:
                continue
            intent = {}
            if row["intent"]:
                try:
                    intent = json.loads(row["intent"])
                except ValueError:
                    intent = {}
            found[thread] = {"target": row["target"], "environment": row["environment"],
                             "title": intent.get("title")}
    return found


def is_watched(thread_id, thread, journal, tag=None):
    if thread_id in journal:
        return True
    if not tag or not isinstance(thread, dict):
        return False
    if thread.get("creationSource") == tag:
        return True
    label = (thread.get("linkOrigin") or {}).get("label") if isinstance(thread.get("linkOrigin"), dict) else None
    return isinstance(label, str) and tag in label


def pending_id(thread):
    pending = (thread or {}).get("pendingRuntimeRequest") if isinstance(thread, dict) else None
    if not isinstance(pending, dict):
        return None
    if pending.get("kind") in SKIP_KINDS:
        return None
    ident = pending.get("id")
    return ident if isinstance(ident, str) and ident else None


def pending_kind(thread):
    pending = (thread or {}).get("pendingRuntimeRequest") if isinstance(thread, dict) else None
    return pending.get("kind") if isinstance(pending, dict) else None


def is_active(thread):
    if not isinstance(thread, dict):
        return False
    status = thread.get("activityRunStatus") or thread.get("status")
    return bool(thread.get("activeRunId")) or status in ACTIVE


def is_finished(thread):
    if not isinstance(thread, dict):
        return False
    if thread.get("settledOverride") == "settled":
        return True
    return thread.get("status") in ENDED


def run_ref(thread):
    if not isinstance(thread, dict):
        return "run"
    return thread.get("latestRunId") or thread.get("activeRunId") or "run"


def diffs(before, after):
    """Shell-row transitions that become webhook events. Snapshot (before is None) opens only."""
    events = []
    if after is None:
        ident = pending_id(before)
        if ident:
            events.append(("request.resolved", ident))
        return events
    previous, current = pending_id(before), pending_id(after)
    if before is None:
        if current:
            events.append(("request.opened", current))
        return events
    if previous and previous != current:
        events.append(("request.resolved", previous))
    if current and current != previous:
        events.append(("request.opened", current))
    if is_active(before) and not is_active(after) and (
            is_finished(after) or (after or {}).get("status") in {"idle", *ENDED}):
        events.append(("thread.finished", run_ref(after) if run_ref(after) != "run" else run_ref(before)))
    return events


def request_details(projection, request_id, fallback_kind=None):
    """kind / prompt / options from a bounded projection. Shell rows do not carry options."""
    data = {"kind": fallback_kind or "user_input", "prompt": None, "options": []}
    if request_id:
        data["id"] = request_id
    if not isinstance(projection, dict) or not request_id:
        return data
    runtime = next((item for item in projection.get("runtimeRequests") or [] if item.get("id") == request_id), {})
    if runtime.get("kind"):
        data["kind"] = runtime["kind"]
    item = next((item for item in projection.get("turnItems") or []
                 if item.get("requestId") == request_id
                 and item.get("type") in {"user_input_request", "approval_request"}), {})
    if item.get("type") == "user_input_request":
        questions = item.get("questions") or []
        data["kind"] = item.get("requestKind") or runtime.get("kind") or "user_input"
        if questions:
            first = questions[0]
            extra = f" (+{len(questions) - 1} more)" if len(questions) > 1 else ""
            data["prompt"] = excerpt((first.get("question") or first.get("header") or "") + extra, True)
            data["options"] = [{"label": option.get("label"), **({} if option.get("value") is None else {"value": option.get("value")})}
                               for question in questions for option in (question.get("options") or [])
                               if isinstance(option, dict) and option.get("label")]
    elif item.get("type") == "approval_request":
        data["kind"] = item.get("requestKind") or runtime.get("kind") or "approval"
        data["prompt"] = excerpt(item.get("prompt") or item.get("title") or item.get("reason"), True)
        options = item.get("options") or [{"label": "Allow", "value": "accept"}, {"label": "Deny", "value": "decline"}]
        data["options"] = [{"label": option.get("label") or option.get("decision"),
                            **({} if not option.get("decision") else {"value": option.get("decision")})}
                           for option in options if isinstance(option, dict)]
    elif fallback_kind:
        data["kind"] = fallback_kind
    return data


def summarize(event, title, request=None):
    name = title or "thread"
    if event == "thread.finished":
        return f"T3 thread “{name}” finished."
    if event == "request.resolved":
        kind = (request or {}).get("kind") or "request"
        word = "question" if kind == "user_input" else "approval"
        return f"T3 {word} in “{name}” is closed."
    kind = (request or {}).get("kind") or "user_input"
    prompt = (request or {}).get("prompt") or "needs a reply"
    options = (request or {}).get("options") or []
    word = "Question" if kind == "user_input" else "Approval"
    lines = [f"T3 {word.lower()} in “{name}”: {prompt}"]
    for index, option in enumerate(options, 1):
        label = option.get("label") if isinstance(option, dict) else None
        if label:
            lines.append(f"{index}. {label}")
    return "\n".join(lines)


def payload_for(event, thread_id, target, environment, title, request, ref):
    row = {"threadId": thread_id, "environment": environment}
    app, _web, _scheme = thread_urls(row)
    body = {"event_id": event_id(event, thread_id, ref), "event": event, "threadId": thread_id,
            "target": target, "title": title or "Task", "summary": summarize(event, title, request),
            "deep_link": app}
    if request:
        body["request"] = {key: request[key] for key in ("id", "kind", "prompt", "options") if key in request}
    return body


def frames(raw):
    data = json.loads(raw)
    return data if isinstance(data, list) else [data]


class Delivery:
    def __init__(self, url, headers, post=None, delivered=None, sleep=None, backoff=BACKOFF, environ=None):
        self.url, self.headers = url, headers
        self.post = post or self._post
        self.delivered = set(delivered or [])
        self.sleep = sleep or asyncio.sleep
        self.backoff = backoff
        self.environ = environ if environ is not None else os.environ
        self.sent = []

    async def _post(self, body):
        async with httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
            response = await client.post(self.url, headers={**self.headers, "Content-Type": "application/json"},
                                         content=json.dumps(body, ensure_ascii=False).encode())
        return response.status_code

    def remember(self, ident):
        self.delivered.add(ident)

    async def send(self, body):
        ident = body["event_id"]
        if ident in self.delivered:
            return False
        last_error = None
        for attempt, delay in enumerate((0.0, *self.backoff)):
            if delay:
                await self.sleep(delay)
            try:
                status = await self.post(body)
            except (httpx.HTTPError, OSError, TimeoutError) as error:
                last_error = error
                continue
            if 200 <= status < 300:
                self.delivered.add(ident)
                self.sent.append(body)
                return True
            if 400 <= status < 500:
                self.delivered.add(ident)
                return False
            last_error = ValueError(f"HTTP {status}")
        if last_error:
            print(redact(f"webhook retry exhausted: {last_error}", self.environ), file=sys.stderr)
        return False


def load_delivered(directory):
    file = Path(directory) / "delivered.json"
    try:
        data = json.loads(file.read_text())
        return set(data) if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def save_delivered(directory, delivered):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    file = directory / "delivered.json"
    tmp = directory / ".delivered.json.part"
    tmp.write_text(json.dumps(sorted(delivered), ensure_ascii=False))
    tmp.replace(file)
    file.chmod(0o600)


class Listener:
    def __init__(self, journal, delivery, fetch_projection, target, environment, tag=None, refresh=None):
        self.journal = dict(journal)
        self.delivery = delivery
        self.fetch_projection = fetch_projection
        self.target = target
        self.environment = environment
        self.tag = tag
        self.refresh = refresh
        self.seen = {}

    def _meta(self, thread_id, thread):
        row = self.journal.get(thread_id) or {}
        title = (thread or {}).get("title") or row.get("title") or "Task"
        target = row.get("target") or self.target
        environment = row.get("environment") or self.environment
        return title, target, environment

    async def _request(self, thread_id, ident, kind):
        projection = {}
        try:
            projection = await self.fetch_projection(thread_id) or {}
        except (ValueError, OSError, TimeoutError, httpx.HTTPError):
            projection = {}
        return request_details(projection, ident, kind)

    async def ingest(self, item):
        if self.refresh:
            try:
                self.journal.update(self.refresh())
            except (ValueError, OSError):
                pass
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind == "snapshot":
            snapshot = item.get("snapshot") or {}
            for thread in list(snapshot.get("threads") or []) + list(snapshot.get("archivedThreads") or []):
                await self._apply(thread.get("id"), None, thread)
            return
        if kind == "thread.updated":
            thread = item.get("thread") or {}
            thread_id = thread.get("id") or item.get("threadId")
            previous = self.seen.get(thread_id)
            if item.get("location") == "archive":
                await self._apply(thread_id, previous, None)
                self.seen.pop(thread_id, None)
                return
            await self._apply(thread_id, previous, thread)
            return
        if kind == "thread.removed":
            thread_id = item.get("threadId")
            await self._apply(thread_id, self.seen.get(thread_id), None)
            self.seen.pop(thread_id, None)

    async def _apply(self, thread_id, before, after):
        if not thread_id:
            return
        try:
            thread_id = valid_thread_id(thread_id)
        except ValueError:
            return
        sample = after or before or {}
        if not is_watched(thread_id, sample, self.journal, self.tag):
            if after is not None:
                self.seen[thread_id] = after
            return
        if after is not None:
            self.seen[thread_id] = after
        for event, ref in diffs(before, after):
            title, target, environment = self._meta(thread_id, after or before)
            request = None
            if event == "request.opened":
                request = await self._request(thread_id, ref, pending_kind(after))
            elif event == "request.resolved":
                request = {"kind": pending_kind(before) or "user_input"}
            await self.delivery.send(payload_for(event, thread_id, target, environment, title, request, ref))


def plugin_dir():
    return Path(__file__).resolve().parent


def service_command(target, tag=None):
    uv = shutil.which("uv") or "uv"
    command = [uv, "run", "--frozen", "--directory", str(plugin_dir()), "python",
               str(plugin_dir() / "listen.py"), "run", "--target", target]
    if tag:
        command.extend(["--tag", tag])
    return command


def launchd_plist(command, working, log):
    args = "".join(f"<string>{xml_escape(part)}</string>" for part in command)
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
            "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "
            "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
            "<plist version=\"1.0\"><dict>\n"
            f"<key>Label</key><string>{LABEL}</string>\n"
            f"<key>ProgramArguments</key><array>{args}</array>\n"
            f"<key>WorkingDirectory</key><string>{xml_escape(str(working))}</string>\n"
            "<key>RunAtLoad</key><true/>\n"
            "<key>KeepAlive</key><true/>\n"
            "<key>ThrottleInterval</key><integer>30</integer>\n"
            f"<key>StandardOutPath</key><string>{xml_escape(str(log))}</string>\n"
            f"<key>StandardErrorPath</key><string>{xml_escape(str(log))}</string>\n"
            "</dict></plist>\n")


def systemd_unit(command, working):
    def quote(value):
        return '"' + str(value).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$") + '"'
    if any("\n" in str(part) for part in (*command, working)):
        raise ValueError("install paths cannot contain a newline.")
    return ("[Unit]\nDescription=t3-lab-grok host listener (T3 shell to Grok Bot webhook)\n\n"
            "[Service]\n"
            f"ExecStart={' '.join(quote(part) for part in command)}\n"
            f"WorkingDirectory={str(working).replace('%', '%%')}\n"
            "Restart=on-failure\nRestartSec=30\n\n"
            "[Install]\nWantedBy=default.target\n")


def plist_path():
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def unit_path():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user" / UNIT


def run_cmd(command, args):
    try:
        return subprocess.run([command, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        result = subprocess.CompletedProcess([command, *args], 1, "", str(error))
        return result


def install(target, tag=None):
    command = service_command(target, tag)
    working = plugin_dir()
    log = listen_dir() / "listen.log"
    log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform == "darwin":
        path = plist_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(launchd_plist(command, working, log))
        domain = f"gui/{os.getuid()}"
        run_cmd("launchctl", ["bootout", f"{domain}/{LABEL}"])
        loaded = run_cmd("launchctl", ["bootstrap", domain, str(path)])
        if loaded.returncode != 0:
            raise ValueError("launchctl bootstrap failed.")
        return f"installed LaunchAgent {path} (starts at login; log {log})"
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(systemd_unit(command, working))
    run_cmd("systemctl", ["--user", "daemon-reload"])
    enabled = run_cmd("systemctl", ["--user", "enable", "--now", UNIT])
    if enabled.returncode != 0:
        raise ValueError("systemctl --user enable failed.")
    return f"installed systemd user unit {path}"


def uninstall():
    if sys.platform == "darwin":
        run_cmd("launchctl", ["bootout", f"gui/{os.getuid()}/{LABEL}"])
        path = plist_path()
        existed = path.exists()
        if existed:
            path.unlink()
        return f"removed LaunchAgent {LABEL}" if existed else "not installed"
    run_cmd("systemctl", ["--user", "disable", "--now", UNIT])
    path = unit_path()
    existed = path.exists()
    if existed:
        path.unlink()
    run_cmd("systemctl", ["--user", "daemon-reload"])
    return f"removed {UNIT}" if existed else "not installed"


def status():
    if sys.platform == "darwin":
        installed = plist_path().exists()
        printed = run_cmd("launchctl", ["print", f"gui/{os.getuid()}/{LABEL}"])
        running = printed.returncode == 0 and "state = running" in printed.stdout
        kind = "LaunchAgent" if installed else "not installed"
    else:
        installed = unit_path().exists()
        shown = run_cmd("systemctl", ["--user", "show", "-p", "ActiveState", "--value", UNIT])
        running = shown.stdout.strip() == "active"
        kind = "systemd user unit" if installed else "not installed"
    return {"autostart": kind, "running": running}


def choose_target(root, target_id=None):
    configured = load_targets(root)
    if target_id:
        found = next((target for target in configured if target.id == target_id), None)
        if found is None:
            raise ValueError("Unknown target. Pair it with setup.py first.")
        return found
    local = [target for target in configured if target.kind == "local"]
    if len(local) == 1:
        return local[0]
    if len(configured) == 1:
        return configured[0]
    raise ValueError("Pass --target (the id from setup.py / list_targets).")


async def subscribe(client, on_item, payload=None, origin=None):
    ticket = await client.request("POST", "/api/auth/websocket-ticket")
    uri = (origin or client.target.origin).replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    uri += "/ws?" + urlencode({"orchestrationProtocol": "2", "wsTicket": ticket["ticket"]})
    tls = {"ssl": ssl.create_default_context(cafile=certifi.where())} if uri.startswith("wss://") else {}
    async with PinnedSocket(uri, proxy=None, open_timeout=client.timeout, max_size=8 * 1024 * 1024, **tls) as ws:
        await ws.send(json.dumps({"_tag": "Request", "id": "shell", "tag": "orchestration.subscribeShell",
                                  "payload": payload or {"requestCompletionMarker": True}, "headers": []}))
        async for message in ws:
            for frame in frames(message):
                tag = frame.get("_tag")
                if tag == "Ping":
                    await ws.send(json.dumps({"_tag": "Pong"}))
                elif tag == "Chunk":
                    try:
                        await ws.send(json.dumps({"_tag": "Ack", "requestId": frame.get("requestId")}))
                    except (OSError, ConnectionError, WebSocketException):
                        pass
                    for value in frame.get("values") or []:
                        await on_item(value)
                elif tag in {"Exit", "Defect", "ClientProtocolError"}:
                    return


async def run_loop(args, environ):
    root = args.config_dir
    target = choose_target(root, args.target)
    url = webhook_url(environ)
    headers = webhook_headers(environ)
    store = listen_dir(environ)
    delivery = Delivery(url, headers, delivered=load_delivered(store), environ=environ,
                        backoff=() if args.once else BACKOFF)
    client = Client(target, Credentials(root), timeout=15)

    async def projection(thread_id):
        return await client.projection(thread_id, bounded=True)

    listener = Listener(journal_threads(args.state_dir), delivery, projection, target.id,
                        target.environment_id, args.tag, refresh=lambda: journal_threads(args.state_dir))

    async def on_item(item):
        await listener.ingest(item)
        save_delivered(store, delivery.delivered)
        if args.once and delivery.sent:
            raise SystemExit(0)

    delay = 2.0
    while True:
        try:
            await client.public_metadata()
            await subscribe(client, on_item)
            delay = 2.0
        except SystemExit:
            raise
        except Exception as error:
            print(redact(f"listen reconnect: {error}", environ), file=sys.stderr)
        if args.once:
            raise SystemExit(2)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60.0)


async def ping(environ):
    url = webhook_url(environ)
    headers = webhook_headers(environ)
    body = {"event_id": event_id("test", "test", "test"), "event": "test", "threadId": "test",
            "target": "test", "title": "t3-lab-grok listen test", "summary": "t3-lab-grok host listener test.",
            "deep_link": None}
    async with httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
        response = await client.post(url, headers={**headers, "Content-Type": "application/json"},
                                     content=json.dumps(body).encode())
    if response.status_code != 200:
        raise ValueError(f"webhook returned HTTP {response.status_code}")
    return {"ok": True, "status": response.status_code}


def parser():
    root = argparse.ArgumentParser(description="Host-side T3 shell listener for Grok Bot routine webhooks.")
    root.add_argument("--config-dir", type=Path, default=None)
    root.add_argument("--state-dir", type=Path, default=None)
    commands = root.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Subscribe to the local T3 shell and POST watched events.")
    run.add_argument("--target", help="Target id from setup.py / list_targets.")
    run.add_argument("--tag", help="Also watch threads whose creationSource equals this (use mcp for plugin launches).")
    run.add_argument("--once", action="store_true", help="Exit after the first successful delivery.")
    install_cmd = commands.add_parser("install", help="Install a launchd agent (macOS) or systemd user unit (Linux).")
    install_cmd.add_argument("--target", required=True)
    install_cmd.add_argument("--tag")
    commands.add_parser("uninstall", help="Remove the login/user service.")
    commands.add_parser("status", help="Show whether the service is installed and running.")
    commands.add_parser("test", help="POST one test event to the configured webhook.")
    return root


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    args = parser().parse_args(argv)
    args.config_dir = args.config_dir or config_dir(environ)
    args.state_dir = args.state_dir or state_dir(environ)
    try:
        if args.command == "install":
            print(install(args.target, args.tag))
            return
        if args.command == "uninstall":
            print(uninstall())
            return
        if args.command == "status":
            print(json.dumps(status(), ensure_ascii=False))
            return
        if args.command == "test":
            print(json.dumps(asyncio.run(ping(environ)), ensure_ascii=False))
            return
        asyncio.run(run_loop(args, environ))
    except SystemExit:
        raise
    except Exception as error:
        print(json.dumps({"error": redact(str(error), environ)}), file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
