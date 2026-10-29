# Send and steer messages

Use `send_to_thread` for a thread in the current parent chat's journal: one it launched with `spawn_thread`, or one it attached with `attach_thread`. The default mode depends on how the thread got there: `steer` for launched threads, `queue` for attached threads.

| Mode | Idle thread | Running thread |
| --- | --- | --- |
| `steer`, default for launched threads | Starts a new turn | Steers current work |
| `queue`, default for attached threads | Starts a new turn | Schedules a later turn |

The old `continue` mode is removed. For example:

```json
{
  "threadId": "<owned thread ID>",
  "requestKey": "review-steer-scope",
  "message": "Focus only on the parser. Leave the UI unchanged."
}
```

Add `"mode": "queue"` when the message must wait until current work finishes.

`queue` does not read the thread. It dispatches `queue_after_active` from the journal (the project id stored at spawn or attach) and does not re-check the live project. `steer` reads only that thread's shell row (`activeRunId`, `activityRunStatus`, `pendingRuntimeRequest`). If those fields are missing or the shell cannot be read, steer fails and the error tells you to pass `mode: "queue"`. Steer does not download the thread and does not switch to queue on its own. A shell row whose `projectId` differs from the journal still refuses the steer.

T3 chooses native steering or interrupt-and-restart according to the provider's capabilities. The plugin rejects steering during preparation or while an approval or question is pending. Use `answer_request` for the pending request. It never silently substitutes queue mode. Unsupported steering remains an error or an unconfirmed operation requiring recovery.

On servers advertising `serverResolvedCommandContext`, the plugin sends `deliveryIntent: "steer"` so T3 resolves the active run under its dispatch lock. Older protocol-2 servers receive the explicit run-targeted command. If the run ends between the plugin's check and dispatch, T3 may preserve a late steer as a new turn.

## Attach an existing thread

`attach_thread` adds a thread this chat did not launch (started in T3, or by another chat) to this chat's journal:

```json
{
  "target": "mac",
  "threadId": "<existing thread ID>",
  "requestKey": "attach-review-thread"
}
```

- The plugin checks the thread on that target's shell snapshot first. A thread the active shell does not list is confirmed with the bounded snapshot. If the thread does not exist, the call fails and nothing is recorded. The full thread projection is not downloaded.
- It records an `attach` row with the thread's project. Nothing is sent to T3, and no role, grant, allowlist or message prefix is involved.
- A retry with the same `requestKey` and arguments returns the same record. A thread already in this journal (launched or attached) returns the existing record with `alreadyInJournal: true`. The same `requestKey` with different arguments is refused.
- After attaching, `send_to_thread`, `answer_request`, `read_thread`, `await_thread`, `delegation_status` and `show_delegation` work as for a launched thread, and `list_threads` marks the thread `attached: true`. A queued send does not re-read the thread. Steer still refuses when the shell row's project differs from the journal.
- Until this chat sends its own message, `read_thread` and `await_thread` report the thread's latest round (its highest-ordinal run), paged with `offset` as usual. The plugin never returns the full history. After a send, they follow this chat's own message, so two chats attached to the same thread each see their own run.

### Queue by default, steer on purpose

An attached thread usually carries someone else's work, so `send_to_thread` defaults to `queue` there: the message waits behind the active turn instead of redirecting it. Pass `"mode": "steer"` explicitly to redirect running work; it behaves exactly as on a launched thread.

The plugin never reads message content to choose a mode. That decision belongs to the caller. A common pattern: a caller whose message reports a blocking finding passes `mode: "steer"`, and everything else stays queued. For example, a review bot (Uncle Bob's Bot) whose message starts with

```text
uncle-bob: head=<sha> abiertos=<n> bloquea=si
```

(the caller's own format: `abiertos` is the number of open findings, `bloquea=si` means one of them blocks) sends that message with `mode: "steer"`, and sends its non-blocking reports (`bloquea=no`) without a mode, so they queue.

## Follow the result

The send result includes `messageId` and `operationState`. `accepted` means T3 acknowledged the command, not that the provider consumed the instructions or completed the task.

Read the same thread with `read_thread` or `await_thread`. Those reads use the bounded snapshot, so they follow the latest round and do not download the rest of the history. Steering messages join an existing run rather than replacing its initial message. The plugin follows the persisted user-message link, including a new run if T3 moves the message into a follow-up. Other active work in the thread prevents a premature completion report.

A latest queued message reports `status: "queued"`, `queuePosition`, and `queueHeld`. `queuedMessages` lists queued run IDs, message IDs, positions, and held flags. A held queue needs the user to resume it in T3. Acceptance or a held state is not completion. This plugin does not expose queue editing, cancellation, reorder, or resume controls.

For an uncertain send, repeat the identical `requestKey`, mode, and message. The journal preserves the exact command payload and identifiers across restarts. Do not generate a replacement key or switch modes as a retry. Omitted mode and explicit `steer` remain different request arguments for retry purposes.

## Answer a pending request

`answer_request` answers a pending T3 `user_input` or approval on a thread this chat launched or attached. T3 accepts that as `orchestration.dispatchCommand` with `type: "runtime-request.respond"` (`requestId` plus `answers` or `decision`). The plugin does not send `model`, `provider`, or `modelSelection`.

```json
{
  "threadId": "<owned thread ID>",
  "requestKey": "answer-scope",
  "requestId": "<pending request id>",
  "option": "Card UI only"
}
```

- **user_input:** pass `answer` (free text) or `option` (a choice label) for the first question. Both together are refused.
- **Approvals:** accept only with `user_approved: true` after the user's yes for that request. `decline_redirect` declines (`decision: "decline"`) and then queues that text as the next instruction (`message.dispatch` / `queue_after_active`). Decline does not need `user_approved`.
- **Idempotent:** the same `requestKey` and arguments replay the same command ids; a repeat is a no-op. Changed arguments on that key are refused.
- **Already resolved:** if T3 already has the request resolved (answered in the app), the tool returns `status: "already_resolved"` with `resolvedBy` and `resolvedAt` when T3 provides them, and sends nothing. A raced respond that T3 rejects is re-read the same way.

Steer still refuses while a request is pending and names `answer_request`.

## Launch permissions

New `spawn_thread` calls default to `runtimeMode: "full-access"`, even if the target configuration has a different saved default. Pass `approval-required`, `auto-accept-edits`, or `auto` explicitly for restricted launches. The plugin does not change permissions on existing threads or rewrite target configuration.

## Upstream contract

Verified read-only against `pingdotgg/t3code` commit `6524a8d43795dc543f7cfb572388cdea3662ad48`:

- [Contracts](https://github.com/pingdotgg/t3code/blob/6524a8d43795dc543f7cfb572388cdea3662ad48/packages/contracts/src/orchestrationV2.ts#L2930) define the message command and dispatch modes.
- [Command policy](https://github.com/pingdotgg/t3code/blob/6524a8d43795dc543f7cfb572388cdea3662ad48/apps/server/src/orchestration-v2/CommandPolicy.ts#L120) resolves steering intent, checks capabilities, and chooses native steering or interrupt-and-restart.
- [Orchestrator](https://github.com/pingdotgg/t3code/blob/6524a8d43795dc543f7cfb572388cdea3662ad48/apps/server/src/orchestration-v2/Orchestrator.ts#L3780) attaches steering messages to their runs and owns the queue.
- [Runtime request command](https://github.com/pingdotgg/t3code/blob/main/packages/contracts/src/orchestrationV2.ts) defines `runtime-request.respond` (`requestId`, optional `decision` / `answers` / `feedback`). Repeating the same command returns its receipt without posting twice ([provider notes](https://github.com/pingdotgg/t3code/blob/main/docs/internals/providers.md)).

The plugin does not emulate a local queue or modify T3. Tests use isolated fixtures of the published shapes; no live thread messages are sent during verification.

## Snapshot reads

Verified read-only against `pingdotgg/t3code` commit `fd1063ba7c452e2a938484277235afebf0639119`:

- [HTTP routes](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/packages/contracts/src/environmentHttp.ts#L678) define `GET /api/orchestration/shell`, `GET /api/orchestration/threads/:threadId` (the full projection), and `GET /api/orchestration/threads/:threadId/bounded`.
- [Shell thread](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/packages/contracts/src/orchestrationV2.ts#L1809) carries `projectId`, `activeRunId`, `activityRunStatus`, and `pendingRuntimeRequest`. Message bodies are not on the shell row ([wire comment](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/apps/server/src/orchestration-v2/ProjectionStore.ts#L1618)).
- [Bounded handler](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/apps/server/src/orchestration-v2/http.ts#L206) loads a window of recent turns ([10 user turns, 75 items, 1 MiB](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/apps/server/src/orchestration-v2/threadHistoryPaging.ts#L13)) and still returns a `projection`. Live and queued runs stay in that window ([run query](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/apps/server/src/orchestration-v2/ProjectionStore.ts#L3183)).
- The active shell response leaves `archivedThreads` empty ([buildActiveShellSnapshot](https://github.com/pingdotgg/t3code/blob/fd1063ba7c452e2a938484277235afebf0639119/apps/server/src/orchestration-v2/ShellStream.ts#L63)). Attach confirms a thread missing from that list with the bounded snapshot. Steer does not: without the shell activity fields it fails and suggests queue. There is no per-thread shell HTTP route; `getThreadShell` is internal. Sending never calls `GET /api/orchestration/threads/:threadId` or `/bounded`.
