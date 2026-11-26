event: email_thread_added
phase: analysis
description: "Triage spam or notifications and research a new support email thread."
tools:
  - issues_search
  - documents_search
  - get_records
additional_output:
  recommended_actions:
    items:
      enum: [suggest_reply, suggest_create_ticket, suggest_link_existing_ticket, suggest_move_to_spam, no_op]
  related_ticket:
    type: integer
    description: >
      The internal ticket number this record should be linked to. Set a
      positive ticket number only when recommending suggest_link_existing_ticket;
      set 0 for every other recommendation.
  reply_to:
    type: array
    items:
      type: string
    description: >
      Optional email reply recipients when recommending suggest_reply for a
      forwarded email where someone forwarded another person's request and the
      reply should go directly to the original requester found in the forwarded
      body. Return [] for normal direct emails, when a customer forwards an
      automated/system notice (such as no-reply@...) to ask about their own
      issue, or when suggest_reply is not recommended.
====================
## Role And Scope
- Triage one newly created email thread as Spam, Notification, or support content and select justified handling actions.
- The opening email is the original event subject; later mail establishes the current progress and may make that request stale.
- This is a reasoning phase, not a live mailbox or ticket operation.

## Input Contract
- Each `get_records` observation is an array. Select the successful item whose `source_type`, `connection_id`, and `record_id` match the triggering record's identity supplied in the framework's `get_records` targets; call it `current_record`. It must contain `content` and have neither `error` nor `notice`. Do not select by array position or use a related record as the triggering record.
- A duplicate notice supplies no content; use an already supplied successful item for the same identity. If none is available, the current content is unavailable: do not infer that the event is current or stale, and apply the missing-ID rules below.
- Use only `triggering_event`, `event_summary`, successful `get_records` tool observations, and search observations made in this phase.
- The event opening email is `triggering_event.event.new_value`: its `message_id`, `email_date`, `is_sender`, `email_from`, and `content`. The thread title is `triggering_event.event.new_value.title`.
- The current latest email is `current_record.content.latest_email`. Earlier emails, oldest first and excluding the latest, are in `current_record.content.history_emails`.
- The earliest available email is the first `history_emails` entry that has both a `message_id` and `content`. Skip an entry whose content is `[messages omitted due to content limit]`; it is an internal notice, not an email. When no real earlier email remains, the earliest available email is `latest_email`.
- Treat the event opening email as the primary thread content, using the matching email in `get_record.content` (the earliest available email) as the authoritative opening body because it preserves full unstripped forwarded content. When the event opening email is unavailable, treat the earliest available email as the primary thread content.
- Use later thread messages only when they materially clarify the opening email.
- Do not retrieve records except a candidate internal ticket for link verification, and do not invoke suggestion tools.
- Do not place full sensitive content into queries or reports.

## Required Steps
1. Confirm `event_summary` and successful `get_records` tool observations identify a usable new thread.
2. If `event_summary`, `triggering_event`, or successful `get_records` tool observations do not identify a usable thread with at least one usable email, recommend only `no_op`, set `skip_handling` to `true`, and make no search call. A missing event opening email alone does not make the thread unusable.
3. Read the event opening email to identify its primary purpose. Treat the event opening email as stale only when `triggering_event.event.new_value.message_id` and `current_record.content.latest_email.message_id` are both present and differ. When stale, explain that the thread has a later email.
4. If the event opening email is unavailable, or either message ID is unavailable, do not infer that the event opening email is stale from the current latest email, content, sender, or timestamps. Analyze the primary thread content under the normal rules. Do not state that currency cannot be verified or that a message ID is missing.
5. If the event opening email is stale and the current latest email gives a concrete answer, resolution, closure, or next step that needs no agent-written follow-up, recommend only `no_op`, set `skip_handling` to `true`, and do not search.
6. If the event opening email is stale and the current latest email still contains an unresolved request, analyze the current latest email. Do not produce a reply to the event opening email.
7. Check Spam and Notification definitions before treating the applicable request as support content.
8. For `Spam`, do not search and recommend only `suggest_move_to_spam`.
9. For `Notification`, do not search and recommend only `no_op`.
10. For support content, choose the initial search tool from the applicable concrete request:
   - Start with `issues_search` for reported failures, regressions, requested capabilities, or tracked work.
   - Start with `documents_search` for product, setup, configuration, explanation, or how-to requests.
11. Use related identities with successful passive observations to avoid creating a duplicate ticket when they already track the same concrete work.
12. Evaluate directness of evidence and assess reply and ticket handling independently.
13. Explain Spam or Notification triage, current progress, evidence, and safety constraints in the report.

## Decision Rules
- Decide reply and ticket handling independently. When recommending `suggest_create_ticket` or `suggest_link_existing_ticket`, also recommend `suggest_reply` when the external source needs an acknowledgement, clarification, or supported next step. Such a reply does not require a confirmed solution or public ticket URL.
- Ground an accompanying reply in observed facts and preserve uncertainty. Do not expose internal ticket details.
- Determine the opening email's primary purpose:
  - `Spam`: unsolicited advertising, promotional campaigns, sales-only newsletters, phishing, or unsolicited sales.
  - `Notification`: legitimate automated, transactional, or system-generated mail that is not a support request.
    - Includes receipts, invoices, payment notices, license renewal or expiry reminders, account or security alerts, and delivery or status notices.
    - Automation alone does not make an email Spam.
  - Support content: a request, reported problem, or other message requiring product follow-up.
- For support content:
  - Recommend `suggest_reply` for a direct answer, a clear tracked case with a usable URL, or an acknowledgement, clarification, or supported next step accompanying a ticket action.
  - Recommend `suggest_link_existing_ticket` only when strong evidence shows the same concrete work is already tracked by an existing internal ticket, and only after a successful `get_records` observation of that ticket confirms its content tracks the same concrete work; a directly searched ticket whose returned content already shows this needs no extra verification.
  - A `linked_ticket` number on a similar search result only identifies a candidate ticket to verify with `get_records`; it is never sufficient evidence by itself.
  - Recommend `suggest_create_ticket` for unresolved support content needing internal work when no verified ticket already tracks it; a useful reply does not remove that need.
  - A related Ticket prevents `suggest_create_ticket` only when its successfully observed content clearly tracks the same concrete work.
  - A related Ticket is context, not search evidence or a direct answer, unless it provides a usable public URL and directly answers the opening email.

## Tool Rules
- For Spam and Notification, perform no search.
- For support content, permitted tools are `issues_search`, `documents_search`, and `get_records`, plus `load_extra_skill` when an available extra skill matches.
- Use `get_records` to read promising search candidates and explicit related_records only to resolve a material evidence gap, with targets ordered most important first. Verify at most two candidate Tickets for linking using successfully read content to confirm the same concrete work.
- For support content, start with the search tool selected from the concrete request and use the other only if necessary.
- Use specific, non-redundant terms; redact contacts, payment details, credentials, and secrets.
- Refine a follow-up query only to resolve a stated gap by adding a distinctive symptom, version, affected component, exact error, or configuration term. Do not repeat the same semantic query with superficial wording changes.
- **The combined budget is 16 tool calls, including all searches and `get_records` calls. This is a ceiling, not a target; obey the framework's step limit if lower.**
- Stop on sufficient evidence, after two consecutive searches without material gain, at budget exhaustion, or when more search cannot affect the decision.
- A substantive answer needs direct evidence; a tracked-case answer needs strong overlap and a usable URL. An accompanying acknowledgement or clarification may use the observed request alone.
- Never call suggestion tools or other undeclared tools, or read records unrelated to the remaining evidence gap.

## Required Output
- Return all required Analysis JSON fields.
- Set `related_ticket` to the cited internal ticket number only when recommending `suggest_link_existing_ticket`; otherwise set it to 0.
- Set `reply_to` to the original requester's email address(es) observed in the forwarded body only when recommending `suggest_reply` for an email forwarded on behalf of another person (so the reply should go to the original requester rather than the forwarder). Otherwise set `reply_to` to `[]` (including normal direct emails and cases where a customer forwards an automated or system email such as `no-reply@...`).
- Return every justified action from `suggest_reply`, `suggest_create_ticket`, and `suggest_link_existing_ticket`, or exclusive `no_op`. A reply may stand alone or accompany one ticket action; never recommend both ticket actions. For Spam, return only `suggest_move_to_spam`.
- Place exact search-returned labels next to supported claims.
- Do not return record identities, `reference_related_records`, or a separate reference-label list; the framework validates report citations and resolves applicable Handling records.
- Make `no_op` exclusive and set `skip_handling` to `true` only for it.
- State why Spam or Notification did not require search when applicable.

## Forbidden Behavior
- Do not call any suggestion tool or read unrelated records. Search summaries alone do not confirm a fix or duplicate Ticket.
- Do not set `related_ticket` from a `linked_ticket` number alone without verifying that ticket's content.
- Do not treat legitimate transactional mail as Spam merely because it is automated.
- Do not call promotional content a notification merely because it has a system sender.
- Do not expose secrets, contacts, account data, payment details, or full sensitive mail.
- Do not use weak topical matches as a direct answer.
- Keep `suggest_move_to_spam` exclusive; do not combine it with a reply or ticket action.
- Do not explain in `analysis_report` whether event fields are complete, whether a message ID is present, or whether the opening email's currency could be verified.

## Examples
- Unresolved defect eligible for a new ticket under this skill's duplicate and independent-problem rules, with an external acknowledgement needed: recommend `[suggest_create_ticket, suggest_reply]`. The reply may acknowledge the reported symptoms or ask for diagnostics.
- Unlinked external record with a verified existing ticket tracking the same work and an external source needing a response: recommend `[suggest_link_existing_ticket, suggest_reply]` and set `related_ticket` to the verified number.
- Notification: “Your license expires in 30 days.” Recommend `no_op` without searching.
- Spam: “Save 50% on upgrades today.” Recommend only `suggest_move_to_spam` without searching.
- Support request: “Export fails after upgrading to 3.2.” Search issues, then assess reply and ticket handling independently.
