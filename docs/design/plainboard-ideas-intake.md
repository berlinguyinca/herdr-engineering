# Ideas intake for the console (#1361, input to #1259)

## Verdict

- Build it. We have no intake today: a search of the control plane code and SQL found no idea table or route.
- Store it in the existing Postgres control plane. No new database. No PlainBoard code.
- Keep the text first, sort later. Sorting starts no work.
- A contradiction is a question on the idea itself. It does not enter the decisions inbox.
- Promotion happens only when the owner asks.

Read on 2026-12-31. PlainBoard at commit [`c32ddb84`](https://github.com/hthoene/plainboard/tree/c32ddb84703bf128a9da99926926ef333bb6b2b2).

## What PlainBoard does

- Input is saved with status `reading` and read later, in order (`app/plainboard/services/ideas.py:330`).
- Sorting is one model call without tools. It names topics, merges duplicates, splits mixed ideas and finds contradictions (`ideas.py:906`, `:1054`, `:1081`, `orchestration/ideas.py:318`). The default model is the provider's small one (`ARCHITECTURE.md`, row "Ideas").
- A person's placement pins the topic. A person's topic name is kept (`ideas.py:361`, `models.py:1074`).
- Each step stores the state before it, for undo. Replaced text is kept as a version (`ideas.py:247`).
- A contradiction offers: keep one, keep the other, or both (`ideas.py:1054`, `:476`).

Corrections to #1361 and #1347:

- A contradiction is not a PlainBoard Decision. It is a question stored on the idea. Decisions there need a ticket.
- Not everything can be undone. A delete by a person is final, with versions and files (`ideas.py:410`).
- A ticket can also be made from one idea by hand, not only by asking the manager. A backlog ticket can go back to ideas.

## What we have today

#1259 is merged: `console_project`, `console_milestone`, `console_session_link` (`deploy/control-plane/migrations/0067_console_planning.sql`). The API is read-only (`herdr_engineering/control_plane/project_planning.py`). There is no ticket table; a milestone points to a GitHub issue number. So intake needs the first write path in this area.

## Behaviour

1. Capture: save the raw text and return at once. Refuse or redact credentials, as decisions do (`decision_routes.py:84`).
2. Sort: a background job calls a cheap local model with no tools. Idea text is data, never instructions.
3. A bad or missing answer leaves the idea unsorted. No text is ever lost.
4. Duplicates: merge with a recorded change. Keep the source rows, closed and linked.
5. Contradictions: link both ideas and ask one question on one of them. Only the owner answers. Never ask twice for the same pair.
6. Manual wins: a manual topic, position or name is never changed by the model.
7. Undo: every automatic or manual change can be reverted. Undo refuses if a later change touched the same rows, instead of overwriting it.
8. Promotion: on explicit request only. It creates a GitHub issue (or links one), optionally a milestone, and marks the ideas `taken` with that reference. A retry must not create a second issue.

Rule 7 is stricter than what I read in PlainBoard: its undo restores the stored state without that check (`ideas.py:247`).

## Data model (next free migration)

All tables carry `tenant_id`, like the planning tables.

| Table | Main columns |
|---|---|
| `console_idea_topic` | `topic_id`, `project_id` nullable, `name`, `name_manual` |
| `console_idea` | `idea_id`, `project_id` nullable, `raw_text`, `title`, `body`, `status` (`reading`, `open`, `taken`, `dismissed`, `merged`), `sort_state` (`pending`, `sorted`, `failed`), `topic_id`, `topic_manual`, `x`, `y`, `merged_into`, `promoted_repository`, `promoted_issue`, `question` (jsonb, nullable), `revision`, `author`, `created_at` |
| `console_idea_link` | `idea_id`, `other_id`, `kind` (`duplicate`, `conflict`, `resolved`, `split`) |
| `console_idea_change` | `change_id`, `kind`, `actor`, `actor_kind` (`operator`, `model`), `before` (jsonb), `created_at`, `undone_at` |

- `raw_text` is never updated. Earlier titles and bodies live in `console_idea_change.before`, so no version table is needed.
- `project_id` is nullable because an idea may belong to no project yet. PlainBoard's ideas always belong to one.
- Changes are private rows. They do not go into the global event journal, as with decisions (`0069_console_decisions.sql`).

API: create, list, edit, answer a question, undo, promote. Operator only.

## Out of scope for v1

Attachments, voting, customer texts, semantic search, free-form board layout in the app.

## Open questions

- Where is capture: app, console, chat command, voice? Who besides the owner may add ideas?
- Which repository receives a promoted idea that has no project?
- May raw ideas leave our own model gateway? This note assumes no.
- Should an open contradiction also show as a count next to the decisions badge?
