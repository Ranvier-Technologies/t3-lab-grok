import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from client import AuthenticationRequired, MutationUnknown, Target, save_target
from engine import Engine
from journal import Journal
from test_core import ENV, OWNER, OTHER, repo


def shell_thread(thread_id, projection):
    """Shell row derived from a fixture projection, matching the fields the engine reads."""
    thread = projection.get("thread") or {}
    runs = projection.get("runs") or []
    active = [run for run in runs if run.get("status") in {"preparing", "starting", "running", "waiting"}]
    run = max(active, key=lambda item: item.get("ordinal", 0), default=None)
    pending = None
    if run is not None:
        nodes = {node.get("id") for node in projection.get("nodes", []) if node.get("runId") == run.get("id")}
        pending = next((request for request in projection.get("runtimeRequests", [])
                        if request.get("nodeId") in nodes and request.get("status") == "pending"), None)
    status = run.get("status") if run else None
    return {"id": thread.get("id") or thread_id, "projectId": thread.get("projectId"), "title": thread.get("title"),
            "modelSelection": thread.get("modelSelection"), "runtimeMode": thread.get("runtimeMode"),
            "worktreePath": thread.get("worktreePath"), "activityRunStatus": status,
            "activeRunId": run.get("id") if status in {"preparing", "starting", "running"} else None,
            "pendingRuntimeRequest": None if pending is None else {"id": pending.get("id"), "kind": pending.get("kind"),
                                                                   "createdAt": pending.get("createdAt")},
            "pendingBackgroundTasks": [], "pullRequests": thread.get("pullRequests"),
            "linkedPullRequest": thread.get("linkedPullRequest"), "branchPullRequest": thread.get("branchPullRequest")}


class FakeClient:
    projects = []
    calls = []
    projections = {}
    lose_before_commit = False
    lose_after_commit = False
    provider_calls = 0
    provider_error = None

    def __init__(self, target, credentials):
        self.target = target

    async def public_metadata(self):
        return {"environmentId": self.target.environment_id, "orchestrationProtocolVersion": 2}

    async def shell(self):
        return {"projects": self.projects, "threads": [shell_thread(thread_id, projection) for thread_id, projection in self.projections.items()]}

    async def providers(self):
        FakeClient.provider_calls += 1
        if self.provider_error:
            raise self.provider_error
        return [{"instanceId": "claudeAgent", "models": ["test-model"], "ready": True, "displayName": "Claude", "driver": "claudeAgent"}]

    async def projection(self, thread_id, *, bounded=False):
        self.calls.append(("bounded" if bounded else "projection", thread_id))
        if not bounded:
            raise AssertionError("The full thread projection must not be downloaded.")
        return copy.deepcopy(self.projections[thread_id])

    async def rpc(self, name, payload):
        self.calls.append((name, copy.deepcopy(payload)))
        if name == "projects.ensureScratch":
            self.projects.append({"id": "scratch-fixture", "title": "No project", "workspaceRoot": "/home/box/.t3/scratch"})
            return {"projectId": "scratch-fixture"}
        if self.lose_before_commit:
            raise MutationUnknown("Synthetic connection loss")
        thread_id = payload["threadId"]
        if name == "orchestration.launchThread":
            self.projections[thread_id] = {"thread": {"id": thread_id, "projectId": payload["projectId"], "runtimeMode": payload["runtimeMode"], "modelSelection": payload["modelSelection"]}, "runs": [], "messages": []}
            message = payload["initialMessage"]["messageId"]
            text = "First reply"
        else:
            message = payload["messageId"]
            text = "Second reply"
        projection = self.projections[thread_id]
        ordinal = len(projection["runs"]) + 1
        run = {"id": "r" + str(ordinal), "ordinal": ordinal, "userMessageId": message, "status": "completed"}
        projection["runs"].append(run)
        projection["messages"].append({"role": "assistant", "runId": run["id"], "text": text})
        if self.lose_after_commit:
            raise MutationUnknown("Synthetic lost acknowledgment")
        return {"threadId": thread_id, "sequence": ordinal}


class Operations(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = repo(self.root / "repo")
        self.config = self.root / "config"
        self.state = self.root / "state"
        save_target(self.config, Target("mac", "Mac", "http://127.0.0.1:3773", ENV, runtime_mode="approval-required"))
        FakeClient.projects = [{"id": "p1", "workspaceRoot": str(self.repo), "title": "Repo"}]
        FakeClient.calls, FakeClient.projections = [], {}
        FakeClient.lose_before_commit = FakeClient.lose_after_commit = False
        FakeClient.provider_calls, FakeClient.provider_error = 0, None
        self.enterContext(patch("engine.Client", FakeClient))
        self.arguments = {"requestKey": "review", "checkout": str(self.repo), "workspace": "shared", "prompt": "Read only", "title": "Review", "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}}
        self.engine = Engine(self.config, self.state)

    async def launch(self, owner=OWNER, **changed):
        result = await self.engine.call("spawn_thread", {**self.arguments, **changed}, owner)
        self.engine.drivers.clear()  # the inline handoff digest warms the driver cache; driver tests start cold
        return result


    async def test_spawn_returns_the_handoff_digest_and_resolved_project(self):
        launched = await self.launch()
        self.assertEqual(launched["project"], {"id": "p1", "title": "Repo", "resolvedBy": "git"})
        self.assertNotIn("warning", launched)
        status = await self.engine.call("delegation_status", {"threadIds": [launched["threadId"]], "moment": "handoff"}, OWNER)
        self.assertEqual(launched["digest"], status["digest"])
        self.assertIn("**#1 ·", launched["digest"])
        replay = await self.launch()
        self.assertEqual((replay["threadId"], replay["project"]), (launched["threadId"], launched["project"]))

    async def test_status_spans_several_environments_with_one_section_each(self):
        other_env = "00000000-0000-4000-8000-000000000000"
        save_target(self.config, Target("lab", "Lab", "https://lab.example.test", other_env, kind="remote"))
        FakeClient.projects.append({"id": "scratch-fixture", "title": "No project", "workspaceRoot": "/srv/fixture/.t3/scratch"})
        first = await self.launch()
        second = await self.engine.call("spawn_thread", {"target": "lab", "requestKey": "lab-1", "workspace": "shared", "prompt": "OK",
                                                         "modelSelection": {"instanceId": "claudeAgent", "model": "test-model"}}, OWNER)
        status = await self.engine.call("delegation_status", {"threadIds": [first["threadId"], second["threadId"]], "moment": "check-in"}, OWNER)
        sections = status["digest"].split("\n\n")
        self.assertEqual(len(sections), 2)
        self.assertIn("· mac ·", sections[0])
        self.assertIn("· lab ·", sections[1])
        self.assertEqual([row["n"] for row in status["rows"]], [1, 2])

    async def test_read_keeps_the_head_and_pages_with_offset(self):
        launched = await self.launch()
        text = "".join(chr(97 + index % 26) for index in range(250))
        FakeClient.projections[launched["threadId"]]["messages"][-1]["text"] = text
        head = await self.engine.call("read_thread", {"threadId": launched["threadId"], "maxChars": 100}, OWNER)
        self.assertEqual((head["lastAssistantMessage"], head["truncated"], head["totalChars"], head["offset"]), (text[:100], True, 250, 0))
        tail = await self.engine.call("read_thread", {"threadId": launched["threadId"], "maxChars": 100, "offset": 200}, OWNER)
        self.assertEqual((tail["lastAssistantMessage"], tail["truncated"]), (text[200:], True))
        whole = await self.engine.call("read_thread", {"threadId": launched["threadId"], "maxChars": 1000}, OWNER)
        self.assertEqual((whole["lastAssistantMessage"], whole["truncated"]), (text, False))
    async def test_repeated_launch_returns_saved_thread_without_redispatch(self):
        first = await self.launch()
        second = await Engine(self.config, self.state).call("spawn_thread", self.arguments, OWNER)
        self.assertEqual(first["threadId"], second["threadId"])
        self.assertEqual(len([call for call in FakeClient.calls if call[0] == "orchestration.launchThread"]), 1)

    async def test_two_conversations_never_use_each_others_registry(self):
        first = await self.launch()
        second = await self.launch(owner=OTHER)
        self.assertNotEqual(first["threadId"], second["threadId"])
        before = list(FakeClient.calls)
        with self.assertRaises(ValueError):
            await self.engine.call("read_thread", {"threadId": first["threadId"]}, OTHER)
        self.assertEqual(FakeClient.calls, before)

    async def test_a_lost_reply_is_reconciled_by_the_exact_message_run(self):
        FakeClient.lose_after_commit = True
        result = await self.launch()
        self.assertEqual(result["operationState"], "unknown")
        FakeClient.lose_after_commit = False
        observed = await self.engine.call("read_thread", {"threadId": result["threadId"]}, OWNER)
        self.assertEqual(observed["lastAssistantMessage"], "First reply")
        self.assertEqual(Journal(self.state, OWNER).latest(result["threadId"])["state"], "accepted")
        await self.launch()
        self.assertEqual(len([call for call in FakeClient.calls if call[0] == "orchestration.launchThread"]), 1)

    async def test_failed_send_hides_old_answer_and_reuses_ids_on_retry(self):
        launch = await self.launch()
        FakeClient.lose_before_commit = True
        args = {"threadId": launch["threadId"], "requestKey": "round-two", "message": "Second round"}
        unknown = await self.engine.call("send_to_thread", args, OWNER)
        self.assertEqual(unknown["operationState"], "unknown")
        read = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertIsNone(read["lastAssistantMessage"])
        self.assertEqual(read["status"], "unknown")
        FakeClient.lose_before_commit = False
        sent = await self.engine.call("send_to_thread", args, OWNER)
        self.assertEqual(sent["operationState"], "accepted")
        calls = [call[1] for call in FakeClient.calls if call[0] == "orchestration.dispatchCommand"]
        self.assertEqual(calls[0], calls[1])
        read = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertEqual(read["lastAssistantMessage"], "Second reply")

    async def test_validation_rejects_foreign_checkout_and_unknown_model_before_mutation(self):
        other = repo(self.root / "other")
        for changes in ({"checkout": str(other), "projectId": "p1"}, {"modelSelection": {"instanceId": "claudeAgent", "model": "not-a-model"}}):
            with self.assertRaises(ValueError):
                await self.launch(**changes)
        self.assertFalse(any(call[0] == "orchestration.launchThread" for call in FakeClient.calls))
        self.assertEqual(Journal(self.state, OWNER).threads(), [])

    async def test_failed_storage_sends_no_operation(self):
        blocked = self.root / "blocked"
        blocked.write_text("not a directory")
        with self.assertRaises(OSError):
            await Engine(self.config, blocked).call("spawn_thread", self.arguments, OWNER)
        self.assertFalse(any(call[0] == "orchestration.launchThread" for call in FakeClient.calls))

    async def test_discovery_never_creates_projects(self):
        FakeClient.projects = []
        await self.engine.call("list_providers", {}, OWNER)
        self.assertEqual(FakeClient.calls, [])
        launched = await self.launch()
        # With no matching project, a spawn asks T3 for its scratch project instead of creating one.
        self.assertEqual([call[0] for call in FakeClient.calls][:2], ["projects.ensureScratch", "orchestration.launchThread"])
        self.assertEqual((launched["project"]["resolvedBy"], launched["project"]["id"]), ("scratch", None))

    async def test_await_budget_includes_a_slow_projection_read(self):
        launch = await self.launch()
        original = FakeClient.projection
        async def slow(client, thread_id, *, bounded=False):
            await asyncio.sleep(2)
            return await original(client, thread_id, bounded=bounded)
        with patch.object(FakeClient, "projection", slow):
            async with asyncio.timeout(1.4):
                observed = await self.engine.call("await_thread", {"threadId": launch["threadId"], "timeoutSeconds": 1}, OWNER)
        self.assertFalse(observed["settled"])
        self.assertTrue(observed["timedOut"])

    async def test_full_access_is_default_and_explicit_runtime_overrides_it(self):
        await self.launch()
        await self.launch(requestKey="restricted", runtimeMode="approval-required")
        modes = [call[1]["runtimeMode"] for call in FakeClient.calls if call[0] == "orchestration.launchThread"]
        self.assertEqual(modes, ["full-access", "approval-required"])

    async def test_optional_shell_failure_does_not_erase_a_valid_response(self):
        launch = await self.launch()
        async def unavailable(client):
            raise OSError("Synthetic shell outage")
        with patch.object(FakeClient, "shell", unavailable):
            read = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertEqual(read["lastAssistantMessage"], "First reply")
        self.assertEqual(read["status"], "completed")
        self.assertIsNotNone(read["observedAt"])

    async def test_queue_send_makes_no_client_read(self):
        launch = await self.launch()
        reads = []

        async def shell(client):
            reads.append("shell")
            return await FakeClient.shell(client)

        async def projection(client, thread_id, *, bounded=False):
            reads.append("bounded" if bounded else "projection")
            raise AssertionError("A queue send must not read the thread.")

        with patch.object(FakeClient, "shell", shell), patch.object(FakeClient, "projection", projection):
            sent = await self.engine.call("send_to_thread", {
                "threadId": launch["threadId"], "requestKey": "queue-send", "message": "Continue", "mode": "queue"}, OWNER)
        self.assertEqual(sent["operationState"], "accepted")
        self.assertEqual(reads, [])
        dispatch = next(payload for name, payload in FakeClient.calls if name == "orchestration.dispatchCommand")
        self.assertEqual(dispatch["dispatchMode"], {"type": "queue_after_active"})

    async def test_steer_refuses_when_the_shell_cannot_be_read(self):
        launch = await self.launch()

        async def unavailable(client):
            raise OSError("Synthetic shell outage")

        async def projection(client, thread_id, *, bounded=False):
            raise AssertionError("Steer must not fall back to a thread snapshot.")

        with patch.object(FakeClient, "shell", unavailable), patch.object(FakeClient, "projection", projection):
            with self.assertRaisesRegex(ValueError, "mode queue"):
                await self.engine.call("send_to_thread", {
                    "threadId": launch["threadId"], "requestKey": "steer-down", "message": "Continue"}, OWNER)
        self.assertFalse(any(name == "orchestration.dispatchCommand" for name, _ in FakeClient.calls))

    async def test_status_can_mix_owned_ids_outside_the_list_window(self):
        launches = [await self.launch(requestKey="request-" + str(number)) for number in range(101)]
        ids = [launches[0]["threadId"], launches[-1]["threadId"]]
        content = await self.engine.call("delegation_status", {"threadIds": ids, "moment": "wrap-up"}, OWNER)
        self.assertEqual([row["threadId"] for row in content["rows"]], ids)

    async def test_rows_carry_the_driver_resolved_once_per_instance(self):
        launch = await self.launch()
        FakeClient.provider_calls = 0
        first = await self.engine.call("delegation_status", {"threadIds": [launch["threadId"]], "moment": "check-in"}, OWNER)
        self.assertEqual(first["rows"][0]["driver"], "claudeAgent")
        self.assertEqual(first["rows"][0]["provider"], "claudeAgent")
        self.assertEqual(first["rows"][0]["excerpt"], "First reply")
        second = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertEqual(second["driver"], "claudeAgent")
        self.assertEqual(FakeClient.provider_calls, 1)

    async def test_a_providers_failure_leaves_the_driver_empty_without_failing_the_read(self):
        launch = await self.launch()
        for error in (AuthenticationRequired("expired"), ValueError("metadata"), OSError("down"), TimeoutError()):
            with self.subTest(error=type(error).__name__):
                FakeClient.provider_error = error
                observed = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
                self.assertIsNone(observed["driver"])
                self.assertEqual(observed["lastAssistantMessage"], "First reply")

    async def test_an_unreachable_server_adds_no_providers_call(self):
        launch = await self.launch()
        FakeClient.provider_calls = 0
        async def down(client, thread_id, *, bounded=False):
            raise OSError("down")
        with patch.object(FakeClient, "projection", down):
            observed = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertIsNone(observed["observedAt"])
        self.assertIsNone(observed["driver"])
        self.assertEqual(FakeClient.provider_calls, 0)

    async def test_a_confirmed_missing_instance_is_cached_but_errors_stay_retryable(self):
        launch = await self.launch()
        FakeClient.provider_calls = 0
        FakeClient.provider_error = OSError("down")
        await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        FakeClient.provider_error = None
        async def other(client):
            FakeClient.provider_calls += 1
            return [{"instanceId": "someoneElse", "driver": "codex", "models": [], "ready": True}]
        with patch.object(FakeClient, "providers", other):
            for _ in range(3):
                observed = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
                self.assertIsNone(observed["driver"])
        self.assertEqual(FakeClient.provider_calls, 2, "one failed call retried once, then the absence is cached")

    async def test_an_instance_missing_from_the_config_has_no_driver(self):
        launch = await self.launch()
        async def other(client):
            return [{"instanceId": "grok_og", "driver": "grok", "models": [], "ready": True, "displayName": "Grok"}]
        with patch.object(FakeClient, "providers", other):
            observed = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertIsNone(observed["driver"])
        self.assertEqual(observed["provider"], "claudeAgent")

    async def test_a_mutation_without_auth_keeps_ids_and_explains_repair(self):
        async def denied(client, name, payload):
            raise AuthenticationRequired("expired")
        with patch.object(FakeClient, "rpc", denied):
            unknown = await self.launch()
        self.assertEqual(unknown["operationState"], "unknown")
        self.assertIn("setup.py", unknown["instruction"])
        recovered = await self.launch()
        self.assertEqual(recovered["threadId"], unknown["threadId"])
        self.assertEqual(recovered["commandId"], unknown["commandId"])

    async def test_unavailable_status_has_no_fabricated_observation_time(self):
        launch = await self.launch()
        async def unavailable(client, thread, *, bounded=False):
            raise OSError("Synthetic outage")
        with patch.object(FakeClient, "projection", unavailable):
            content = await self.engine.call("delegation_status", {"threadIds": [launch["threadId"]], "moment": "update"}, OWNER)
        self.assertIsNone(content["observedAt"])
        self.assertIn("no observation yet", content["digest"])
        self.assertNotIn("seen ", content["digest"])

    async def test_repeated_unchanged_notice_is_suppressed_within_its_chat(self):
        launch = await self.launch()
        args = {"threadIds": [launch["threadId"]], "moment": "update"}
        first = await self.engine.call("delegation_status", args, OWNER)
        second = await self.engine.call("delegation_status", args, OWNER)
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        self.assertEqual(second["digest"], "No changes since the last update. Do not write anything to the user.")

    async def test_mixed_checkouts_do_not_share_a_misleading_heading(self):
        first = await self.launch()
        second = await self.launch(requestKey="other-checkout")
        FakeClient.projections[second["threadId"]]["thread"]["worktreePath"] = "/tmp/other-worktree"
        content = await self.engine.call("delegation_status", {"threadIds": [first["threadId"], second["threadId"]], "moment": "wrap-up"}, OWNER)
        self.assertNotIn("Card: expand", content["digest"])
        self.assertNotIn("tmp/other-worktree", content["digest"])
        self.assertEqual(content["digest"].count("```\nt3code://threads/"), 2)

    def waiting(self, thread_id, kind="user_input", items=None, created_at="2026-10-29T16:42:03.000Z"):
        projection = FakeClient.projections[thread_id]
        run = projection["runs"][-1]
        run["status"] = "running"
        projection["nodes"] = [{"id": "request-node", "runId": run["id"]}]
        request = {"id": "rq1", "nodeId": "request-node", "kind": kind, "status": "pending", "createdAt": created_at}
        projection["runtimeRequests"] = [request]
        projection["turnItems"] = [{"runId": run["id"], **item} for item in (items or [])]
        return projection

    async def test_status_and_card_show_a_pending_question_with_options(self):
        launch = await self.launch()
        self.waiting(launch["threadId"], "user_input", [{
            "type": "user_input_request", "requestId": "rq1", "requestKind": "user_input",
            "questions": [{"id": "scope", "header": "Scope", "question": "Which parts should switch to English?",
                           "options": [{"label": "Card UI only (Recommended)", "description": "Translate the card's own labels."},
                                       {"label": "Just reply in English", "description": "Keep the card in Spanish."}]}]}])
        status = await self.engine.call("delegation_status", {"threadIds": [launch["threadId"]], "moment": "check-in"}, OWNER)
        row = status["rows"][0]
        self.assertEqual(row["status"], "waiting_for_input")
        self.assertEqual(row["ask"]["text"], "Which parts should switch to English?")
        self.assertEqual([option["label"] for option in row["ask"]["options"]],
                         ["Card UI only (Recommended)", "Just reply in English"])
        self.assertEqual(row["ask"]["openedAt"], "2026-10-29T16:42:03.000Z")
        self.assertIn("user\\_input · Which parts should switch to English?", status["digest"])
        self.assertIn("Card UI only (Recommended) · Just reply in English", status["digest"])
        self.assertIn("opened 16:42", status["digest"])
        from domain import delegation_card
        card = delegation_card(row, "update", status["digest"])
        self.assertEqual(card["ask"], row["ask"])
        self.assertEqual(card["status"], "waiting")

    async def test_status_shows_a_pending_approval(self):
        launch = await self.launch()
        self.waiting(launch["threadId"], "command", [{
            "type": "approval_request", "requestId": "rq1", "requestKind": "command", "prompt": "touch probe.txt",
            "options": [{"decision": "accept", "label": "Allow"}, {"decision": "decline", "label": "Deny"}]}],
                    created_at="2026-10-29T17:05:00.000Z")
        status = await self.engine.call("delegation_status", {"threadIds": [launch["threadId"]], "moment": "check-in"}, OWNER)
        self.assertEqual(status["rows"][0]["status"], "waiting_for_approval")
        self.assertEqual(status["rows"][0]["ask"]["text"], "touch probe.txt")
        self.assertEqual([option["label"] for option in status["rows"][0]["ask"]["options"]], ["Allow", "Deny"])
        self.assertIn("command · ` touch probe.txt `", status["digest"])
        self.assertIn("Allow · Deny", status["digest"])

    async def test_thread_prs_reads_linked_snapshots_without_following(self):
        launch = await self.launch()
        FakeClient.projections[launch["threadId"]]["thread"]["pullRequests"] = [{
            "repository": "example/repo", "number": 13, "url": "https://github.com/example/repo/pull/13",
            "snapshot": {"state": "open", "title": "Surface pending asks", "checksState": "passing",
                         "reviewDecision": "review-required"}}]
        expected = {"repository": "example/repo", "number": 13, "state": "open", "title": "Surface pending asks",
                    "checks": "passing", "review": "review-required", "url": "https://github.com/example/repo/pull/13"}
        listed = await self.engine.call("thread_prs", {"threadIds": [launch["threadId"]]}, OWNER)
        self.assertEqual(listed, {"threads": [{"threadId": launch["threadId"], "prs": [expected]}]})
        observed = await self.engine.call("read_thread", {"threadId": launch["threadId"]}, OWNER)
        self.assertEqual(observed["prs"], [expected])
        status = await self.engine.call("delegation_status", {"threadIds": [launch["threadId"]], "moment": "check-in"}, OWNER)
        self.assertEqual(status["rows"][0]["prs"], [expected])
        self.assertNotIn("example/repo", status["digest"])
