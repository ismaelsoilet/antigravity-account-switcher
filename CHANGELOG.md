# Changelog

All notable changes to Antigravity Account Switcher are documented here.
The project follows a pragmatic semantic versioning scheme: patch releases harden
switching and identity handling, minor releases add workflows or storage formats.

## 1.8.13 — 2026-12-02

### Fixed

- **Expired sibling categories are repaired from a valid token.** A profile
  stores the same account in `standaloneToken`, `cliToken` and `oauthCreds`.
  If one category still has a valid access token, `refresh_profile_tokens`
  copies it to the expired siblings instead of forcing a new login. This
  covers the common "standalone expired, CLI valid" state.
- **Clear login-required reporting.** When Google rejects the refresh token,
  `agy-switch refresh` and `agy-switch quota --all` now report
  `login required (refresh token expired)` instead of a raw 401. The profile
  stays in the vault; a fresh sign-in is enough.

## 1.8.12 — 2026-12-02

### Added

- **GUI switch parity.** Before writing a profile, the dashboard runs
  `agy-switch refresh <account>` and `agy-switch quota --all --json`. If the
  target's 5-hour bucket is below 10%, the confirmation becomes
  "Switch anyway & Reload" with an explanation. The normal switch no longer
  requires a terminal command.
- **Cleanup hubs button.** The dashboard footer stops orphan `agent-hub`
  processes without a terminal.

### Changed

- The dashboard switch dialog now includes the target account's quota warning
  alongside the existing agent-hub and T3-provider warnings.

## 1.8.11 — 2026-12-02

### Fixed

- **Expired access tokens are refreshed before a switch.** Profiles saved weeks
  earlier carried access tokens that expired long ago. Writing them forced every
  surface (IDE, Desktop, CLI, agent hubs) to refresh the token at the same time,
  producing a refresh storm and repeated auth-state changes. `restore_profile`
  and `snapshot_active_account` now renew expired tokens with the stored refresh
  token before writing. Network failures are warnings, not hard errors.
- **The extension captures client refreshes into the vault.** When the token
  watcher sees a same-account refresh, it now saves the fresh token to the
  matching profile instead of logging "no action taken". The next switch starts
  from a valid token.
- **Switch guard.** `agy-switch load` and the dashboard switch dialog now warn
  when multiple/stale agent hubs are running. Switching while tasks are active
  can force the new account to reprocess the full conversation context. The CLI
  requires `--force`; the dashboard requires "Switch anyway & Reload".
- **Quota guard.** `agy-switch load` checks the target account's 5-hour quota
  and refuses to switch when it is below 10% unless `--force` is passed. This
  prevents switching into an account that will immediately return 429.

### Added

- `agy-switch refresh [account]` renews expired access tokens in the vault
  without switching.
- `agy-switch cleanup [--yes]` stops orphan agent hubs left behind by old
  sessions.
- `agy-switch quota --all` shows the weekly/5-hour quota of every saved account
  without switching, including the Claude/GPT group.

## 1.8.10 — 2026-11-26

### Fixed

- **T3 can no longer block a switch.** T3's token mirror is excluded from
  identity conflicts, switch-state diffs and `verify_restore`; a failed T3
  write is a warning instead of a rollback. A T3 problem can no longer prevent
  the Antigravity IDE, Desktop and CLI from switching together.
- **The installer keeps the previous extension folder while Antigravity is
  running.** Removing it under a live extension host produced
  `Unable to read ...<old>/package.json` and left the running dashboard on the
  old account until a restart.
- **T3 opt-out.** `AGY_SWITCH_T3=0` skips the T3 token copy and its restart;
  the default remains automatic and best-effort.

## 1.8.9 — 2026-11-26

### Added

- **T3 Code Antigravity provider sync.** The switcher now discovers T3's
  private token copy at
  `~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/antigravity-oauth-token`
  and writes the target account's token there on every switch, including the
  Windows mirror when present. Profiles saved before 1.8.9 fall back to the
  `cliToken` copy, so no re-save is required.
- **Automatic T3 provider restart.** After a verified switch, running
  `antigravity acp` servers are terminated so the next T3 thread reloads the
  new token. Set `AGY_SWITCH_RESTART_T3=0` to disable it.
- **T3 surface detection.** `agy-switch doctor` and the dashboard classify T3
  ACP servers as a stale surface when they started before the last switch.

### Fixed

- The T3 token is written without the CLI-only `writer_id`, matching the file
  T3 writes itself.

## 1.8.8 — 2026-11-25

### Fixed

- **Keyring reconciliation on WSL/Windows hybrids.** A Windows Credential
  Manager entry that still belongs to another account is no longer left in
  place. `restoreProfile` derives the target keyring from the profile token
  (`standaloneToken` → `cliToken` → `oauthCreds`), writes it, and verifies the
  email and refresh-token fingerprint. If the profile has no usable token, the
  foreign credential is removed after the normal capture/rollback transaction.
- **Saving is no longer deadlocked by a foreign keyring.** On a file-storage
  host (WSL/Linux), `snapshotActiveAccount` and `buildLoginProfile` save the
  files/databases, record `keyring: null`, and warn instead of throwing. Native
  Windows keeps the strict `required` behavior.
- **Keyring/Doctor conflict duplication.** A keyring divergence is reported as
  `keyring-mismatch` instead of also generating `multiple-emails` and
  `target-mismatch`. The Doctor now has `blocking` warnings, an `ok` flag for
  identity safety, a `healthy` flag for all warnings, aggregated
  `stale-surface` reports, and separate `orphan-hub` detection (`PPID=1`).
- **Keyring identity parsing.** The reader prefers `id_token_email`, then
  `email`/JWT claims, and only then a regex. It decodes UTF-8 first and
  UTF-16LE only as a fallback, instead of concatenating both.
- **Switch state** records `keyringStatus` (`write`/`derive`/`delete`/`skip`/
  `missing`), `keyringPolicy` and `keyringMustConverge`; verification covers
  the derived and absent-keyring cases.

### Changed

- The dashboard badge shows `Keyring divergent: <email>` when the credential
  does not match the active account, and `Keyring optional` for file-storage
  hosts instead of implying the keyring is managed.
- The switch confirmation no longer says the keyring "will not block" on a host
  with a live Windows credential; it states whether the keyring will be
  reconciled, verified or left absent.
- `agy-switch load` prints the keyring action.

### Tests

- 71 JavaScript tests, 69 Python tests, 1 opt-in real-keyring test skipped
  (round-trip against `gemini:antigravity.test` passes when enabled).
- New coverage: derive from token, delete fallback, foreign-keyring save on
  WSL, required-keyring rejection on Windows, `id_token_email` precedence,
  keyring-only conflict deduplication, advisory `ok`/`healthy`, and orphan-hub
  separation.

## 1.8.7 — 2026-11-01

### Fixed

- **WSL Add account and Reapply no longer abort on a missing Windows
  keyring.** Antigravity on WSL uses file-based token storage; the Windows
  Credential Manager entry is now an optional mirror, not a precondition.
  Profiles without a keyring write files and databases normally and report a
  warning instead of throwing.
- **Verification no longer accepts an empty claimed database identity.**
  A profile that claims a `state.vscdb` fails verification with
  `empty-identity` if that database has no account identity; unclaimed empty
  databases still pass.
- **Legacy token-only profiles self-heal.** `complete:false` profiles are
  upgraded on load when they are valid for the host; stored `true` flags are
  never downgraded.
- **Empty IDE/Desktop databases are initialized** with the active identity
  during snapshot/login, instead of remaining anonymous.
- **Backup safety:** an empty vault save preserves a non-empty `.bak`.
- Diagnostics now distinguish provider availability, credential presence and
  keyring policy (`managed`, `optional`, `unsupported`).

### Tests

- 64 JavaScript and 62 Python tests passing; 1 opt-in real keyring test
  skipped. The Add account harness covers success and rollback with a
  provider that is available but has no credential (the WSL production state).

## 1.8.6 — 2026-10-31

### Fixed

- **Adding a Google account is now a single, cancel-safe flow.** Antigravity
  allows one active account; the extension now saves/refreshes the current
  profile, captures its token files, databases and keyring, signs out, opens
  Google sign-in, detects the new account, saves it with an automatic label and
  applies it to every surface.
- **No lost current account.** If sign-in is cancelled, times out or fails, the
  captured state is restored and the window reloads. Conflicts and an active
  session without an email abort the flow before sign-out.
- **Less friction.** Removed the second “Switch all” confirmation and the label
  prompt; the new profile is auto-labeled from the email prefix and can be
  renamed later.
- **Clearer browser guidance.** The progress explicitly asks the user to select
  the desired account and use “Use another account” when the old account is
  preselected.

### Tests

- 60 JavaScript tests (including the new transactional rollback test) and 60
  Python tests passing; 1 opt-in real keyring test skipped by default.

## 1.8.5 — 2026-10-31

### Fixed

- **Dashboard no longer blocks the extension host on `/usage`.** Quota is
  fetched asynchronously, deduplicated and bounded to 6 seconds. The webview
  renders a loading state, then local/cached data immediately; live data fills
  in when available.
- **Status bar quota no longer blocks activation or focus.** It shows
  local/cached values first, a spinner while loading, and updates when the
  official call finishes.
- Guarded webview visibility APIs, added immediate loading HTML and an error
  fallback so the Activity Bar view cannot stay blank.

### Tests

- 59 JavaScript tests (including async quota and dashboard loading) and 60
  Python tests passing; 1 opt-in real keyring test skipped by default.

## 1.8.4 — 2026-10-31

### Added

- **Localized reset dates:** the dashboard and status-bar tooltip format dates
  with the system locale. `pt-BR` uses `dd/mm/yyyy`; `en-US` uses `mm/dd/yyyy`;
  other locales follow `Intl.DateTimeFormat`.
- Locale detection order: Windows culture (`Get-Culture`), `LC_ALL`/`LC_TIME`/
  `LANG`/`LANGUAGE`, Node/Intl, VS Code language, fallback `en-US`.

### Fixed

- Quota header no longer labels a past `updatedAt` as “reset due”; it shows
  “updated just now / Xm ago / date”.

### Tests

- Dashboard HTML tests cover `pt-BR` (`03/11/2027`) and `en-US`
  (`11/03/2027`). 58 JavaScript + 60 Python tests passing.

## 1.8.3 — 2026-10-31

### Fixed

- Quota progress bars no longer use the theme's blue progress accent for the
  empty track. The unfilled part is neutral; only the remaining-quota fill is
  green/amber/red, so it no longer looks like extra quota.

### Tests

- Dashboard HTML test asserts the neutral track and rejects the blue
  `progressBar-background` track. 58 JavaScript + 60 Python tests passing.

## 1.8.2 — 2026-10-31

### Added

- **Rich Accounts dashboard:** the Activity Bar view is now a themed webview
  with quota progress bars, reset countdowns, profile cards, keyring/conflict
  chips and manual switch buttons.
- **Status bar quota indicator:** compact Gemini weekly + 5-hour percentages
  with a detailed tooltip; click to open the dashboard.
- **Discoverability:** **Antigravity: Open Accounts Dashboard** command,
  view-title refresh/quota/Doctor buttons, and a one-time onboarding prompt.
- **Dashboard HTML renderer** (`dashboardHtml.js`) with escaped values, CSP
  nonce and an empty-state fallback.

### Changed

- Profile actions from the dashboard still use the existing manual switch
  confirmation and strict keyring migration checks.
- No automatic switching, rotation, pooling, proxy or isolation was added.

### Tests

- 58 JavaScript tests (including the dashboard HTML renderer) and 60 Python
  tests passing; 1 opt-in real keyring test skipped by default.

## 1.8.1 — 2026-10-31

### Added

- **Official read-only quota:** `agy-switch quota` / `quota --json` runs
  `agy --print /usage --output-format json` and shows weekly + 5-hour remaining
  percentages and reset times. `--local` skips the CLI call.
- **Activity Bar dashboard:** active account, keyring status, saved profiles,
  live quota, 429 signals and Doctor/diagnostics shortcuts. Profile clicks use
  the existing manual switch confirmation.
- **429 signal detection:** recent 429 / RESOURCE_EXHAUSTED / quota messages in
  local logs are shown as informational warnings. No auto-rotation or failover.
- Local quota cache/log fallback when the CLI is unavailable.

### Changed

- New Activity Bar SVG icon (`assets/activity.svg`) and view-title commands
  (refresh, quota, Doctor).
- Manual-only switching remains the rule; no account is changed automatically.

### Tests

- 57 JavaScript tests and 60 Python tests passing (1 opt-in real keyring test
  skipped by default; it passes separately).

## 1.8.0 — 2026-10-31

### Added

- **Keyring-aware switching:** the Windows Credential Manager entry
  `gemini:antigravity` is now read, captured in profiles, written on switch,
  verified by email + refresh-token fingerprint, and rolled back with the files
  and databases on failure.
- Profile schema v2 includes `keyring` (raw payload + fingerprint). Detection,
  diagnostics, Doctor, `save`, `load`, `adopt`, `clear` and `reset` cover it.
- Strict migration: profiles saved before 1.8.0 are blocked with an actionable
  message until the account is signed in and saved once.
- Real provider tests use `gemini:antigravity.test`; the production entry is
  never used by tests.

### Changed

- The keyring is shown as managed in diagnostics/Doctor; `keyring-mismatch` is
  actionable and token values are never printed.
- `install.sh` copies the icon, README and CHANGELOG with the extension.

### Known limitation

- Existing profiles require a one-time sign-in + `agy-switch save` to capture
  the keyring. The Windows CLI may also require one fresh sign-in to rewrite its
  keyring in the current schema; the extension verifies the stores it writes.

### Tests

- 52 JavaScript tests and 52 Python tests passing, plus an opt-in real keyring
  round-trip against the test target.

## 1.8.0-alpha.1 — 2026-10-31

### Added

- Custom 128×128 extension icon (`assets/icon.png`), declared through the
  `icon` field in `package.json` and included in the VSIX.
- **Read-only keyring detection:** `agy-switch diagnostics` and the Doctor now
  read the Windows Credential Manager entry `gemini:antigravity` (service
  `gemini`, account `antigravity`) and report email, token-presence booleans and
  blob length. Token values are never printed.
- Doctor warning `keyring-mismatch` when the keyring email differs from the
  active file/database account.
- [docs/MASTER-PLAN.md](docs/MASTER-PLAN.md): isolation verdict, evidence,
  keyring architecture and the 1.8/1.9 roadmap.

### Changed

- `install.sh` copies `assets/`, `README.md` and `CHANGELOG.md` into directory
  installs, matching the VSIX contents.
- README shows the icon and documents the keyring limitation.

### Known limitation

- This alpha **detects** the keyring but does **not write** it yet. A switch can
  still leave the Windows CLI/app on the old keyring account. Keyring
  snapshot/restore/verify is the next 1.8.0 milestone.

### Tests

- 45 JavaScript tests and 48 Python tests passing.

## 1.7.4 — 2026-10-31

### Added

- **Reliability Doctor:** `agy-switch doctor` and `agy-switch doctor --json`, plus
  the **Antigravity: Run Account Switcher Doctor** command and menu item.
- Detects main Antigravity surfaces (`desktop-wsl`, `ide-wsl`, `desktop-win`,
  `ide-win`, `agent-hub`, `cli`), their PIDs and start times, and marks surfaces
  whose main process started **before the last successful switch**.
- Reports duplicate main surfaces, store conflicts, group/other-readable WSL
  token/vault files, and includes the report in diagnostics.
- GitHub Actions **CI** on Ubuntu and Windows, and a **Release** workflow that
  packages the VSIX and publishes a GitHub release on `v*` tags.
- Specification: [docs/SPEC-1.7.4.md](docs/SPEC-1.7.4.md).

### Fixed

- Doctor ignores Windows `--type=` helpers and WSL `bootstrap-fork`,
  extension-host, file-watcher and pty processes, so it reports only real
  surfaces.
- Duplicate warnings are limited to the main surfaces; multiple agent hubs or CLI
  sessions are not treated as duplicate instances.
- Tests are Windows-compatible: chmod-dependent rollback and mode assertions are
  skipped where Windows semantics differ.

### Tests

- 43 JavaScript tests and 46 Python tests at release.

## 1.7.3 — 2026-10-31

### Added

- **`agy-switch adopt <email|label>`** and the **Use newest login** menu action:
  apply the newest token for an account to all four token files and both
  `state.vscdb` databases, then save/refresh the profile.
- **`switchToLoginSession` / `adopt_login_session`**: the sign-in flow now performs
  a full switch instead of blocking because other stores still hold the old
  account. The user confirms with **Switch All & Reload**.
- **Profile identity model**: `account_id`, per-category refresh-token
  fingerprints, canonical Gmail comparison (`user+tag@`, dots) and `aliases`.
  Profiles sharing a canonical email or fingerprint are merged automatically.
- **Conflict UX**: **Reapply target profile** menu item; save/register errors are
  modal and list the divergent store (for example
  `IDE/Desktop token (WSL)=soilet@example.com`).
- **Profile self-heal**: a successful switch refreshes the profile's
  `fingerprints`, `account_id`, `db_tokens_by_path` and `complete` flags, so
  legacy profiles repair themselves the first time they are applied.
- Unique labels: a duplicate label is auto-suffixed (`Work 2`).
- Tests for canonical email, fingerprint merging, duplicate labels, manual-email
  evidence, database identity mismatch, empty databases, divergent databases,
  fresh-login adoption and profile self-heal.

### Fixed

- A database with `antigravityAuthStatus.email` different from
  `lastLoginUsername` / `jetski.onboarding.lastLoginUsername` is now reported as
  `database-identity-mismatch`; saving and switching are blocked until repaired.
- A sign-in to a new account no longer fails with
  “The Antigravity stores disagree…”. The login is treated as a deliberate
  account change and written to every store after confirmation.
- Manual registration can no longer invent an email when the token or database
  already identifies another account.
- Profiles are no longer duplicated for Gmail aliases or the same refresh token.
- The status bar no longer treats a database identity alone as a signed-in
  session; a real token file or legacy `antigravityUnifiedStateSync.oauthToken`
  is required.
- Incremental token refreshes with the same email are ignored; only a different
  email or a deleted store produces a conflict.
- A table-less/empty `state.vscdb` is skipped instead of aborting the switch.
- Restoring a profile no longer deletes database auth keys that the profile does
  not contain.
- Version, README, installer and CLI are aligned on 1.7.3.

### Changed

- `restoreProfile` verifies every store and refreshes the matching profile
  metadata after a successful switch.
- The CLI `current --json` reports `is_active` from the real session state;
  `list` marks incomplete/legacy profiles; `load` refuses `complete: false`
  profiles.
- `AGY_SWITCH_PREFERRED_STORE=cliToken` (or `standaloneToken`) selects the
  preferred surface for the CLI.

### Security

- Refresh-token fingerprints are SHA-256 hashes; raw tokens are never written to
  the vault metadata or diagnostics.
- The vault and token files remain `0600` with atomic writes, `.bak` backups and
  corrupt-vault preservation.

## 1.7.2 — 2026-10-30

### Added

- Per-store detection with explicit conflicts (`multiple-emails`,
  `target-mismatch`, `database-identity-mismatch`).
- Cross-process switch lock and `antigravity_switch_state.json` expected hashes.
- Atomic switch with capture, verification and rollback; database keys absent
  from the profile are preserved.
- 5-second polling for `/mnt/c` (WSL) and suppression of self-writes.
- CLI `reset --yes`, per-database diagnostics and `preferredStore` /
  `pollIntervalMs` settings.
- VSIX 1.7.2 and 28 JS + 26 Python tests at release.

### Fixed

- Account oscillation when IDE, Desktop 2.0 and CLI were open on different
  accounts.
- Status bar flipping between accounts; same-email hourly refreshes are ignored.
- Partial database writes aborting a switch without updating token files.
- Stale profile metadata (fingerprints/DB paths) when switching.
- Empty/table-less databases blocking all switches.

## 1.7.1 — 2026-10-29

### Changed

- Prefer the IDE/Desktop `standaloneToken` over the CLI token when both exist.
- Snapshot drops token files that belong to another account and synthesizes the
  missing token category.
- Tests for standalone precedence and cross-account token filtering.

## 1.7.0 — 2026-10-29

### Added

- Unified OAuth vault format shared by the extension and the CLI.
- Atomic vault/token writes with `0600`, `.bak` and corrupt-vault preservation.
- Login flow that waits for the new token and offers save + reload.
- Diagnostics command and output channel.
- Dynamic Windows/WSL/macOS path discovery; installer rewrite with `--dry-run`.

### Changed

- Token snapshot/restore is per category; legacy snake_case profiles migrate.
- Stale database auth keys are cleared inside a transaction with a busy timeout.

## 1.6.0 — 2026-10-28

- Strict active-session gating to prevent stale email ghosting.
- `clear` command and clean logout stripping.
- README overhaul and installer hardening.

## 1.5.0 — 2026-10-28

- Packaged VSIX, multi-target installer and MIT license.
- Support for both `server` and `ide-server` extension directories.

## 1.4.0 — 2026-10-28

- Dual-host WSL/UI support (`extensionKind: ["workspace", "ui"]`).
- Multi-database token aggregation and profile recovery.
- Google OAuth completion detection and auto-reload.

## 1.3.0 — 2026-10-28

- Email-keyed account profiles, zero-duplication selector UI and strict matching.

## 1.2.0 — 2026-10-28

- Native Node.js SQLite integration, immediate activation on startup and
  cross-platform profile sync.

## 1.0.0 — 2026-10-28

- Initial Antigravity Account Switcher extension and `agy-switch` CLI.
