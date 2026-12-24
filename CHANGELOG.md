# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- The profile picker gains an **All profiles** option: it shows every profile where Quota Watch is
  enabled on one page, one section per profile, without combining or averaging their percentages.
- **Mistral quotas**: `vibe-cli` (the plan's Vibe Code budget) and `mistral` (the plan's API
  budget) now show live usage from Mistral's billing API. One plan, two budgets: each gets its own
  card, only its own row, and they are never combined.
- **Antigravity ACP quotas** (`antigravity-acp`): reads live 5h and weekly windows for Gemini and
  Claude & GPT model pools via Hermes' provider usage hook, falling back to profile-scoped
  `agy usage --json` (isolated home, auto-update disabled) when the plugin uses the unified `agy`
  binary directly.

### Fixed

- The profile picker and Refresh button no longer sit under the window controls on Linux and
  Windows.

## [2.0.1] - 2026-12-11

### Fixed

- The backend now refuses (403) a profile that has not enabled Quota Watch, so its credentials
  are never used without its opt-in (previously only the picker hid such profiles).
- The enabled-profile check reads `config.yaml` through Hermes' own YAML loader (PyYAML is not
  shipped), so other enabled profiles now appear in the picker.

## [2.0.0] - 2026-12-10

### Changed

- **BREAKING:** the plugin is renamed from `ai-usage-tracker` to **Quota Watch** (id `quota-watch`,
  route `/quota-watch`, backend `/api/plugins/quota-watch/`). To migrate: remove `ai-usage-tracker`,
  install `quota-watch`, enable both halves, and restart the gateway. UI preferences (hidden
  providers, selected profile, chip provider) start fresh.
- Redesigned page: quota is coloured by remaining percentage (0% red, 1–30% orange, above 30%
  green), providers are cards in a responsive grid, and providers without a numeric window are
  listed under **No live quota** with the reason.
- The status-bar provider is now chosen by pinning a card; a pinned provider shows its first
  (session) window instead of its worst one.
- The profile picker lists only profiles where the plugin is enabled, and an error on another
  profile offers a way back to the server's profile.
- Quota is no longer shown from the previous profile while another profile loads.
- Times are shown in the profile's timezone instead of a hardcoded IST (ported from upstream
  PR #5 by DamagedDingo).
- Declares `requires_hermes` in `plugin.yaml`.

### Added

- Claude Code subscription provider (`claude-subscription-directsdk-experimental`): session,
  weekly and per-model windows through Hermes' `fetch_account_usage`.
- Status-bar chip shows **(stale)** with a neutral dot after a failed refresh (ported from
  upstream PR #7 by Rybi87).
- CI running the syntax checks and node rendering tests on every push and pull request.
- Node rendering tests for the desktop chip (no npm install needed).
- `AGENTS.md` with layout, conventions and the verification recipe.

### Fixed

- Probes bind the profile's secret scope, so they work on multiplexing gateways; the Nous probe
  keeps that scope in its timeout worker.
- Environment credentials are read through the profile secret scope (`get_secret`) instead of
  `os.environ`.
- Exception text is never sent to the page; errors carry only the class name and HTTP status.
- A slow probe can no longer overwrite a fresher cache entry.
- The chip only claims "pinned" when the pinned provider has a window.

### Removed

- The separate "Status Bar" provider dropdown (replaced by the pin on each card).
- Hardcoded IST times.

## [1.0.2] and earlier

History of the original plugin: see the upstream repository,
<https://github.com/lvabarajithan/hermes-ai-usage-tracker>.
