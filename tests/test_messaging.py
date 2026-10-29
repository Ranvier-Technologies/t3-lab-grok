import copy
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mcp.shared.memory import create_connected_server_and_client_session

from client import MutationUnknown, Target, save_target
from domain import dispatch_mode_from_shell, observe, row_signature, shell_can_steer
from engine import Engine
from journal import Journal
from server import build_server
from test_core import ENV, OWNER, OTHER, repo
from test_engine import FakeClient


class SteeringClient(FakeClient):
    """Model T3's persisted steering message, without an external provider."""

    server_resolved = False

    def __init__(self, target, credentials):
        super().__init__(target, credentials)
        self.metadata = {"capabilities": {"serverResolvedCommandContext": self.server_resolved}}

    async def rpc(self, name, payload):
        if name != "orchestration.dispatchCommand" or payload["dispatchMode"]["type"] not in {"steer_active", "queue_after_active"}:
            return await super().rpc(name, payload)
        self.calls.append((name, copy.deepcopy(payload)))
        if self.lose_before_commit:
            raise MutationUnknown("Synthetic loss before commit")
        projection = self.projections[payload["threadId"]]
        message_id = payload["messageId"]
        if not any(message.get("id") == message_id for message in projection["messages"]):
            if payload["dispatchMode"]["type"] == "steer_active":
                run = next(run for run in projection["runs"] if run["id"] == payload["dispatchMode"]["targetRunId"])
            else:
                ordinal = len(projection["runs"]) + 1
                active = any(run["status"] in {"preparing", "starting", "running", "waiting"} for run in projection["runs"])
                position = sum(run["status"] == "queued" for run in projection["runs"]) + 1
                run = {"id": f"r{ordinal}", "ordinal": ordinal, "userMessageId": message_id,
                       "status": "queued" if active else "completed", "queuePosition": position if active else None}
                projection["runs"].append(run)
            projection["messages"].append({"id": message_id, "role": "user", "runId": run["id"], "text": payload["text"]})
        if self.lose_after_commit:
            raise MutationUnknown("Synthetic lost acknowledgment")
        return {"threadId": payload["threadId"], "sequence": len(self.calls)}


class Steering(unittest.IsolatedAsyncioTestCase):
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
        FakeClient.provider_calls, FakeClient.provider_error = 0, None
        SteeringClient.server_resolved = False
        self.enterContext(patch("engine.Client", SteeringClient))
        self.engine = Engine(self.config, self.state)

    async def launch(self, status="running"):
        result = await self.engine.call("spawn_thread", {
            "requestKey": "launch", "checkout": str(self.checkout), "workspace": "shared",
            "prompt": "Read only", "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"},
        }, OWNER)
        self.thread = result["threadId"]
        self.projection = FakeClient.projections[self.thread]
        self.projection["runs"][0]["status"] = status

    async def send(self, mode=None, key="send", owner=OWNER):
        arguments = {"threadId": self.thread, "requestKey": key, "message": "New instructions"}
        if mode is not None:
            arguments["mode"] = mode
        return await self.engine.call("send_to_thread", arguments, owner)

    def dispatches(self):
        return [payload for name, payload in FakeClient.calls if name == "orchestration.dispatchCommand"]

    async def test_steer_targets_active_run_and_observes_message_in_that_run(self):
        await self.launch()
        result = await self.send("steer")
        self.assertEqual(result["operationState"], "accepted")
        self.assertEqual(self.dispatches()[0]["dispatchMode"], {"type": "steer_active", "targetRunId": "r1"})
        self.assertEqual(len(self.projection["runs"]), 1)
        observed = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual((observed["status"], observed["runId"], observed["deliveryConfirmed"]), ("running", "r1", True))
        self.assertIsNone(observed["lastAssistantMessage"])

    async def test_steer_ignores_a_newer_externally_queued_run(self):
        await self.launch()
        self.projection["runs"].append({"id": "r2", "ordinal": 2, "userMessageId": "external", "status": "queued"})
        await self.send("steer")
        self.assertEqual(self.dispatches()[-1]["dispatchMode"], {"type": "steer_active", "targetRunId": "r1"})
        observed = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual((observed["runId"], observed["status"]), ("r1", "running"))

    async def test_lost_steering_ack_is_reconciled_without_redispatch(self):
        await self.launch()
        FakeClient.lose_after_commit = True
        self.assertEqual((await self.send("steer"))["operationState"], "unknown")
        FakeClient.lose_after_commit = False
        observed = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual(observed["operationState"], "accepted")
        await self.send("steer")
        self.assertEqual(len(self.dispatches()), 1)

    async def test_steer_retry_after_restart_reuses_exact_identifiers(self):
        await self.launch()
        FakeClient.lose_before_commit = True
        self.assertEqual((await self.send("steer"))["operationState"], "unknown")
        FakeClient.lose_before_commit = False
        self.engine = Engine(self.config, self.state)
        await self.send("steer")
        self.assertEqual(self.dispatches()[0], self.dispatches()[1])
        self.assertEqual(len(self.projection["runs"]), 1)
        with self.assertRaisesRegex(ValueError, "different arguments"):
            await self.send("queue")

    async def test_default_steers_running_work_and_starts_a_turn_when_idle(self):
        await self.launch()
        await self.send()
        self.assertEqual(self.dispatches()[0]["dispatchMode"], {"type": "steer_active", "targetRunId": "r1"})
        self.projection["runs"][0]["status"] = "completed"
        await self.send(key="idle")
        self.assertEqual(self.dispatches()[1]["dispatchMode"], {"type": "start_immediately"})

    async def test_steering_refuses_nonrunning_turns_and_pending_approval(self):
        await self.launch()
        for status in ("preparing", "starting", "waiting"):
            self.projection["runs"][0]["status"] = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                await self.send("steer")
        self.projection["runs"][0]["status"] = "running"
        self.projection["nodes"] = [{"id": "node-1", "runId": "r1"}]
        self.projection["runtimeRequests"] = [{"nodeId": "node-1", "status": "pending", "kind": "approval"}]
        with self.assertRaisesRegex(ValueError, "approval|input"):
            await self.send("steer")
        self.assertEqual(self.dispatches(), [])

    async def test_steering_does_not_bypass_owner_or_project_checks(self):
        await self.launch()
        with self.assertRaises(ValueError):
            await self.send("steer", owner=OTHER)
        self.projection["thread"]["projectId"] = "foreign"
        with self.assertRaisesRegex(ValueError, "project"):
            await self.send("steer")
        self.assertEqual(self.dispatches(), [])

    async def test_mcp_accepts_queue_but_rejects_removed_continue_mode(self):
        await self.launch()
        async with create_connected_server_and_client_session(build_server(self.config, self.state)) as session:
            arguments = {"threadId": self.thread, "requestKey": "queue", "message": "New instructions", "mode": "queue"}
            result = await session.call_tool("send_to_thread", arguments, meta={"threadId": OWNER})
            self.assertFalse(result.isError, result.content)
            result = await session.call_tool("send_to_thread", {**arguments, "requestKey": "bad", "mode": "continue"}, meta={"threadId": OWNER})
            self.assertTrue(result.isError)
            self.assertEqual(len(self.dispatches()), 1)

    async def test_queue_order_hold_and_completion_are_observed(self):
        await self.launch()
        await self.send("queue", key="first")
        await self.send("queue", key="second")
        self.assertEqual([payload["dispatchMode"] for payload in self.dispatches()], [{"type": "queue_after_active"}] * 2)
        observed = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual((observed["status"], observed["queuePosition"], observed["settled"]), ("queued", 2, False))
        self.assertEqual([item["position"] for item in observed["queuedMessages"]], [1, 2])
        first_signature = row_signature(observed)
        self.projection["runs"][-1]["queueHeld"] = True
        with patch("engine.asyncio.sleep", side_effect=AssertionError("held queue must return immediately")):
            held = await self.engine.call("await_thread", {"threadId": self.thread, "timeoutSeconds": 1}, OWNER)
        self.assertTrue(held["queueHeld"])
        self.assertFalse(held["settled"])
        self.assertNotEqual(first_signature, row_signature(held))
        for run in self.projection["runs"]:
            run["status"] = "completed"
        self.projection["messages"].append({"role": "assistant", "runId": "r3", "text": "Queue done"})
        done = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual((done["status"], done["lastAssistantMessage"]), ("completed", "Queue done"))

    async def test_queue_starts_when_idle_and_retry_keeps_original_ids(self):
        await self.launch("completed")
        FakeClient.lose_before_commit = True
        self.assertEqual((await self.send("queue"))["operationState"], "unknown")
        FakeClient.lose_before_commit = False
        self.engine = Engine(self.config, self.state)
        await self.send("queue")
        self.assertEqual(self.dispatches()[0], self.dispatches()[1])
        observed = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual(observed["status"], "completed")

    async def test_spawn_defaults_to_full_access_with_explicit_override(self):
        await self.launch()
        payload = next(payload for name, payload in FakeClient.calls if name == "orchestration.launchThread")
        self.assertEqual(payload["runtimeMode"], "full-access")
        await self.engine.call("spawn_thread", {"requestKey": "restricted", "checkout": str(self.checkout), "workspace": "shared",
                              "prompt": "Read only", "runtimeMode": "approval-required",
                              "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}}, OWNER)
        modes = [payload["runtimeMode"] for name, payload in FakeClient.calls if name == "orchestration.launchThread"]
        self.assertEqual(modes, ["full-access", "approval-required"])

    async def test_capable_server_resolves_steering_atomically_but_queue_stays_explicit(self):
        SteeringClient.server_resolved = True
        await self.launch()
        await self.send(key="steer")
        await self.send("queue", key="queue")
        self.assertEqual(self.dispatches()[0]["deliveryIntent"], "steer")
        self.assertNotIn("deliveryIntent", self.dispatches()[1])

    async def test_older_server_gets_explicit_dispatch_without_new_fields(self):
        await self.launch()
        await self.send()
        self.assertNotIn("deliveryIntent", self.dispatches()[0])
        self.assertEqual(self.dispatches()[0]["dispatchMode"], {"type": "steer_active", "targetRunId": "r1"})

    async def test_completed_steer_does_not_finish_thread_with_other_work_pending(self):
        await self.launch()
        await self.send("steer")
        self.projection["runs"][0]["status"] = "completed"
        self.projection["runs"].append({"id": "other", "ordinal": 2, "userMessageId": "external", "status": "queued"})
        observed = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual(observed["status"], "background")
        self.assertFalse(observed["settled"])


class SteeringObservation(unittest.TestCase):
    def test_steering_tracks_linked_message_not_a_later_unrelated_run(self):
        operation = {"thread_id": "thread", "message_id": "steering-message", "state": "accepted", "kind": "send",
                     "intent": {"dispatchMode": {"type": "steer_active", "targetRunId": "active"}}}
        projection = {"thread": {"id": "thread"}, "runs": [
            {"id": "active", "ordinal": 1, "userMessageId": "initial", "status": "completed"},
            {"id": "other", "ordinal": 2, "userMessageId": "unrelated", "status": "queued"}],
            "messages": [{"id": "steering-message", "role": "user", "runId": "active", "text": "Steer"},
                         {"role": "assistant", "runId": "active", "text": "Handled steering"}]}
        observed = observe(operation, projection)
        self.assertEqual((observed["runId"], observed["lastAssistantMessage"]), ("active", "Handled steering"))
        projection["messages"][0]["runId"] = "other"
        projection["runs"][1]["status"] = "running"
        observed = observe(operation, projection)
        self.assertEqual((observed["runId"], observed["status"]), ("other", "running"))


class AttachingClient(SteeringClient):
    """Like the real client, an unknown thread projection is a ValueError."""

    async def projection(self, thread_id, *, bounded=False):
        if thread_id not in self.projections:
            self.calls.append(("bounded" if bounded else "projection", thread_id))
            raise ValueError("T3 returned HTTP 404 from the configured origin.")
        return await super().projection(thread_id, bounded=bounded)


class Attach(unittest.IsolatedAsyncioTestCase):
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
        FakeClient.provider_calls, FakeClient.provider_error = 0, None
        SteeringClient.server_resolved = False
        self.enterContext(patch("engine.Client", AttachingClient))
        self.engine = Engine(self.config, self.state)
        # A thread this chat did not launch (started in T3 or by another chat), with one finished round.
        self.thread = str(uuid.uuid4())
        self.projection = {"thread": {"id": self.thread, "projectId": "p1", "title": "Existing work", "runtimeMode": "full-access",
                                      "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}},
                           "runs": [{"id": "r1", "ordinal": 1, "userMessageId": "external-1", "status": "completed"}],
                           "messages": [{"id": "external-1", "role": "user", "runId": "r1", "text": "Original task"},
                                        {"role": "assistant", "runId": "r1", "text": "External reply"}]}
        FakeClient.projections[self.thread] = self.projection

    async def attach(self, key="attach", owner=OWNER, thread=None, target="mac"):
        return await self.engine.call("attach_thread", {"target": target, "threadId": thread or self.thread, "requestKey": key}, owner)

    async def send(self, mode=None, key="send", owner=OWNER):
        arguments = {"threadId": self.thread, "requestKey": key, "message": "Follow-up"}
        if mode is not None:
            arguments["mode"] = mode
        return await self.engine.call("send_to_thread", arguments, owner)

    def dispatches(self):
        return [payload for name, payload in FakeClient.calls if name == "orchestration.dispatchCommand"]

    async def test_unknown_thread_fails_without_any_journal_write(self):
        missing = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "not found.*Nothing was recorded"):
            await self.attach(thread=missing)
        self.assertIn(("bounded", missing), FakeClient.calls)
        self.assertNotIn(("projection", missing), FakeClient.calls)
        journal = Journal(self.state, OWNER)
        self.assertIsNone(journal.find("attach"))
        self.assertEqual(journal.threads(), [])
        self.assertEqual((await self.engine.call("list_threads", {}, OWNER))["threads"], [])
        with self.assertRaises(ValueError):
            await self.engine.call("read_thread", {"threadId": missing}, OWNER)

    async def test_unknown_target_fails_without_any_journal_write(self):
        with self.assertRaisesRegex(ValueError, "target"):
            await self.attach(target="nowhere")
        self.assertIsNone(Journal(self.state, OWNER).find("attach"))

    async def test_attached_thread_reads_latest_round_then_send_defaults_to_queue(self):
        attached = await self.attach()
        self.assertEqual((attached["threadId"], attached["projectId"], attached["attached"], attached["alreadyInJournal"], attached["operationState"]),
                         (self.thread, "p1", True, False, "accepted"))
        self.assertFalse([name for name, _ in FakeClient.calls if name not in {"bounded"}], "attach must not send anything to T3")
        self.assertNotIn(("projection", self.thread), FakeClient.calls)
        self.assertNotIn(("bounded", self.thread), FakeClient.calls)
        read = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual((read["status"], read["runId"], read["lastAssistantMessage"], read["attached"], read["messageId"]),
                         ("completed", "r1", "External reply", True, "external-1"))
        self.assertEqual((read["title"], read["model"]), ("Existing work", "test-model"))
        self.projection["runs"][0]["status"] = "running"
        sent = await self.send()
        self.assertEqual(sent["operationState"], "accepted")
        self.assertEqual(self.dispatches()[0]["dispatchMode"], {"type": "queue_after_active"})
        self.assertNotIn("deliveryIntent", self.dispatches()[0])
        waited = await self.engine.call("await_thread", {"threadId": self.thread, "timeoutSeconds": 1}, OWNER)
        self.assertEqual((waited["status"], waited["round"], waited["messageId"]), ("queued", 2, sent["messageId"]))
        status = await self.engine.call("delegation_status", {"threadIds": [self.thread], "moment": "check-in"}, OWNER)
        self.assertEqual(status["rows"][0]["status"], "queued")
        self.assertIn("Existing work", status["digest"])
        for run in self.projection["runs"]:
            run["status"] = "completed"
        self.projection["messages"].append({"role": "assistant", "runId": "r2", "text": "Follow-up done"})
        done = await self.engine.call("await_thread", {"threadId": self.thread, "timeoutSeconds": 1}, OWNER)
        self.assertEqual((done["status"], done["runId"], done["lastAssistantMessage"]), ("completed", "r2", "Follow-up done"))

    async def test_read_pages_the_latest_round_with_offset(self):
        self.projection["messages"][-1]["text"] = "x" * 150 + "TAIL"
        await self.attach()
        head = await self.engine.call("read_thread", {"threadId": self.thread, "maxChars": 100}, OWNER)
        self.assertEqual((head["totalChars"], head["truncated"], len(head["lastAssistantMessage"])), (154, True, 100))
        tail = await self.engine.call("read_thread", {"threadId": self.thread, "maxChars": 100, "offset": 150}, OWNER)
        self.assertEqual(tail["lastAssistantMessage"], "TAIL")

    async def test_explicit_steer_works_on_an_attached_thread(self):
        await self.attach()
        self.projection["runs"][0]["status"] = "running"
        await self.send("steer")
        self.assertEqual(self.dispatches()[0]["dispatchMode"], {"type": "steer_active", "targetRunId": "r1"})
        read = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        self.assertEqual((read["runId"], read["status"]), ("r1", "running"))

    async def test_capable_server_gets_delivery_intent_only_for_explicit_steer_on_attach(self):
        SteeringClient.server_resolved = True
        await self.attach()
        self.projection["runs"][0]["status"] = "running"
        await self.send(key="default")
        await self.send("steer", key="steer")
        self.assertNotIn("deliveryIntent", self.dispatches()[0])
        self.assertEqual(self.dispatches()[1]["deliveryIntent"], "steer")

    async def test_owned_threads_keep_steer_as_default(self):
        launched = await self.engine.call("spawn_thread", {
            "requestKey": "launch", "checkout": str(self.checkout), "workspace": "shared",
            "prompt": "Read only", "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}}, OWNER)
        FakeClient.projections[launched["threadId"]]["runs"][0]["status"] = "running"
        await self.engine.call("send_to_thread", {"threadId": launched["threadId"], "requestKey": "own", "message": "Steer"}, OWNER)
        self.assertEqual(self.dispatches()[0]["dispatchMode"], {"type": "steer_active", "targetRunId": "r1"})

    async def test_reattach_is_idempotent_and_existing_threads_are_returned(self):
        first = await self.attach()
        again = await self.attach()
        self.assertEqual(first, again)
        other_key = await self.attach(key="attach-again")
        self.assertEqual((other_key["requestKey"], other_key["alreadyInJournal"], other_key["attached"]), ("attach", True, True))
        self.assertIsNone(Journal(self.state, OWNER).find("attach-again"))
        self.assertEqual(len((await self.engine.call("list_threads", {}, OWNER))["threads"]), 1)
        launched = await self.engine.call("spawn_thread", {
            "requestKey": "launch", "checkout": str(self.checkout), "workspace": "shared",
            "prompt": "Read only", "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}}, OWNER)
        own = await self.attach(key="attach-own", thread=launched["threadId"])
        self.assertEqual((own["requestKey"], own["alreadyInJournal"], own["attached"]), ("launch", True, False))

    async def test_same_request_key_with_different_arguments_is_refused(self):
        await self.attach()
        other = str(uuid.uuid4())
        FakeClient.projections[other] = {**copy.deepcopy(self.projection), "thread": {**self.projection["thread"], "id": other}}
        with self.assertRaisesRegex(ValueError, "different arguments"):
            await self.attach(thread=other)
        await self.send(key="sent")
        with self.assertRaisesRegex(ValueError, "different arguments"):
            await self.attach(key="sent")
        with self.assertRaisesRegex(ValueError, "different arguments"):
            await self.engine.call("send_to_thread", {"threadId": self.thread, "requestKey": "attach", "message": "Follow-up"}, OWNER)
        self.assertEqual([row["thread_id"] for row in Journal(self.state, OWNER).threads()], [self.thread])

    async def test_two_journals_attaching_one_thread_each_see_only_their_own_run(self):
        await self.attach(owner=OWNER)
        await self.attach(owner=OTHER)
        self.projection["runs"][0]["status"] = "running"
        mine = await self.send(key="mine", owner=OWNER)
        theirs = await self.send(key="theirs", owner=OTHER)
        self.projection["messages"] += [{"role": "assistant", "runId": "r2", "text": "Reply to mine"},
                                        {"role": "assistant", "runId": "r3", "text": "Reply to theirs"}]
        for run in self.projection["runs"]:
            run["status"] = "completed"
        own = await self.engine.call("read_thread", {"threadId": self.thread}, OWNER)
        other = await self.engine.call("read_thread", {"threadId": self.thread}, OTHER)
        self.assertEqual((own["runId"], own["messageId"], own["lastAssistantMessage"]), ("r2", mine["messageId"], "Reply to mine"))
        self.assertEqual((other["runId"], other["messageId"], other["lastAssistantMessage"]), ("r3", theirs["messageId"], "Reply to theirs"))
        self.assertEqual([row["requestKey"] for row in (await self.engine.call("list_threads", {}, OWNER))["threads"]], ["mine"])
        self.assertEqual([row["requestKey"] for row in (await self.engine.call("list_threads", {}, OTHER))["threads"]], ["theirs"])

    async def test_list_threads_flags_attached_threads(self):
        launched = await self.engine.call("spawn_thread", {
            "requestKey": "launch", "checkout": str(self.checkout), "workspace": "shared",
            "prompt": "Read only", "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}}, OWNER)
        await self.attach()
        threads = (await self.engine.call("list_threads", {}, OWNER))["threads"]
        self.assertEqual([(row["threadId"], row["attached"]) for row in threads], [(launched["threadId"], False), (self.thread, True)])

    async def test_queue_send_does_not_recheck_project_and_steer_still_does(self):
        await self.attach()
        self.projection["thread"]["projectId"] = "foreign"
        sent = await self.send()
        self.assertEqual(sent["operationState"], "accepted")
        self.assertEqual(self.dispatches()[-1]["dispatchMode"], {"type": "queue_after_active"})
        with self.assertRaisesRegex(ValueError, "different project"):
            await self.send("steer", key="steer")
        self.assertEqual(len(self.dispatches()), 1)

    async def test_other_chats_cannot_use_an_attachment_they_do_not_hold(self):
        await self.attach(owner=OWNER)
        with self.assertRaises(ValueError):
            await self.send(owner=OTHER)
        self.assertEqual(self.dispatches(), [])

    async def test_huge_thread_attach_and_send_do_not_download_the_full_projection(self):
        thread = str(uuid.uuid4())
        runs = [{"id": f"r{ordinal}", "ordinal": ordinal, "userMessageId": f"m{ordinal}", "status": "completed"}
                for ordinal in range(1, 2360)]
        runs[-1]["status"] = "running"
        FakeClient.projections[thread] = {
            "thread": {"id": thread, "projectId": "p1", "title": "Long lived", "runtimeMode": "full-access",
                       "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}},
            "runs": runs,
            "messages": [{"id": "m2359", "role": "user", "runId": "r2359", "text": "latest prompt"},
                         {"role": "assistant", "runId": "r2359", "text": "latest reply"}],
        }
        FakeClient.calls.clear()
        attached = await self.attach(thread=thread, key="attach-huge")
        self.assertEqual((attached["projectId"], attached["attached"]), ("p1", True))
        reads = []

        async def counting_shell(client):
            reads.append("shell")
            return await FakeClient.shell(client)

        async def forbidden_projection(client, thread_id, *, bounded=False):
            reads.append("bounded" if bounded else "projection")
            raise AssertionError("Sending must not download the thread.")

        with patch.object(AttachingClient, "shell", counting_shell), patch.object(AttachingClient, "projection", forbidden_projection):
            queued = await self.engine.call("send_to_thread", {"threadId": thread, "requestKey": "queue-huge", "message": "Wait"}, OWNER)
            self.assertEqual(reads, [], "queue send must make zero client reads")
            steered = await self.engine.call("send_to_thread", {
                "threadId": thread, "requestKey": "steer-huge", "message": "Now", "mode": "steer"}, OWNER)
            self.assertEqual(reads, ["shell"], "steer must touch only the shell")
        self.assertEqual(queued["operationState"], "accepted")
        self.assertEqual(self.dispatches()[-2]["dispatchMode"], {"type": "queue_after_active"})
        self.assertEqual(steered["operationState"], "accepted")
        self.assertEqual(self.dispatches()[-1]["dispatchMode"], {"type": "steer_active", "targetRunId": "r2359"})
        self.assertFalse(any(name in {"projection", "bounded"} for name, _ in FakeClient.calls))

        async def windowed(client, thread_id, *, bounded=False):
            if not bounded:
                client.calls.append(("projection", thread_id))
                raise AssertionError("The full thread projection must not be downloaded.")
            projection = await FakeClient.projection(client, thread_id, bounded=True)
            latest = max(projection["runs"], key=lambda run: run.get("ordinal", 0))
            projection["runs"] = [run for run in projection["runs"] if run.get("ordinal") == latest["ordinal"] or run.get("status") != "completed"]
            kept = {run["id"] for run in projection["runs"]}
            projection["messages"] = [message for message in projection["messages"] if message.get("runId") in kept]
            return projection

        with patch.object(AttachingClient, "projection", windowed):
            read = await self.engine.call("read_thread", {"threadId": thread}, OWNER)
            status = await self.engine.call("delegation_status", {"threadIds": [thread], "moment": "check-in"}, OWNER)
        # The steer joined the running round, so the read follows that round rather than the queued send.
        self.assertEqual((read["runId"], read["latestAssistantText"], read["status"]), ("r2359", "latest reply", "running"))
        self.assertEqual(status["rows"][0]["runId"], "r2359")
        self.assertIn("Long lived", status["digest"])
        self.assertFalse(any(name == "projection" for name, _ in FakeClient.calls))
        self.assertIn(("bounded", thread), FakeClient.calls)

    async def test_archived_thread_is_confirmed_with_the_bounded_snapshot(self):
        async def active_shell(client):
            snapshot = await FakeClient.shell(client)
            snapshot["threads"] = []
            return snapshot
        with patch.object(AttachingClient, "shell", active_shell):
            attached = await self.attach(key="attach-archived")
        self.assertEqual(attached["projectId"], "p1")
        self.assertIn(("bounded", self.thread), FakeClient.calls)
        self.assertNotIn(("projection", self.thread), FakeClient.calls)
        FakeClient.calls.clear()
        self.projection["runs"][0]["status"] = "running"

        async def no_snapshot(client, thread_id, *, bounded=False):
            raise AssertionError("Steer must not fall back to a thread snapshot.")

        with patch.object(AttachingClient, "shell", active_shell), patch.object(AttachingClient, "projection", no_snapshot):
            with self.assertRaisesRegex(ValueError, "mode queue"):
                await self.send("steer", key="steer-archived")
        self.assertEqual(self.dispatches(), [])
        queued = await self.send(key="queue-archived")
        self.assertEqual(queued["operationState"], "accepted")
        self.assertEqual(self.dispatches()[-1]["dispatchMode"], {"type": "queue_after_active"})
        self.assertNotIn(("bounded", self.thread), FakeClient.calls)
        self.assertNotIn(("projection", self.thread), FakeClient.calls)

    async def test_steer_without_shell_activity_is_refused_and_queue_does_not_read(self):
        await self.attach()
        self.projection["runs"][0]["status"] = "running"
        FakeClient.calls.clear()
        reads = []

        async def thin(client):
            reads.append("shell")
            snapshot = await FakeClient.shell(client)
            for row in snapshot["threads"]:
                row.pop("activityRunStatus", None)
                row.pop("activeRunId", None)
                row.pop("pendingRuntimeRequest", None)
            return snapshot

        async def no_snapshot(client, thread_id, *, bounded=False):
            reads.append("bounded" if bounded else "projection")
            raise AssertionError("Sending must not download the thread.")

        with patch.object(AttachingClient, "shell", thin), patch.object(AttachingClient, "projection", no_snapshot):
            with self.assertRaisesRegex(ValueError, "mode queue"):
                await self.send("steer", key="steer-thin")
            self.assertEqual(reads, ["shell"])
            reads.clear()
            queued = await self.send(key="queue-thin")
            self.assertEqual(reads, [])
        self.assertEqual(queued["operationState"], "accepted")
        self.assertEqual(self.dispatches()[-1]["dispatchMode"], {"type": "queue_after_active"})
        self.assertEqual(len(self.dispatches()), 1)
        self.assertNotIn(("projection", self.thread), FakeClient.calls)
        self.assertNotIn(("bounded", self.thread), FakeClient.calls)

    async def test_mcp_lists_and_calls_attach_thread(self):
        async with create_connected_server_and_client_session(build_server(self.config, self.state)) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            schema = tools["attach_thread"].inputSchema
            self.assertEqual(set(schema["required"]), {"target", "threadId", "requestKey"})
            self.assertNotIn("role", schema["properties"])
            self.assertFalse(tools["attach_thread"].annotations.destructiveHint)
            self.assertNotIn("default", tools["send_to_thread"].inputSchema["properties"]["mode"])
            result = await session.call_tool("attach_thread", {"target": "mac", "threadId": self.thread, "requestKey": "attach"}, meta={"threadId": OWNER})
            self.assertFalse(result.isError, result.content)
            self.assertTrue(result.structuredContent["attached"])
            missing = await session.call_tool("attach_thread", {"threadId": self.thread, "requestKey": "attach"}, meta={"threadId": OWNER})
            self.assertTrue(missing.isError)


class AttachObservation(unittest.TestCase):
    def test_attach_row_falls_back_to_the_highest_ordinal_run(self):
        operation = {"thread_id": "thread", "message_id": "placeholder", "state": "accepted", "kind": "attach", "intent": {"projectId": "p1"}}
        projection = {"thread": {"id": "thread"}, "runs": [
            {"id": "old", "ordinal": 1, "userMessageId": "m1", "status": "completed"},
            {"id": "new", "ordinal": 2, "userMessageId": "m2", "status": "running"}],
            "messages": [{"role": "assistant", "runId": "old", "text": "Old"}, {"role": "assistant", "runId": "new", "text": "Working on it."}]}
        observed = observe(operation, projection)
        self.assertEqual((observed["runId"], observed["messageId"], observed["status"], observed["latestAssistantText"]),
                         ("new", "m2", "running", "Working on it."))

    def test_attach_row_without_runs_is_unknown_and_sends_never_fall_back(self):
        operation = {"thread_id": "thread", "message_id": "placeholder", "state": "accepted", "kind": "attach", "intent": {}}
        observed = observe(operation, {"thread": {"id": "thread"}, "runs": [], "messages": []})
        self.assertEqual((observed["status"], observed["runId"], observed["messageId"]), ("unknown", None, None))
        send = {**operation, "kind": "send", "message_id": "unsent"}
        projection = {"thread": {"id": "thread"}, "runs": [{"id": "r1", "ordinal": 1, "userMessageId": "m1", "status": "completed"}], "messages": []}
        self.assertIsNone(observe(send, projection)["runId"])


class ShellPrecheck(unittest.TestCase):
    def test_shell_row_matches_dispatch_for_idle_running_waiting_and_pending(self):
        idle = {"projectId": "p1", "activityRunStatus": None, "activeRunId": None, "pendingRuntimeRequest": None}
        self.assertTrue(shell_can_steer(idle))
        self.assertEqual(dispatch_mode_from_shell("steer", idle), {"type": "start_immediately"})
        self.assertEqual(dispatch_mode_from_shell("queue", idle), {"type": "queue_after_active"})
        running = {"projectId": "p1", "activityRunStatus": "running", "activeRunId": "r9", "pendingRuntimeRequest": None}
        self.assertEqual(dispatch_mode_from_shell("steer", running), {"type": "steer_active", "targetRunId": "r9"})
        waiting = {"projectId": "p1", "activityRunStatus": "waiting", "activeRunId": None, "pendingRuntimeRequest": None}
        with self.assertRaisesRegex(ValueError, "not ready"):
            dispatch_mode_from_shell("steer", waiting)
        blocked = {**running, "pendingRuntimeRequest": {"id": "req", "kind": "approval"}}
        with self.assertRaisesRegex(ValueError, "approval|input"):
            dispatch_mode_from_shell("steer", blocked)
        self.assertFalse(shell_can_steer({"projectId": "p1"}))
        self.assertFalse(shell_can_steer({"projectId": "p1", "activityRunStatus": "running", "activeRunId": "r9"}))
        with self.assertRaisesRegex(ValueError, "not ready"):
            dispatch_mode_from_shell("steer", {"projectId": "p1", "activityRunStatus": "running", "activeRunId": None, "pendingRuntimeRequest": None})


class AttachJournal(unittest.TestCase):
    def test_attach_rows_are_accepted_and_count_as_the_threads_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory), OWNER)
            with self.assertRaisesRegex(ValueError, "thread"):
                journal.prepare("no-thread", "attach", "mac", ENV, {"projectId": "p1"}, request={})
            row = journal.prepare("attach", "attach", "mac", ENV, {"projectId": "p1"}, "thread-1", request={"threadId": "thread-1"})
            self.assertEqual((row["kind"], row["state"], row["thread_id"]), ("attach", "accepted", "thread-1"))
            self.assertEqual(journal.launch("thread-1")["request_key"], "attach")
            self.assertIsNone(journal.origin("thread-2"))
            self.assertEqual([(item["thread_id"], item["attached"]) for item in journal.threads()], [("thread-1", True)])


if __name__ == "__main__":
    unittest.main()
