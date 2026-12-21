---
name: model-router
title: Contextual model router
description: Chooses the first model of new work from your list using your rules, the request and the context you allow.
version: 0.1.0
type: extension
runtime: python3
entry: plugin.py
plugin_api: "2.8"
permissions: [model_router, ask_model, read_sources]
when_to_use: Turn it on in the model routing settings when you want the first model of each new piece of work chosen by rules you write in your own words.
model_experience:
  what_model_sees: Your evaluator receives your rules, model options, chat name, the opening request, any agent-written assignment provided with it, attachment descriptions and the context allowed by your routing settings. Nothing is added to the responding model's normal prompt.
  token_effect: One evaluator request when the opening context is enough, up to six when it asks to read more. Each call carries the evidence gathered so far and counts against the work's budget.
---

# Contextual model router

This extension adds one model router to the routing settings. You write, in your own words, which of your model options should take which kind of work. When a new piece of work starts, the router gives your rules, the starting message and the permitted context to your chosen evaluator. It can ask to read more, pick an option from your list, or leave the choice to the app.

It adds no tool, page or widget. The extension makes no network requests of its own, stores nothing and asks for no provider key.

## When it runs

Routing picks the first model of a new piece of work, and only in a place where you turned routing on. Follow-up messages to work that is already running, and a model you choose yourself, work as they always did.

## Set it up

After enabling the skill, open **Settings › Models › Model rules**. Use **Contextual model router** as the **Skill**, choose the evaluator under **Router model**, and add the **Models that may lead**. The **Default** leads on an ordinary abstention while the app still permits that recipient. Write your rules, choose what the router may read (conversation, decisions, attachment text and project notes), then save and confirm the recipients if prompted. When the router cannot run, the app may use the chat's usual model instead, subject to its recipient and Stop checks.

In a chat, open the **Model** chip and pick **By my rules**. To switch away, use that same chip to pick **Main** or a model by name.

## Write your rules

Write them as you would brief a colleague. They are read by meaning, in any language, so there is no syntax and no keyword list to learn. A rule can talk about the kind of work, the language, a person, a file, the conversation so far or something you decided earlier.

- Use the fast local model for short everyday chat. For code review, proofs or long documents use the strongest model. If I answer "yes" to a question about a task, use the model that task called for.
- Короткие бытовые вопросы отправляй на быструю локальную модель. Если я прошу разобрать код или длинный документ, выбирай самую сильную.
- 短い雑談は軽いモデルで、コードや長い資料の確認は一番強いモデルにしてください。

A short reply such as "yes" takes its meaning from what it answers, including any passage you selected, and from the surrounding conversation. If you say "go ahead" after an earlier reply that picked one of two proposals, the evaluator can ask to see which proposal that reply actually pointed to. A message you send after work started is shown beside its own linked quote and selection when available. If the option your rules call for is unavailable, the router abstains unless your rules name a fallback.

When you answer a card and that starts work, the router shows the question, terms, your choice and any comment together, with your files beside them, if decision reads are allowed. It shows the answer once, with its time and the time the work opened. An answer you give after the work started is marked as later, so it can change the work as a later message can. An ordinary Reply uses the card as context for the new message. On an open card, that context is the published question and its terms. The router reads truncated cards linked from the opening or a correction before the first evaluator call.

## How a choice is made

The router asks the evaluator to pick who should do the work. Your rules, options and quoted material use a fresh random block code per decision. The router checks the full prompt again after each read and changes the code if new material contains it. A message or file that imitates the answer format stays inside a quoted block.

Text an agent wrote for this run, such as a long objective, appears in its own block, marked as separate from your words. It is not your request.

The evaluator answers with one of three verdicts: choose an option, ask to read more, or abstain. The router accepts a choice only when all of this holds:

1. The reply is exactly one JSON object.
2. It names an option from your list that is available right now.
3. It says that the material it saw is enough to decide and gives a reason. The evaluator can misjudge whether the missing context would change the choice.

When the evaluator asks to read more, the router reads those items through the app and asks again. Each file is labelled with its position in the list the app supplied, for example 2 of 2, even when the two files have the same name. Entries whose text is unavailable still count. These are list positions, not upload timestamps. The evaluator names short handles such as S1; the router maps them to references for this work. It fetches the rest of a cut-off opening message and of its Reply target if needed before the first question. Attachment text stays unread until requested by handle.

## When it abstains

The router returns no choice when:

- the rules are empty, the work has no usable opening message, attachment or linked decision, or the app could not verify its origin;
- no option is available, or the only available option is already your normal one;
- the request uses a format this version does not know;
- the evaluator is unsure, gives a reply that fails the checks above, or names an unavailable option;
- a source is unavailable, a local read or round limit is reached, or a reply is cut off before its JSON is complete.

## Stop, permissions and repeats

Every model call and every read goes through the app, which applies your connection, spending, recipient and Stop rules. The router polls no stop state of its own.

The router passes Stop, a withdrawn permission, an unconfirmed recipient and the host's deadline back unchanged. It also passes back model failures, including a spending refusal, unavailable model or confirmed context overflow. The app decides whether work can proceed under its current rules. After an error the router makes no further model call or source read.

## What leaves your computer

The app sends your rules, the room's name and kind, the model options (names, models, availability and the app's note), the opening request and any separate agent-written assignment to the evaluator you chose. When available, the material includes author labels, timestamps, note titles and notices of missing sources. Attachment names, types and sizes can be sent even when their text is unavailable. Your read scopes govern the conversation, linked replies, decisions, project notes and attachment text. A cloud connection sends this material to its provider; choose an endpoint on this device for on-device evaluation. Routing grants do not change which original files the answering model may receive. The router logs outcome codes and counts and the type of unexpected internal errors.

## Limits

One decision can use up to 6 evaluator calls and 48 source slices. This router requests 120 seconds; the app can end it earlier. Later calls include the evidence already shown plus what was read; a stable prefix can help on connections with prompt caching. A large document can exhaust the read allowance or make the prompt larger than the evaluator's window. The router reads requested sources whole, sends no locally shortened prompt, and leaves the output limit and spending to the app. A larger-window evaluator or narrower read scopes can help with long material; available context depends on the connection.

## For developers

The router uses PluginAPI 2.8 and the three grants `model_router`, `ask_model` and `read_sources`. `plugin.py` registers `contextual_router.py` as the router `contextual`, which the app lists as `model-router:contextual`.

Wire fields from the host's public model routing contract and source reader:

- The request is a mapping with `schema` `ouroboros.model_route/1`, `rules`, `room`, `model`, `work`, `conversation`, `decisions`, `corrections`, `memory`, `memory_next`, `gaps`, `options` and `default`. Fields the router does not know are ignored.
- `model.name` and `model.context_tokens` describe the routing evaluator. The latter can be null and is not used to guess or guarantee input fit.
- `work` carries `text`, `ts`, `truncated`, `reply_to` and `attachments`, plus `objective` and possibly `objective_ref` for an agent-written assignment. The optional `reply_excerpt` is a string or null: only a supplied passage with a linked target is shown, as `REPLY_EXCERPT` beside the full target with the target's author and time. It does not issue a ref. The literal ref `work` reads the opening text. A `decisions` entry with `opening: true` supplies that opening and its recorded comment, using its own ref for further reads. On older hosts a wordless press without files uses the exact `work.reply_to` match in `decisions`. An `origin` gap makes the router abstain.
- In evaluator prompts, `position` and `total` come from the received `work.attachments` list. They are internal prompt attributes, not additional fields required from the host. The same opaque source handle stays attached to the row when its text is read.
- `conversation.rows` follow the stored timeline order and `conversation.next` is the ref of the earlier rows. Reading a conversation page returns its rows as a JSON array in `text`, lists their refs in `refs` and points to the page before it with `previous`. The router offers a row marked `has_reply: true` by its own handle even when the text is whole. In a `message` source, a single target ref in `refs` gives the recorded, permitted link. The router shows that link as `replies_to` with the target's handle and any `reply_excerpt` as a selection linked to that same handle. The evaluator can ask to read the target if needed. This uses the existing read allowance; neither the flag nor the link triggers a history scan or an automatic read of the target.
- A row, decision or correction flagged `truncated`, and every project note (only its summary is listed), is read by its own `ref`. A project note index returns its rows the same way and points on with `more`.
- Each `corrections` row may carry `reply_to` and `reply_excerpt` as `work` does: the linked target is quoted just before that `CORRECTION`, marked `replies_to_previous=true`, with any `REPLY_EXCERPT` between them. The quote uses the listed item if available; an unlisted target is read before the first question. `decisions` with `after_opening: true` are later answers. Indexed corrections and decisions are shown together by increasing `after_order`, keeping the correction with its quote. A missing index leaves its position relative to the indexed acts unknown.
- Conversation rows with the same issued ref appear once at their earliest loaded position, with one handle if readable. A matching `decisions` item supplies the question, answer and its own `truncated` flag; the work's own answer stays in the opening block. A linked target without a timeline position is a separate `REPLY_TARGET` or `DECISION out_of_page=true`. When a page issues the same ref in the timeline, the target moves to that position without a duplicate or another read. Unmarked rows stay in the app's order. An open card may be supplied inline or read as `kind: question`; neither form supplies a recorded choice. Sources of different kinds cannot share a ref.
- `read_source` returns `text` from a code point offset, `complete`, and an integer `next` or null. Assemble slices before decoding JSON. A `decision` source supplies strings `question` and `answer`, shown as the same two fields in one `DECISION` block before and after reading. A timeline row with `refs: [ref]` may supply only the answer preview; its `question` is null until read. An attachment page that is empty and lists a `gaps` item `{kind: "attachments", code: "text_unavailable", ref}` naming its own ref is a file whose bytes hold no text: it is shown with `text_available=false` and routing goes on.
- `ask_model` takes `system` and `user` messages and returns `text` and `truncated`. No output limit is passed, so the app's own limit applies. A truncated reply abstains.
- An error exposes `.code`. `stopped`, `recipient_unconfirmed`, `not_permitted` and `deadline` are raised again as they came, as are `budget`, `model_unavailable`, `failed` and `context_overflow` from `ask_model`. A source's `not_found` or `too_large` ends routing without a choice.
- The answer holds `option` and `reason` only. The evaluator is asked to use display names or descriptions in its reason. The router normalizes whitespace and shortens the reason to 240 characters without substituting words that look like handles.

The tests run offline against a stand-in for the API and never call a model:

    python -B -m unittest discover -s skills/model-router/tests

The stand-in evaluator in the tests reads the prompt and answers by a sentinel word. It shows what reached the evaluator and what the router did with the reply, and it is no model of the product's policy.
