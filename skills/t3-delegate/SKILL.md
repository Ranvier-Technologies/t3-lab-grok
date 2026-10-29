---
name: t3-delegate
description: >-
  Use when spawning, awaiting, or following up on a T3 Code Nightly thread from
  a parent chat (Cursor Agent, Grok Bot): pick target and
  project, recover by threadId/requestKey, and report settlement without
  moving the parent conversation into T3.
---

# Delegate through T3

Use this plugin's MCP tools. Keep the parent conversation in the host chat.
Do not migrate servers, extract provider credentials, or invent a native T3 parent.

`Delegation = { target, provider, model, project, runtimeMode, requestKey, threadId, settlement }`

Ownership: Hosts that pass `_meta.threadId` use it when it is a valid UUID. Cursor Agent / Grok Bot use the `T3_LAB_OWNER` environment variable (Cursor Plugin variable, set in Plugins → Configure; `mcp.json` passes `${T3_LAB_OWNER}`). **Generate your own owner UUID** for that install (or run `setup.py init`, whose private owner file is the fallback); do not invent a new UUID per call. Setup lives in `skills/t3-lab-setup`.

## Host topology (this host vs remote)

The MCP stdio server runs on **this host** (the machine that loaded the plugin), not on a remote laptop by magic.

- Prefer **remote** targets (`kind=remote`) when Nightly runs elsewhere. Their `origin` is whatever pairing wrote (HTTPS off-loopback, or a tunnel URL).
- A target with `origin` on `127.0.0.1` / `localhost` means **this host's loopback**, not another machine's.
- Reachability is transport-agnostic: DNS + TCP to the configured host:port. VPN, LAN, or a tunnel all work once the hostname resolves and the port answers. If doctor says unreachable, stop and say so.
- After `setup.py bind` / re-pair on the Nightly host, re-sync `~/.config/t3-lab/v2` to this host before trusting defaults or origins.

Run `scripts/doctor-targets.py` before the first spawn in a session (or when list/spawn fails oddly). Configured ≠ reachable.

## Launch

1. Call `list_targets`, then `list_providers` for the chosen environment. Never silently substitute provider, model, or destination.
2. Pick the project: `list_projects` shows every project on the target; pass `projectId` or `projectTitle`. If the folder is not a project yet, `add_project` with its absolute path on that machine. Naming no project runs in T3's scratch **No project**; the result's `warning` says so, so name the project whenever the task belongs to one. New launches default to `runtimeMode: "full-access"`, not the saved target mode. Pass a restricted mode explicitly when needed. Do not change existing thread permissions to match this launch default.
3. Local launches in a Git project: pass this chat's actual absolute checkout. Remote launches: pass `target`, omit checkout; they run shared at the project root. Protocol 1 is unsupported.
4. Write a complete brief (paths, goal, permissions, checks, return format). The child cannot see this conversation.
5. Stable `requestKey` per logical task. `shared` sees uncommitted work in place; `worktree` starts from last commit.
6. Launch independent tasks together. Retain every `threadId` and `requestKey`. On unconfirmed outcome, read that ID or repeat the exact requestKey — never invent a replacement thread.
7. After a successful `spawn_thread`, call `show_delegation` once with that `threadId` and `phase` `handoff`. Always paste the tool `content` (Markdown digest) as normal assistant text — never a code block — even when the host draws the iframe. Add one short line that the interactive card lives in the tool-result panel (expand `show_delegation`, like tldraw). Do not poll. Do not call `show_delegation` for update; the card polls `delegation_status`. Do not construct thread links yourself. The digest's primary link is `t3code://` (it opens the thread in the T3 app); the https web link only works in a browser already paired with T3.

## Wait and intervene

`spawn_thread` already returns the handoff `digest`; paste it instead of calling `delegation_status` again. `delegation_status` accepts threads from several targets in one call (one section per environment). Long replies from `read_thread` / `await_thread` return the head with `truncated` and `totalChars`; page with `offset`.

Await every owned child until it settles (`timeoutSeconds=45`). Timeout / queued / No data is not failure — await the same ID again; no message per await.

Settlement:
- Done for synthesis: `settled=true` and `status=completed` (plus delivery when present).
- Human pause: `waiting_for_approval` or `waiting_for_input` with `settled=true`. Quote the row's `ask` (kind, prompt, options, openedAt, requestId) from `delegation_status` or `read_thread`; the digest and card already show it. Answer with `answer_request` (same `threadId`, the pending `requestId`, a new stable `requestKey`). `user_input`: pass `answer` (text) or `option` (a choice label). Approvals: accept only with `user_approved: true` after the user's yes for that request; to decline and keep moving, pass `decline_redirect` with the next instruction. If T3 already resolved it, the result is `already_resolved` (not an error). Then await the same thread.
- Linked PRs: `thread_prs` (or the `prs` field on a read/status row) for state, checks, and review. Pull only; do not watch or follow.
- `background` means the turn ended but children still run — keep awaiting.

Use `moment=update` only for a new failure, question, approval, connection issue, or plan change. If `changed=false`, write nothing. Use `check-in` only when the user asks for status.

A paused parent chat cannot hold a T3 subscription. On the T3 host, `listen.py` POSTs `request.opened` (with options), `request.resolved`, and `thread.finished` for journaled (or `--tag`) threads to a Grok Bot webhook. When a `request.opened` arrives, answer with `answer_request`. See the README host-listener section; never print webhook secrets.

Pairing uses `setup.py` outside the chat. Never put codes/tokens in tool arguments.

## Attach an existing thread

To follow up on a thread this chat did not launch (started in T3 or by another chat), call `attach_thread` with `target`, `threadId` and a stable `requestKey`. It fails, recording nothing, if the thread is not on that target. Nothing is sent to T3. Re-attaching returns the existing record; a thread this chat already launched or attached is returned as is. Pass `threadId` exactly as T3 stores it: a UUID, `mcp:launch:<hex>`, or `thread:delegated-task:<id>` (keep `%` escapes; do not re-encode or lowercase).

After attaching, use `send_to_thread`, `answer_request`, `read_thread`, `await_thread` and `delegation_status` as for a launched thread; `list_threads` shows it with `attached: true`. Until you send, reads return the thread's latest round (page with `offset`).

On an attached thread `send_to_thread` defaults to `mode: "queue"`, so your message waits behind the work already running. Pass `mode: "steer"` explicitly only when the message must redirect that work now. The plugin never looks at message content; you decide. Pattern: when your message reports a blocking finding, steer; otherwise leave the mode out and let it queue. For example, Uncle Bob's Bot sends a message whose first line is `uncle-bob: head=<sha> abiertos=<n> bloquea=si` with `mode: "steer"`, and its `bloquea=no` reports without a mode.

## Continue and close

Follow-up on a settled thread: `send_to_thread` with the same `threadId`, a new stable `requestKey`, and a complete brief. The default starts a new turn when idle. After confirmation: "same thread, no new one created". Await the new round. Unconfirmed send must not reuse the old answer.

For a user-requested message while work is running, use `send_to_thread` with an explicit `mode`:

- `steer` is the default for threads this chat launched (`queue` is the default for attached threads, see above). It changes a running turn's instructions or starts a new turn when idle. The plugin reads only the shell row's activity for this, not the thread. If that row cannot be read, steer fails and tells you to pass `mode: "queue"`; do not retry steer against a snapshot, and do not silently switch modes. T3 may interrupt and restart the provider if native steering is unavailable. Preparation must finish first. Pending approvals/questions must be resolved with `answer_request` first; steer will refuse and name that tool.
- `queue` schedules a later turn behind active work, or starts immediately when idle. It does not read the thread. Queue acceptance is not completion. Read `queuePosition`, `queueHeld`, and `queuedMessages`; a held queue needs the user to resume it in T3.

The old `continue` mode is removed. Use only `steer` or `queue` and never silently substitute one for the other.

Retain the returned `messageId`. Acceptance is not completion or proof that the provider consumed a steering message. Observe the same thread after sending. Use a new `requestKey` for each message; retry uncertain sends with the identical key, mode, and message. The saved steering target and message IDs survive retries. Never resend as a new message to recover an unknown result.

When all settle: synthesize from artifacts first, quote each child result once. Call `show_delegation` with `phase` `wrap-up` only if no card rendered; otherwise the iframe moves to wrap-up on its own. Whenever you called `show_delegation`, paste its `content` digest as the chat trail (text-only hosts included). `delegation_status` with `moment=update` still means write nothing when `changed=false`.

## Do not

- Treat loopback targets on this host as a different machine.
- Count `waiting_for_approval` as task completion.
- Submit this plugin to a marketplace without an explicit owner ask.
