import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema
from mcp.shared.memory import create_connected_server_and_client_session

from client import Target, save_target
from domain import THREAD_ID_MAX, thread_id
from engine import Engine
from journal import Journal
from server import SCHEMAS, build_server
from test_core import ENV, OWNER, repo
from test_engine import FakeClient
from test_messaging import AttachingClient, SteeringClient


FRONT = "mcp:launch:41facec14f992f5a0260551fa87a6289649bb15ce7d4fd25d1ddc164cbf5d5ef"
BUILDER = "thread:delegated-task:command%3Amcp%3A019f0aae-1111-4222-8333-444455556666%3Adelegate-task%3Aship-the-fix"
UUID = "019f0aae-1111-4222-8333-444455556666"
ACCEPTED = (UUID, "019F0AAE-1111-4222-8333-444455556666", FRONT, "mcp:launch:" + "a" * 16, "mcp:launch:" + "A" * 128, BUILDER,
            "thread:delegated-task:" + "a" * (THREAD_ID_MAX - len("thread:delegated-task:")), "thread:delegated-task:x", "thread:delegated-task:A.b_c-d:e%3A", "thread:delegated-task:..%2F")
REJECTED = ("", " ", UUID + " ", " " + UUID, UUID + "\n", FRONT + "\n", BUILDER + "\n", "019f0aae11114222833344445555666", UUID + "0",
            "mcp:launch:", "mcp:launch:" + "a" * 15, "mcp:launch:" + "a" * 129, "mcp:launch:" + "g" * 32, "mcp:launch:" + "A" * 31 + "-",
            "MCP:launch:" + "a" * 32, "mcp:launch:" + "a" * 32 + "/", "thread:delegated-task:", "THREAD:delegated-task:x",
            "thread:delegated-task:" + "a" * (THREAD_ID_MAX - len("thread:delegated-task:") + 1), "thread:delegated-task:a b", "thread:delegated-task:a\tb",
            "thread:delegated-task:a\nb", "thread:delegated-task:a\x00b", "thread:delegated-task:a/b", "thread:delegated-task:a\\b",
            "thread:delegated-task:a'b", 'thread:delegated-task:a"b', "thread:delegated-task:a;b", "thread:delegated-task:a?b", "thread:delegated-task:a#b",
            "thread:delegated-task:ä", "thread:other:x", "../" + UUID, "mcp:launch:" + "a" * 32 + "x")
THREAD_TOOLS = {"attach_thread": "threadId", "send_to_thread": "threadId", "read_thread": "threadId", "await_thread": "threadId",
                "show_delegation": "threadId", "delegation_status": "threadIds", "thread_prs": "threadIds",
                "answer_request": "threadId"}
EXTRA = {"attach_thread": {"target": "mac", "requestKey": "k"}, "send_to_thread": {"requestKey": "k", "message": "m"},
         "show_delegation": {"phase": "handoff"}, "delegation_status": {"moment": "check-in"},
         "answer_request": {"requestKey": "k", "requestId": "rq1"}}


def arguments(tool, value):
    field = THREAD_TOOLS[tool]
    return {**EXTRA.get(tool, {}), field: [value] if field == "threadIds" else value}


class ThreadIdRules(unittest.TestCase):
    def test_accepted_ids_are_kept_verbatim_except_uuid_case(self):
        for value in ACCEPTED:
            self.assertEqual(thread_id(value), value.lower() if value in (UUID, ACCEPTED[1]) else value, value)

    def test_rejected_ids_raise(self):
        for value in REJECTED:
            with self.assertRaises(ValueError, msg=repr(value)):
                thread_id(value)
        for value in (None, 7, ["x"], {"id": UUID}, b"x"):
            with self.assertRaises(ValueError):
                thread_id(value)

    def test_every_thread_tool_schema_agrees_with_the_rules(self):
        self.assertEqual({name for name, (properties, _) in SCHEMAS.items() if {"threadId", "threadIds"} & set(properties)}, set(THREAD_TOOLS))
        for tool in THREAD_TOOLS:
            properties, required = SCHEMAS[tool]
            definition = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
            for value in ACCEPTED:
                jsonschema.validate(arguments(tool, value), definition)
            for value in REJECTED:
                if value.endswith("\n") and not value.startswith("thread:delegated-task:a"):
                    continue  # Python's `$` tolerates one trailing newline; domain.thread_id (run by the engine) refuses it, see above.
                with self.assertRaises(jsonschema.ValidationError, msg=(tool, value)):
                    jsonschema.validate(arguments(tool, value), definition)

    def test_owner_and_environment_ids_stay_strict_uuids(self):
        for value in (FRONT, BUILDER, "not-a-uuid"):
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(value, SCHEMAS["read_thread"][0]["owner"])
        from journal import Journal as J
        with self.assertRaises(ValueError):
            J(Path(tempfile.gettempdir()), FRONT)
        with self.assertRaises(ValueError):
            Target("x", "X", "http://127.0.0.1:1", BUILDER)


class NonUuidThreads(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = repo(self.root / "repo")
        self.config, self.state = self.root / "config", self.root / "state"
        save_target(self.config, Target("mac", "Mac", "http://127.0.0.1:3773", ENV))
        FakeClient.projects = [{"id": "p1", "workspaceRoot": str(self.checkout), "title": "Repo"}]
        FakeClient.calls, FakeClient.projections = [], {}
        FakeClient.lose_before_commit = FakeClient.lose_after_commit = False
        SteeringClient.server_resolved = False
        self.enterContext(patch("engine.Client", AttachingClient))
        self.engine = Engine(self.config, self.state)
        for thread in (FRONT, BUILDER):
            FakeClient.projections[thread] = {
                "thread": {"id": thread, "projectId": "p1", "title": "Launched over MCP", "runtimeMode": "full-access",
                           "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}},
                "runs": [{"id": "r1", "ordinal": 1, "userMessageId": "m1", "status": "completed"}],
                "messages": [{"id": "m1", "role": "user", "runId": "r1", "text": "Task"}, {"role": "assistant", "runId": "r1", "text": "Reply for " + thread}]}

    async def test_attach_read_send_and_status_keep_the_id_verbatim(self):
        for number, thread in enumerate((FRONT, BUILDER)):
            attached = await self.engine.call("attach_thread", {"target": "mac", "threadId": thread, "requestKey": f"attach{number}"}, OWNER)
            self.assertEqual(attached["threadId"], thread)
            read = await self.engine.call("read_thread", {"threadId": thread}, OWNER)
            self.assertEqual((read["threadId"], read["lastAssistantMessage"]), (thread, "Reply for " + thread))
            sent = await self.engine.call("send_to_thread", {"threadId": thread, "requestKey": f"send{number}", "message": "Follow-up", "mode": "queue"}, OWNER)
            self.assertEqual(sent["threadId"], thread)
            status = await self.engine.call("delegation_status", {"threadIds": [thread], "moment": "check-in"}, OWNER)
            self.assertEqual([row["threadId"] for row in status["rows"]], [thread])
        dispatched = [payload for name, payload in FakeClient.calls if name == "orchestration.dispatchCommand"]
        self.assertEqual([payload["threadId"] for payload in dispatched], [FRONT, BUILDER])
        for payload in dispatched:
            self.assertNotIn("modelSelection", json.dumps(payload))
        self.assertEqual({row["threadId"] for row in (await self.engine.call("list_threads", {}, OWNER))["threads"]}, {FRONT, BUILDER})
        self.assertEqual(Journal(self.state, OWNER).latest(BUILDER)["thread_id"], BUILDER)

    async def test_uppercase_uuid_is_normalised_but_other_ids_are_not(self):
        FakeClient.projections[UUID] = {"thread": {"id": UUID, "projectId": "p1"}, "runs": [], "messages": []}
        attached = await self.engine.call("attach_thread", {"target": "mac", "threadId": UUID.upper(), "requestKey": "upper"}, OWNER)
        self.assertEqual(attached["threadId"], UUID)

    async def test_invalid_ids_are_refused_before_any_t3_call_or_journal_write(self):
        for value in ("mcp:launch:zz", BUILDER + "/x", BUILDER + " ", "thread:delegated-task:" + "a" * 300):
            with self.assertRaises(ValueError):
                await self.engine.call("attach_thread", {"target": "mac", "threadId": value, "requestKey": "bad"}, OWNER)
            with self.assertRaises(ValueError):
                await self.engine.call("delegation_status", {"threadIds": [value], "moment": "check-in"}, OWNER)
        self.assertEqual(FakeClient.calls, [])

    async def test_mcp_accepts_non_uuid_ids_and_rejects_bad_ones_at_the_schema(self):
        async with create_connected_server_and_client_session(build_server(self.config, self.state)) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            pattern = tools["attach_thread"].inputSchema["properties"]["threadId"]["pattern"]
            self.assertIn("mcp:launch:", pattern)
            ok = await session.call_tool("attach_thread", {"target": "mac", "threadId": BUILDER, "requestKey": "a"}, meta={"threadId": OWNER})
            self.assertFalse(ok.isError, ok.content)
            self.assertEqual(ok.structuredContent["threadId"], BUILDER)
            bad = await session.call_tool("read_thread", {"threadId": "thread:delegated-task:a b"}, meta={"threadId": OWNER})
            self.assertTrue(bad.isError)
