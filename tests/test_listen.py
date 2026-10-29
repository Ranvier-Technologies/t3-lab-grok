import asyncio
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from websockets.asyncio.server import serve

from client import Client, Credentials, Target
from journal import Journal
from listen import (Delivery, Listener, diffs, event_id, is_watched, journal_threads,
                    launchd_plist, payload_for, redact, request_details, service_command,
                    subscribe, systemd_unit, webhook_headers, webhook_url)
from test_client import ENV, TOKEN
from test_core import OWNER


THREAD = "019f0aae-aaaa-4222-8333-444455556666"
OTHER = "019f0aae-1111-4222-8333-777788889999"
REQUEST = "00000000-0000-4000-8000-000000000000"
RUN = "00000000-0000-4000-8000-00000000c11e"


def row(status="running", request=None, run=RUN, title="Review", source="mcp"):
    pending = None if request is None else {"id": request, "kind": "user_input"}
    return {"id": THREAD, "title": title, "status": status, "creationSource": source,
            "activeRunId": run if status in {"preparing", "starting", "running", "waiting"} else None,
            "activityRunStatus": status if status in {"preparing", "starting", "running", "waiting"} else None,
            "latestRunId": run, "pendingRuntimeRequest": pending, "settledOverride": None}


def projection(options=True):
    opts = [{"label": "Ship it", "value": "ship"}, {"label": "Wait", "value": "wait"}] if options else []
    return {"thread": {"id": THREAD}, "runtimeRequests": [{"id": REQUEST, "kind": "user_input", "status": "pending"}],
            "turnItems": [{"type": "user_input_request", "requestId": REQUEST, "requestKind": "user_input",
                           "questions": [{"id": "q1", "header": "Next", "question": "Which way?", "options": opts}]}]}


class Events(unittest.TestCase):
    def test_event_id_is_stable_and_changes_with_the_event(self):
        first = event_id("request.opened", THREAD, REQUEST)
        self.assertEqual(first, event_id("request.opened", THREAD, REQUEST))
        self.assertNotEqual(first, event_id("request.resolved", THREAD, REQUEST))
        self.assertEqual(len(first), 32)

    def test_opened_includes_options_and_phone_text(self):
        request = request_details(projection(), REQUEST)
        self.assertEqual(request["kind"], "user_input")
        self.assertEqual(request["prompt"], "Which way?")
        self.assertEqual(request["options"], [{"label": "Ship it", "value": "ship"}, {"label": "Wait", "value": "wait"}])
        body = payload_for("request.opened", THREAD, "mac", ENV, "Review", request, REQUEST)
        self.assertEqual(body["event_id"], event_id("request.opened", THREAD, REQUEST))
        self.assertIn("1. Ship it", body["summary"])
        self.assertIn("2. Wait", body["summary"])
        self.assertTrue(body["deep_link"].startswith("t3code://threads/"))
        self.assertEqual(body["request"]["options"][0]["label"], "Ship it")

    def test_diffs_open_resolve_and_finish(self):
        self.assertEqual(diffs(None, row(request=REQUEST)), [("request.opened", REQUEST)])
        self.assertEqual(diffs(row(request=REQUEST), row(request=None)), [("request.resolved", REQUEST)])
        self.assertEqual(diffs(row("running"), row("completed")), [("thread.finished", RUN)])
        self.assertEqual(diffs(None, row("completed")), [])

    def test_non_journaled_threads_are_not_watched_without_a_matching_tag(self):
        journal = {THREAD: {"target": "mac", "environment": ENV}}
        self.assertTrue(is_watched(THREAD, row(), journal))
        self.assertFalse(is_watched(OTHER, row(source="web"), journal))
        self.assertFalse(is_watched(OTHER, row(source="mcp"), journal))
        self.assertTrue(is_watched(OTHER, row(source="mcp"), journal, tag="mcp"))


class JournalIndex(unittest.TestCase):
    def test_scans_every_owner_journal(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        intent = {"projectId": "p", "title": "Review", "modelSelection": {"instanceId": "x", "model": "y"},
                  "runtimeMode": "full-access", "initialMessage": {"text": "go", "attachments": []}}
        Journal(root, OWNER).prepare("k1", "launch", "mac", ENV, intent, THREAD)
        found = journal_threads(root)
        self.assertEqual(found[THREAD]["target"], "mac")
        self.assertEqual(found[THREAD]["environment"], ENV)
        self.assertNotIn(OTHER, found)


class WebhookConfig(unittest.TestCase):
    def test_header_and_secret_are_accepted_and_never_echoed(self):
        env = {**os.environ, "GROKBOT_WEBHOOK_URL": "https://example.invalid/hook",
               "GROKBOT_WEBHOOK_SECRET": "super-secret-token-value", "GROKBOT_WEBHOOK_HEADER": ""}
        self.assertEqual(webhook_url(env), "https://example.invalid/hook")
        self.assertEqual(webhook_headers(env)["Authorization"], "Bearer super-secret-token-value")
        env["GROKBOT_WEBHOOK_HEADER"] = "Authorization: Bearer copied-header-value"
        self.assertEqual(webhook_headers(env)["Authorization"], "Bearer copied-header-value")
        hidden = redact("posted to https://example.invalid/hook with super-secret-token-value", env)
        self.assertNotIn("super-secret-token-value", hidden)
        self.assertNotIn("example.invalid/hook", hidden)
        self.assertIn("[redacted]", hidden)

    def test_loopback_http_webhook_is_allowed(self):
        env = {"GROKBOT_WEBHOOK_URL": "http://127.0.0.1:9/hook"}
        self.assertEqual(webhook_url(env), "http://127.0.0.1:9/hook")

    def test_install_units_hold_no_webhook_secrets(self):
        command = service_command("mac", "mcp")
        self.assertEqual(command[1:4], ["run", "--frozen", "--directory"])
        self.assertIn("--tag", command)
        plist = launchd_plist(command, "/plugin", "/tmp/listen.log")
        unit = systemd_unit(command, "/plugin")
        for text in (plist, unit):
            self.assertIn("listen.py", text)
            self.assertIn("--target", text)
            self.assertNotIn("GROKBOT_WEBHOOK", text)
            self.assertNotIn("Bearer", text)


class DeliveryRetry(unittest.IsolatedAsyncioTestCase):
    async def test_retries_then_delivers_once_and_drops_4xx(self):
        statuses = [503, 200]
        posted = []

        async def post(body):
            posted.append(json.loads(json.dumps(body)))
            return statuses.pop(0)

        delivery = Delivery("http://127.0.0.1/hook", {}, post=post, backoff=(0.0,), sleep=_no_sleep)
        body = payload_for("request.opened", THREAD, "mac", ENV, "Review",
                           request_details(projection(), REQUEST), REQUEST)
        self.assertTrue(await delivery.send(body))
        self.assertFalse(await delivery.send(body))
        self.assertEqual([item["event_id"] for item in posted], [body["event_id"], body["event_id"]])
        self.assertEqual(len(delivery.sent), 1)

        async def refuse(body):
            posted.append(body)
            return 400

        delivery.post = refuse
        resolved = payload_for("request.resolved", THREAD, "mac", ENV, "Review", {"kind": "user_input"}, REQUEST)
        self.assertFalse(await delivery.send(resolved))
        self.assertFalse(await delivery.send(resolved))
        self.assertEqual(sum(1 for item in posted if item.get("event") == "request.resolved"), 1)


async def _no_sleep(_delay):
    return None


class StreamAndWebhook(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.creds = Credentials(self.root)
        self.creds.save(ENV, {"access_token": TOKEN, "scope": "orchestration:read orchestration:operate", "expires_in": 3600})
        intent = {"projectId": "p", "title": "Review", "modelSelection": {"instanceId": "x", "model": "y"},
                  "runtimeMode": "full-access", "initialMessage": {"text": "go", "attachments": []}}
        Journal(self.root / "chats", OWNER).prepare("launch-1", "launch", "mac", ENV, intent, THREAD)
        self.webhook = []
        self.webhook_status = [503, 200, 200, 200]
        self.bounded = projection()
        self.chunks = [
            {"kind": "snapshot", "snapshot": {"threads": [row("running")], "archivedThreads": [], "projects": []}},
            {"kind": "thread.updated", "location": "active", "thread": row("running", REQUEST)},
            {"kind": "thread.updated", "location": "active", "thread": row("running", request=None)},
            {"kind": "thread.updated", "location": "active", "thread": row("completed", run=RUN)},
            {"kind": "thread.updated", "location": "active",
             "thread": {**row("running", REQUEST), "id": OTHER, "creationSource": "web"}},
        ]

    def _webhook(self):
        parent = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                parent.webhook.append((self.headers.get("Authorization"), body))
                status = parent.webhook_status.pop(0) if parent.webhook_status else 200
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"{}")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/hook"

    def _http_t3(self):
        parent = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def respond(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_GET(self):
                if self.path == "/.well-known/t3/environment":
                    return self.respond({"environmentId": ENV, "orchestrationProtocolVersion": 2})
                if self.path.startswith("/api/orchestration/threads/") and self.path.endswith("/bounded"):
                    return self.respond({"projection": parent.bounded})
                self.send_response(404)
                self.end_headers()
            def do_POST(self):
                if self.path == "/api/auth/websocket-ticket":
                    return self.respond({"ticket": "synthetic-ticket"})
                self.send_response(404)
                self.end_headers()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    async def test_fake_stream_delivers_each_event_once_and_filters_outsiders(self):
        hook = self._webhook()
        http_origin = self._http_t3()
        async def handler(ws):
            first = json.loads(await ws.recv())
            self.assertEqual(first.get("tag"), "orchestration.subscribeShell")
            await ws.send(json.dumps({"_tag": "Chunk", "requestId": "shell", "values": self.chunks}))
            try:
                ack = json.loads(await asyncio.wait_for(ws.recv(), 2))
                self.assertEqual(ack.get("_tag"), "Ack")
            except (TimeoutError, OSError):
                pass
            await ws.send(json.dumps({"_tag": "Exit", "requestId": "shell", "exit": {"_tag": "Success", "value": None}}))
        async with serve(handler, "127.0.0.1", 0) as server:
            ws_origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            client = Client(Target("mac", "Mac", http_origin, ENV), self.creds, timeout=2)
            delivery = Delivery(hook, {"Authorization": "Bearer synthetic-webhook"}, backoff=(0.0,), sleep=_no_sleep)
            listener = Listener(journal_threads(self.root / "chats"), delivery,
                                lambda thread: client.projection(thread, bounded=True),
                                "mac", ENV)
            await subscribe(client, listener.ingest, origin=ws_origin)
        accepted = delivery.sent
        self.assertEqual([body["event"] for body in accepted],
                         ["request.opened", "request.resolved", "thread.finished"])
        opened = accepted[0]
        self.assertEqual(opened["request"]["options"][0]["label"], "Ship it")
        self.assertEqual(opened["request"]["prompt"], "Which way?")
        self.assertEqual(len([body for body in accepted if body["event"] == "request.opened"]), 1)
        self.assertTrue(all(body["threadId"] == THREAD for body in accepted))
        self.assertFalse(any(body["threadId"] == OTHER for _auth, body in self.webhook))
        self.assertGreaterEqual(len(self.webhook), 4)
        self.assertEqual(self.webhook[0][1]["event_id"], opened["event_id"])
        self.assertEqual(self.webhook[1][1]["event_id"], opened["event_id"])
