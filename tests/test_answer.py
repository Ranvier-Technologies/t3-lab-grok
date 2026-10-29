import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.shared.memory import create_connected_server_and_client_session

from client import MutationUnknown, Target, save_target
from domain import already_resolved, approval_decision, user_input_answers
from engine import Engine
from journal import Journal
from server import build_server
from test_core import ENV, OWNER, OTHER, repo
from test_engine import FakeClient
from test_messaging import SteeringClient


QUESTION = "Which parts should switch to English?"
OPTIONS = [{"label": "Card UI only", "description": "Translate the card."},
           {"label": "Just reply in English", "description": "Keep the card."}]


class AnswerClient(SteeringClient):
    """Resolve runtime-request.respond against the fixture projection."""

    async def rpc(self, name, payload):
        if name == "orchestration.dispatchCommand" and payload.get("type") == "runtime-request.respond":
            self.calls.append((name, copy.deepcopy(payload)))
            if self.lose_before_commit:
                raise MutationUnknown("Synthetic loss before commit")
            request = next((item for item in self.projections[payload["threadId"]].get("runtimeRequests") or []
                            if item.get("id") == payload["requestId"]), None)
            if request is None:
                raise MutationUnknown("Synthetic missing request")
            if request.get("status") == "pending":
                request.update(status="resolved", resolvedAt="2026-10-29T16:00:00.000Z", resolvedBy="plugin")
                if "decision" in payload:
                    request["decision"] = payload["decision"]
                if "answers" in payload:
                    request["answers"] = payload["answers"]
            if self.lose_after_commit:
                raise MutationUnknown("Synthetic lost acknowledgment")
            return {"threadId": payload["threadId"], "requestId": payload["requestId"]}
        return await super().rpc(name, payload)


class AnswerRequest(unittest.IsolatedAsyncioTestCase):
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
        self.enterContext(patch("engine.Client", AnswerClient))
        self.engine = Engine(self.config, self.state)

    async def launch(self):
        result = await self.engine.call("spawn_thread", {
            "requestKey": "launch", "checkout": str(self.checkout), "workspace": "shared",
            "prompt": "Read only", "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"},
        }, OWNER)
        self.thread = result["threadId"]
        self.projection = FakeClient.projections[self.thread]
        self.projection["runs"][0]["status"] = "running"
        return result

    def pending_input(self, request_id="rq-input"):
        self.projection["nodes"] = [{"id": "node-1", "runId": "r1"}]
        self.projection["runtimeRequests"] = [{"id": request_id, "nodeId": "node-1", "status": "pending", "kind": "user_input"}]
        self.projection["turnItems"] = [{"type": "user_input_request", "requestId": request_id, "requestKind": "user_input",
                                         "questions": [{"id": QUESTION, "header": "Scope", "question": QUESTION,
                                                        "multiSelect": False, "options": OPTIONS}]}]

    def pending_approval(self, request_id="rq-approval"):
        self.projection["nodes"] = [{"id": "node-1", "runId": "r1"}]
        self.projection["runtimeRequests"] = [{"id": request_id, "nodeId": "node-1", "status": "pending", "kind": "command"}]
        self.projection["turnItems"] = [{"type": "approval_request", "requestId": request_id, "requestKind": "command",
                                         "prompt": "ls"}]

    def responds(self):
        return [payload for name, payload in FakeClient.calls
                if name == "orchestration.dispatchCommand" and payload.get("type") == "runtime-request.respond"]

    def dispatches(self):
        return [payload for name, payload in FakeClient.calls if name == "orchestration.dispatchCommand"]

    async def answer(self, **fields):
        arguments = {"threadId": self.thread, "requestKey": fields.pop("key", "answer"),
                     "requestId": fields.pop("requestId", "rq-input")}
        arguments.update(fields)
        return await self.engine.call("answer_request", arguments, OWNER)

    async def test_user_input_option_is_sent_as_answers(self):
        await self.launch()
        self.pending_input()
        result = await self.answer(option="Card UI only")
        self.assertEqual((result["status"], result["kind"], result["operationState"], result.get("redirected")),
                         ("answered", "user_input", "accepted", False))
        self.assertNotIn("messageId", result)
        self.assertEqual(self.responds()[0]["type"], "runtime-request.respond")
        self.assertEqual(self.responds()[0]["answers"], {QUESTION: "Card UI only"})
        self.assertEqual(self.responds()[0]["requestId"], "rq-input")
        self.assertNotIn("decision", self.responds()[0])
        self.assertNotIn("modelSelection", self.responds()[0])
        self.assertEqual(self.projection["runtimeRequests"][0]["status"], "resolved")

    async def test_user_input_answer_text_is_sent(self):
        await self.launch()
        self.pending_input()
        result = await self.answer(answer="Just the labels", key="text")
        self.assertEqual(result["status"], "answered")
        self.assertEqual(self.responds()[0]["answers"], {QUESTION: "Just the labels"})

    async def test_approval_without_user_approved_is_refused(self):
        await self.launch()
        self.pending_approval()
        with self.assertRaisesRegex(ValueError, "user_approved"):
            await self.answer(requestId="rq-approval")
        with self.assertRaisesRegex(ValueError, "user_approved"):
            await self.answer(requestId="rq-approval", user_approved=False, key="denied")
        self.assertEqual(self.responds(), [])
        self.assertIsNone(Journal(self.state, OWNER).find("answer"))
        self.assertEqual(self.projection["runtimeRequests"][0]["status"], "pending")

    async def test_approval_with_user_approved_accepts(self):
        await self.launch()
        self.pending_approval()
        result = await self.answer(requestId="rq-approval", user_approved=True)
        self.assertEqual((result["status"], result["decision"], result["kind"]), ("answered", "accept", "command"))
        self.assertEqual(self.responds()[0]["decision"], "accept")
        self.assertNotIn("answers", self.responds()[0])
        self.assertEqual(self.projection["runtimeRequests"][0]["decision"], "accept")

    async def test_decline_with_redirect_declines_then_queues_the_text(self):
        await self.launch()
        self.pending_approval()
        result = await self.answer(requestId="rq-approval", decline_redirect="Skip that command and continue.")
        self.assertEqual((result["status"], result["decision"], result["redirected"]), ("answered", "decline", True))
        self.assertEqual(self.responds()[0]["decision"], "decline")
        follow = [payload for payload in self.dispatches() if payload.get("type") == "message.dispatch"]
        self.assertEqual(len(follow), 1)
        self.assertEqual(follow[0]["text"], "Skip that command and continue.")
        self.assertEqual(follow[0]["dispatchMode"], {"type": "queue_after_active"})
        self.assertNotIn("modelSelection", follow[0])
        self.assertNotIn("model", follow[0])
        self.assertEqual(result["messageId"], follow[0]["messageId"])
        self.assertEqual(self.projection["runtimeRequests"][0]["status"], "resolved")

    async def test_already_resolved_in_t3_is_not_an_error(self):
        await self.launch()
        self.pending_approval()
        self.projection["runtimeRequests"][0].update(
            status="resolved", resolvedAt="2026-10-29T12:00:00.000Z", decision="accept", resolvedBy="t3")
        result = await self.answer(requestId="rq-approval", user_approved=True)
        self.assertEqual(result["status"], "already_resolved")
        self.assertEqual((result["resolvedBy"], result["resolvedAt"], result["decision"]),
                         ("t3", "2026-10-29T12:00:00.000Z", "accept"))
        self.assertEqual(self.responds(), [])
        self.assertIsNone(Journal(self.state, OWNER).find("answer"))

    async def test_repeat_with_the_same_key_is_a_noop(self):
        await self.launch()
        self.pending_input()
        first = await self.answer(option="Card UI only")
        second = await self.answer(option="Card UI only")
        self.assertEqual(first["commandId"], second["commandId"])
        self.assertEqual(len(self.responds()), 1)
        with self.assertRaisesRegex(ValueError, "different arguments"):
            await self.answer(answer="Something else")

    async def test_lost_ack_then_retry_reuses_identifiers(self):
        await self.launch()
        self.pending_input()
        FakeClient.lose_after_commit = True
        self.assertEqual((await self.answer(option="Card UI only"))["operationState"], "unknown")
        FakeClient.lose_after_commit = False
        self.engine = Engine(self.config, self.state)
        again = await self.answer(option="Card UI only")
        self.assertEqual(again["operationState"], "accepted")
        self.assertEqual(self.responds()[0], self.responds()[1])

    async def test_answer_does_not_become_the_threads_latest_row(self):
        await self.launch()
        self.pending_input()
        await self.answer(option="Card UI only")
        journal = Journal(self.state, OWNER)
        self.assertEqual(journal.latest(self.thread)["kind"], "launch")
        self.assertEqual(journal.find("answer")["kind"], "answer")
        read = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual(read["status"], "running")

    async def test_other_chats_cannot_answer(self):
        await self.launch()
        self.pending_input()
        with self.assertRaises(ValueError):
            await self.engine.call("answer_request", {
                "threadId": self.thread, "requestKey": "other", "requestId": "rq-input", "option": "Card UI only"}, OTHER)
        self.assertEqual(self.responds(), [])

    async def test_steer_refusal_names_answer_request(self):
        await self.launch()
        self.pending_approval()
        with self.assertRaisesRegex(ValueError, "answer_request"):
            await self.engine.call("send_to_thread", {
                "threadId": self.thread, "requestKey": "steer", "message": "Go on", "mode": "steer"}, OWNER)
        self.assertEqual(self.responds(), [])

    async def test_mcp_lists_and_calls_answer_request(self):
        await self.launch()
        self.pending_input()
        async with create_connected_server_and_client_session(build_server(self.config, self.state)) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            self.assertIn("answer_request", tools)
            schema = tools["answer_request"].inputSchema
            self.assertEqual(set(schema["required"]), {"threadId", "requestKey", "requestId"})
            self.assertTrue(tools["answer_request"].annotations.destructiveHint)
            result = await session.call_tool("answer_request", {
                "threadId": self.thread, "requestKey": "mcp", "requestId": "rq-input", "option": "Card UI only",
            }, meta={"threadId": OWNER})
            self.assertFalse(result.isError, result.content)
            self.assertEqual(result.structuredContent["status"], "answered")
            self.pending_approval()
            refused = await session.call_tool("answer_request", {
                "threadId": self.thread, "requestKey": "need-gate", "requestId": "rq-approval",
            }, meta={"threadId": OWNER})
            self.assertTrue(refused.isError)
            self.assertIn("user_approved", refused.content[0].text)


class AnswerHelpers(unittest.TestCase):
    def test_user_input_option_and_text(self):
        item = {"questions": [{"id": QUESTION, "options": OPTIONS, "multiSelect": False}]}
        self.assertEqual(user_input_answers(item, option="card ui only"), {QUESTION: "Card UI only"})
        self.assertEqual(user_input_answers(item, answer="Ship the card"), {QUESTION: "Ship the card"})
        with self.assertRaisesRegex(ValueError, "answer or option"):
            user_input_answers(item)
        with self.assertRaisesRegex(ValueError, "not both"):
            user_input_answers(item, answer="x", option="Card UI only")
        with self.assertRaisesRegex(ValueError, "choices"):
            user_input_answers(item, option="No such choice")

    def test_approval_gate(self):
        self.assertEqual(approval_decision(True, None), "accept")
        self.assertEqual(approval_decision(None, "skip it"), "decline")
        with self.assertRaisesRegex(ValueError, "user_approved"):
            approval_decision(False, None)
        with self.assertRaisesRegex(ValueError, "user_approved"):
            approval_decision(None, None)
        with self.assertRaisesRegex(ValueError, "not both"):
            approval_decision(True, "skip it")

    def test_already_resolved_carries_who_and_when(self):
        data = already_resolved("thread-1", {"id": "rq-approval", "kind": "command", "status": "resolved",
                                             "resolvedAt": "2026-10-29T12:00:00.000Z", "decision": "accept"})
        self.assertEqual((data["status"], data["resolvedBy"], data["resolvedAt"], data["decision"]),
                         ("already_resolved", "t3", "2026-10-29T12:00:00.000Z", "accept"))


if __name__ == "__main__":
    unittest.main()
