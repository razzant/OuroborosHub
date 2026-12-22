---
name: provider_keys
title: Provider keys
description: Account credit, key limits and provider-reported usage. A Read only OpenRouter management key adds API keys across workspaces, visible BYOK credentials and spend by provider.
version: 1.1.6
type: extension
runtime: python3
entry: plugin.py
plugin_api: "2.6"
permissions: [net, route, widget, read_settings]
env_from_settings:
  - OPENROUTER_API_KEY
  - OPENAI_API_KEY
  - OPENAI_BASE_URL
  - ANTHROPIC_API_KEY
  - DEEPSEEK_API_KEY
  - OPENAI_COMPATIBLE_API_KEY
  - OPENAI_COMPATIBLE_BASE_URL
  - OUROBOROS_CONNECTIONS
  - XAI_API_KEY
  - GEMINI_API_KEY
  - GOOGLE_API_KEY
  - OPENROUTER_ANTHROPIC_MANAGEMENT_KEY
  - OPENROUTER_MANAGEMENT_KEY
  - OPENROUTER_PERSONAL_MANAGE_KEY
  - OUROBOROS_EXTRA_CA_BUNDLE
secret_fields:
  anthropicManagementKey: OPENROUTER_ANTHROPIC_MANAGEMENT_KEY
  managementKey: OPENROUTER_MANAGEMENT_KEY
  personalManagementKey: OPENROUTER_PERSONAL_MANAGE_KEY
when_to_use: Open Widgets to compare balances and spending limits for configured API connections.
model_experience:
  what_model_sees: A local widget for the owner. No model tools or automatic context are added.
  token_effect: Only skill catalog metadata while enabled.
ui_tab:
  tab_id: keys
  title: Provider keys
  icon: "⚿"
  span: 2
  render: {kind: module, entry: widget.js, appearance: host, start: auto, span: 2}
---
# Provider keys

Open Widgets to see provider readings. Opening the card, returning to the page,
or pressing Refresh can request free provider metadata GETs. The browser sends one POST per such action. Provider Keys runs
one refresh at a time. A second tab gets `already_refreshing` and waits by reading the snapshot until the refresh finishes.
The snapshot is served from memory; GET/HEAD never starts a provider request. There is no background provider polling.
When a refresh ends before every read has, an open card looks at that snapshot up to three more times (after 4, 8 and
16 seconds, each counted from the one before) to pick up a late answer, such as an access refusal.
The host may still record extension/key-access disclosures for these routes.

The latest valid figures stay in memory while their exact binding remains
readable. The card labels age, partial refreshes, retries, and refusals of the
metadata endpoint itself. It does not inspect event logs, check inference, or
predict future spending. The key's own limit, a different effective budget
reported by the provider, and account credit are separate constraints. Account
credit is credit bought minus credit used. OpenRouter reports active grant credit
apart from it, and a grant may expire or be limited to some models or providers:
the widget does not add it, says "active grant credit not counted" and raises no
low-credit alarm while some of it is left. Provider
windows and native currencies are never added together. An organization
report shows one returned bucket, not a daily total. See Costs for Ouroboros's
own accounting.

The widget reads the following Settings through the host's grant-aware Settings API.

| Setting | Use |
| --- | --- |
| OPENROUTER_API_KEY | Read the built-in key budget and usage, and account credit where OpenRouter answers it for this key, while Ouroboros sends this key to the public OpenRouter API. |
| OPENAI_API_KEY | Read OpenAI metadata for the direct issuer, or use this key only with the active legacy compatible binding. |
| OPENAI_BASE_URL | Identify the legacy compatible endpoint and avoid sending its key to another issuer. |
| ANTHROPIC_API_KEY | Check model-list and organization usage-report access while every Ouroboros reader sends this key to the public Anthropic API. |
| DEEPSEEK_API_KEY | A granted key triggers a free live DeepSeek balance GET; the adapter is tested offline against fixtures. |
| OPENAI_COMPATIBLE_API_KEY | Read metadata only for canonical OpenRouter or OpenAI bases. |
| OPENAI_COMPATIBLE_BASE_URL | Identify the compatible service, including a configured keyless endpoint. |
| OUROBOROS_CONNECTIONS | Resolve named connections, their issuer and shared credential uses. |
| XAI_API_KEY | Read the voice key's flags and scopes. |
| GEMINI_API_KEY | Check the Gemini voice key's model-list access. |
| GOOGLE_API_KEY | If the readable Gemini voice key is absent, check this Google API key's Gemini model-list access; it is not the voice key. |
| OPENROUTER_ANTHROPIC_MANAGEMENT_KEY | Read only OpenRouter management key of the account that holds your named OpenRouter connections' keys, whatever the connections are called. |
| OPENROUTER_MANAGEMENT_KEY | Read only OpenRouter management key of the account behind the built-in `OPENROUTER_API_KEY`. |
| OPENROUTER_PERSONAL_MANAGE_KEY | Optional Read only OpenRouter management key of a standalone account, shown as "Personal BYOK account"; no configured regular key is assumed to belong to it. |
| OUROBOROS_EXTRA_CA_BUNDLE | Add certificates from the PEM file in Settings → Host computer → Advanced → Extra certificate bundle to the default HTTPS trust. The widget never shows the path. |

There is no presence-only grant for built-in credentials. The unsupported list
describes capability, not which built-in keys are configured. The widget does not
request Z.ai, MiniMax, AI/ML API, Cloud.ru or GigaChat built-in secrets. The named connections
setting is granted as a whole so built-in overrides can be checked; disabled or
unknown routes never send a request, and unsupported credentials are not retained.
The dedicated compatible base takes its paired key (or no key); it never borrows
the legacy key. Requests go to fixed provider endpoints, not to configured URLs,
and do not follow redirects. A key is read only at the issuer Ouroboros itself sends it to, as the host's
routing code answers at each read. Ouroboros 7.13.1 and later names its OpenRouter address; an earlier release is
asked for the default address of the client that sends every request and for its resolver's, and both must be the
public API. An OpenRouter address other than the public API (a regional `eu.`/`us.openrouter.ai` host included), a
built-in Anthropic key whose web search Ouroboros sends to an `ANTHROPIC_BASE_URL` other than the public API (or
that cannot be seen, in an isolated extension process; in builds before the 7.12.0 release this holds for named
Anthropic keys too), a named compatible key with a profile (a QwenCloud or Kimi Code key belongs to that service) and an address
that cannot be confirmed are named on the card and not read. Requests take the
installation's proxy settings (environment, NO_PROXY, system) unless Ouroboros itself runs this process without
proxy lookup or the host cannot be asked. The widget adds the granted PEM file to default HTTPS trust, keeping
certificate and hostname checks on. Each request, including each management page, prepares trust outside the
widget lock and checks the same job, key and path again before sending. File identity and timestamps are
checked across the reads; unreadable, empty, non-PEM or changing files stop the request. When the setting is
withheld the widget reports that it uses default certificates. There are no disk snapshots.

## OpenRouter account (management key)

A regular OpenRouter key reports only itself. A management key, created in
OpenRouter under Settings → Management keys, cannot call models; it reads the
account. Read only access is enough: the widget sends only GET requests and never
changes keys, limits or credentials. Its expiry is fixed when it is created; an
expired, invalid or under-privileged key is named as such on the card. The owner
enters it through the protected form (`showSecretHitl('provider_keys',
['anthropicManagementKey'])`, or `managementKey` for the built-in account), never
in chat. Each configured key adds one account section; the other accounts and
cards stay as before. The account of `OPENROUTER_ANTHROPIC_MANAGEMENT_KEY` takes the
names of the named OpenRouter connections whose key hashes its list holds; until one
is matched it is called by the only named connection there is, or "Named OpenRouter
connections".

`OPENROUTER_PERSONAL_MANAGE_KEY` (form field `personalManagementKey`) is optional and
belongs to a standalone account, the "Personal BYOK account": no regular key
configured here is linked to it, so its section marks no key "Used by Ouroboros",
says nothing about an unmatched configured key, and folds no card. It is listed
only once its key is readable or while Provider keys may not read it. If the key is
already saved in Settings, it needs only permission for Provider keys in Skills, not
a new entry; the protected form is for a key not saved yet.

On open or Refresh the section sends only GETs to fixed OpenRouter URLs, with no
redirects, within the same deadline and parallelism as the other readings:
`/api/v1/credits` (credit balance), `/api/v1/activity` (spend by day, model and
provider), and `/api/v1/keys` (including disabled and expired keys, paged by
offset) and `/api/v1/byok` (BYOK credentials, paged by 100). Without
`workspace_id` the last two answer for one workspace only, so each refresh lists
the account's workspaces once (`/api/v1/workspaces`, paged by 100) and reads both
lists in every workspace. The key, key hashes, masked key labels, credential and
workspace ids and workspace names never leave the route; only filtered key and
credential names are shown. A name of over 80 characters, with unprintable ones or
looking like a key reads "Name hidden"; "Unnamed key" has none. When the workspace list cannot be read (a
workspace-scoped key, 403, a timeout, an empty list) or a workspace or a later page
fails, the section keeps what it read and says which part of the account that is and why
(the list or one workspace refused, a failed connection, a time limit); a list counts as whole only when it reaches
OpenRouter's `total_count` or a final page. At most 10 pages are read per list and 1 MiB per page: a longer list
is named as capped, and Refresh does not read further (offsets shift as keys change, so no continuation is
kept). A 429 on the workspace list, keys or BYOK stops every further GET of those three for that management key,
in the same refresh and the next, until its Retry-After as OpenRouter sent it (one minute only when it names
none readable); an earlier answer never shortens it, and a new key starts unfenced. Before each
GET, a next page or workspace included, the widget checks that access is open and the same key is still saved
and granted; once it is not, no further request starts and nothing of that read is shown.

A 401 or 403 that a management key had not met before means that it may no longer see what was read earlier.
Then the widget removes that key's older readings of all four kinds, also where their own read failed, was
rate-limited or skipped, or has not ended, and says so. What the key can still read replaces them, a
Retry-After stays in force, and a refusal the key has always met (that of a workspace-scoped key) removes nothing.

BYOK credentials with `workspace_id: null` are global (not the default workspace);
they are counted once, and whether every global credential is listed is not
confirmed. A second slot of a provider (`anthropic/2`,
`amazon-bedrock/claude-on-aws`) is listed under that provider. A listed key is marked
"Used by Ouroboros" only when its `hash` equals the SHA-256 (lower-case hex) of the configured regular key, the
relationship OpenRouter documents for key hashes; the masked label is not evidence, and a list without readable
hashes leaves the match unconfirmed. The hash is computed and compared inside the route and never shown. One match
is enough for the named connections: the others may be keys of other accounts, and are called unmatched only when
the list holds none of them. A
regular key's card moves into a collapsed "also listed in the account above" group only on that match, with the
balance read and nothing of its own to add (another budget or a free-model request limit, a failed reading, a
warning beyond its limit or the balance); a key not matched is said so, never called another account. The match
belongs to the regular key it was made with and is dropped once it changes, until the next read. One management
key saved in more than one of these settings is read once and matched against the regular keys of each slot that
has any.

Windows are OpenRouter's own and are all UTC. Key fields cover the current day,
the Monday–Sunday week and the calendar month, for the keys listed at the read:
keys deleted since are not in "today". Activity covers the last 30 completed UTC
days; rows outside them are left out, windows run through the newest completed
day the report contains, and a week or month that ended earlier, or began before the
report's first day, is named by its dates. A report whose newest day is not yesterday
is shown as not current; a card left open past midnight UTC stops calling its day
"today" (a key read across midnight has no named day), names an ended week or month by its first day, shows a
daily, weekly or monthly key limit read before its reset as history without an alert (a limit whose window is
unclear also has no alert, but is not called reset), and withdraws its estimate, as it does once its spend or
BYOK reading is out of date. A section whose reading is out of date while others are fresh says when it was read,
and the account loses its green status. A clock tick that changes nothing visible keeps the drawn tree, focus and
open groups; it does not make building the rows cheaper. `usage` is OpenRouter credits spent and `byok_usage_inference` the
provider's own (BYOK) cost; they are shown side by side and never added or
subtracted.

**Estimated bonus left.** OpenRouter does not report the remainder of an upstream
subscription bonus. For an actual balance check the provider's own billing page.
If a BYOK credential's name carries an amount and a renewal day, for example
`example-key · $500 · 15` (separator `·` or `|`; day 1–31 or `DD.MM`), the widget sums
the amounts of a provider's active credentials that name both and subtracts that
provider's BYOK spend in the report since the earliest last renewal (a short month
renews on its last day). A credential without an amount or without a day is listed
as such and left out of the sum; spend through it is still subtracted. One whose state
OpenRouter does not report is not taken for active. The figure
is shown as ≈ "estimate", from key names through the report's last day, only when
every BYOK workspace was read, every credential's state is known, the report covers the whole account and reaches
yesterday, the renewal lies inside the report and the report already reaches it, the provider has one BYOK slot, and
the report has spend under a name matching it; otherwise the card says why and shows
no remainder. It assumes each key names its own bonus, does not see spend outside
OpenRouter, and uses OpenRouter's BYOK dollars, not the provider's bill; spend over
the named amount is shown as such, not as $0 left.
