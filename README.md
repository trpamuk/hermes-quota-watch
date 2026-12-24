# Quota Watch

*Quota Watch shows how much is left on every AI subscription Hermes can route to.*

Quota Watch is a Hermes plugin that shows the live **subscription quota** of every AI provider
Hermes can route to: a page (sidebar → *Quota Watch*), a status-bar chip and a profile picker
with an **All profiles** option.

- **Page.** One header line (`<profile> · N tracked · updated HH:MM`, in the profile's
  timezone) with the Hidden toggle, profile picker and Refresh. Each provider with at least one
  numeric window is a card in a responsive grid: a large percentage for its first window, then
  one row per window (remaining %, a bar, `Resets in 4h 1m` with the absolute time on hover) and
  a collapsed *Details* list. Providers with no numeric window (unavailable, no quota API, or
  nothing reported) are listed compactly under **No live quota** with the reason.
- **Colours** follow the remaining percentage as displayed: **0% red, 1–30% orange, above 30%
  green**, on percentages, bars and the chip dot.
- **Status-bar chip.** AUTO (default) shows the worst remaining window across visible
  providers; **pin** a provider on its card (pin icon, visible on card hover/focus) to show that
  provider's first window instead (the session window for Claude/Codex). Click the pinned card's
  icon again to return to Auto. The chip's dot uses the colours above; a retained value after a
  failed refresh gets a neutral dot and *(stale)*.

Scope is deliberately narrow: **quota windows only** — provider, plan, window name,
% remaining, reset countdown. No token counting, no cost estimates, no period filters.

## Origin

Quota Watch is a fork of [lvabarajithan/hermes-ai-usage-tracker](https://github.com/lvabarajithan/hermes-ai-usage-tracker)
(MIT; the original copyright notice is kept in `LICENSE`). Upstream is no longer maintained,
so the fork now lives on under its own name. Compared with upstream, Quota Watch adds or changes:

- **Claude Code subscription provider** (`claude-subscription-directsdk-experimental`),
  read through the provider plugin's `/usage` hook.
- **Probes bind the profile's secret scope**, so they work on multiplexing gateways
  (fixes upstream issue #2); the Nous probe keeps that scope in its timeout worker too.
- **Chip pinned to a provider** shows that provider's first (session) window.
- **Stale chip** after a failed refresh (upstream PR #7 by Rybi87).
- **Times in the profile's timezone** instead of a hardcoded IST (upstream PR #5 by DamagedDingo).

Timestamps use the profile's **Hermes timezone**: `HERMES_TIMEZONE` when set (ignored on a
multiplexing gateway, where only the profile's own setting counts), else `timezone` in that
profile's `config.yaml`, else the machine's own zone. They carry the
abbreviation `Intl` reports for that zone (`AEDT`, `GMT+11`, …), never a fixed one.

| Provider | Live quota endpoint |
| --- | --- |
| `openai-codex` | `chatgpt.com/backend-api/wham/usage` (session + weekly windows) |
| `anthropic` | `api.anthropic.com/api/oauth/usage` (OAuth accounts only) |
| `nous` | portal account (subscription credits + renewal) |
| `openrouter` | `api/v1/credits` + `/key` (balance / key limit) |
| `copilot` | `api.github.com/copilot_internal/user` |
| `opencode-go` | `opencode.ai/zen/go/v1/usage` (rolling / weekly / monthly) |
| `opencode-zen` | credits endpoint (pay-as-you-go) |
| `zai` | `api.z.ai/api/monitor/usage/quota/limit` |
| `kimi-coding` | `api.kimi.com/coding/v1/usages` |
| `minimax` | `api.minimax.io/v1/api/openplatform/coding_plan/remains` |
| `deepseek` | `api.deepseek.com/user/balance` |
| `claude-subscription-directsdk-experimental` | provider plugin's `/usage` hook (Claude Code `get_usage`: session, weekly, per-model) |
| `vibe-cli` | `api.mistral.ai/v1/billing/budget` → `vibe_budget` + `/billing/subscription` (monthly Vibe Code allowance) |
| `mistral` | `api.mistral.ai/v1/billing/budget` → `api_budget` + `/billing/subscription` (monthly API budget) |
| `antigravity-acp` | provider plugin `/usage` hook, with profile-scoped `agy usage --json` fallback (Gemini & Claude/GPT 5h + weekly windows) |

Mistral is **one plan with two separate usage budgets**, so it gets two cards and they are never
summed or averaged: `vibe-cli` reads only the `vibe_budget` row (the Vibe Code budget, key from
`MISTRAL_VIBE_API_KEY`) and `mistral` reads only the `api_budget` row (the API budget, key from the
`mistral` credential pool). The same `/billing/budget` payload carries both rows; a missing row
leaves only its own card empty and never borrows the other budget's number. See
[Mistral's billing docs](https://docs.mistral.ai/admin/billing-usage/subscriptions).

Providers with no quota API are listed with an explicit reason instead of a fabricated
bar. Absence-path providers (Grok/SuperGrok, Gemini Code Assist OAuth, Cursor, Kiro) need
browser cookies and are deliberately not attempted.

## Install

```bash
hermes plugins install <git-url-of-this-repo> --enable
```

The package has two halves, and each is enabled in its own place:

- **Python half (backend routes)** — enabled through `plugins.enabled`; `--enable` above does
  it. Backend routes mount at gateway/web-server start, so **restart the gateway** after
  every install or update.
- **Desktop half (page, nav entry, chip)** — switch it on in the **Desktop** column of
  **Capabilities → Plugins** (in the redesigned app: **Hermes Market → Plugins**). Older
  *Settings → Plugins* links redirect there. Toggles apply live.

Quota Watch works in the native **Desktop app** and the **Webapp** (`hermes webapp`). It does
**not** work in the deprecated `hermes dashboard` surface, which does not load desktop plugins.

Backends are profile-scoped: a plugin enabled only in the default profile 404s on every
other. For each additional profile, link it and enable it:

```bash
for p in <profile-a> <profile-b>; do
  ln -s ~/.hermes/plugins/quota-watch ~/.hermes/profiles/$p/plugins/quota-watch
  hermes --profile $p plugins enable quota-watch
done
```

Relaunch the app (or restart the gateway) after enabling. A profile that has not enabled the
plugin is not listed in the picker, and the backend also refuses it (403) if a request reaches it.

## Profiles

The header picker lists **every profile on this machine where the plugin is enabled**
(`plugins.enabled` contains `quota-watch`; the picker is hidden when only one qualifies) and
probes the selected one.

Choosing **All profiles** stacks the profiles the plugin is enabled for on one page, each in its
own section with its own name and its own quota rows. It **does not combine, sum or average the
percentages**: two sections do not mean two independent quotas — if two profiles resolve to the
same provider account they show that one account's quota twice. A profile whose probes fail shows
the error in its own section only; the others keep rendering. The single-profile view and the
status-bar chip are unchanged, and the chip still follows the last single profile selected.
``GET /usage?profile=<name>`` runs the quota probes with that profile's `HERMES_HOME`
bound through `hermes_constants`' context-local override, and the profile's whole scope
(home + secrets) bound with `bind_profile_scope`, so credentials, `auth.json` and `.env`
resolve for that profile — not the server's own. The chip follows the same
selection, and the choice is persisted plugin-scoped.

Honest limits:

- **Local machine only.** A profile that lives on a *remote* gateway (another machine
  reached over Tailscale/SSH) cannot be read from this backend — the plugin's REST door
  is profile-scoped to the serving machine, and the SDK exposes no cross-gateway route
  to a plugin's own backend.
- Credential lookup is profile-scoped through Hermes' secret scope: a missing key falls
  back to the process environment only for the server's own profile; any other selected
  profile resolves to nothing, even without `gateway.multiplex_profiles`.
- Probes bind the selected profile's secret scope, so they also work when the Webapp is
  served by a multiplexing gateway (`gateway.multiplex_profiles: true`).

## Hiding providers

Each card and each *No live quota* row has a **✕** control. Hidden providers leave the page and are excluded from the
status-bar chip. The header's **`Hidden N`** toggle reveals them dimmed, with **Unhide all**
to reset. The list persists through `ctx.storage`
(`hermes.plugin.quota-watch.hidden-providers-v1`).

## Layout (one package, both SDKs)

```
quota-watch/
├── plugin.yaml              # agent half (no tools/hooks — declares nothing by design)
├── __init__.py              # register(ctx) no-op; exists so plugins.enabled can gate it
├── dashboard/
│   ├── manifest.json        # { "name": "quota-watch", "api": "plugin_api.py" }
│   └── plugin_api.py        # FastAPI router → /api/plugins/quota-watch/{usage,profiles,health}
└── desktop/
    └── plugin.js            # desktop half; Electron copies it to desktop-plugins/<id>/
```

Endpoints: `GET /usage?profile=<name>&refresh=0|1`, `GET /profiles`, `GET /health`.
`/usage` also returns `timezone` — the profile's IANA zone name, or `""` for the
machine's own. Responses are cached in-process for 60s per profile; `refresh=1` bypasses.

## Privacy

- Read-only. Nothing is written except the plugin's own cache and the three UI prefs
  (`hidden-providers-v1`, `selected-profile-v1`, `chip-provider-v1`).
- Credentials are resolved in-process and **never serialized**; the wire carries
  `configured: true/false` and a source label only.
- The only outbound calls are the provider quota endpoints above.
- Outside its own data it reads each profile's `config.yaml` (enabled plugins, timezone) and,
  read-only, its `state.db` (to flag recently used providers).

## Failed refreshes

If a status-chip refresh fails, a retained percentage is marked **(stale)** and
its dot becomes neutral; the tooltip says the refresh failed. With no
retained number the chip reads **Quota Watch unavailable**. A later successful
response clears this. It reports a failed plugin-backend read, not the freshness
of each upstream provider.

## Desktop rendering tests

With Node.js 20 or later, from the repository root (no npm install):

```bash
node --experimental-vm-modules --test desktop/plugin.test.mjs
```

The tests run the registered chip against SDK/React stubs; they contact no provider.

CI runs these tests, plus syntax checks of `desktop/plugin.js`, the Python files and
`manifest.json`, on every push and pull request (`.github/workflows/ci.yml`).

## More

See [CHANGELOG.md](CHANGELOG.md) for release notes and [CONTRIBUTING.md](CONTRIBUTING.md) to contribute.
