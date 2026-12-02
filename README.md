# Antigravity Account Switcher

<p align="center">
  <img src="assets/icon.png" width="96" alt="Antigravity Account Switcher icon">
</p>

> **Visual Account Switcher & Profile Manager for Google Antigravity (IDE, Desktop 2.0, and CLI)**

[![GitHub license](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.8.13-blue.svg)](package.json)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20WSL%20%7C%20Linux-lightgrey.svg)]()
[![CI](https://github.com/ismaelsoilet/antigravity-account-switcher/actions/workflows/ci.yml/badge.svg)](https://github.com/ismaelsoilet/antigravity-account-switcher/actions/workflows/ci.yml)

An embedded extension and CLI utility that allows developers to seamlessly save, manage, and toggle between multiple Google accounts on the same computer without continuous browser re-authentication or session conflicts.

See [CHANGELOG.md](CHANGELOG.md) for the release history. Updating another machine from 1.8.10 or older? Follow [docs/UPDATE-1.8.13.md](docs/UPDATE-1.8.13.md), or paste [docs/PROMPT-OTHER-ENV.md](docs/PROMPT-OTHER-ENV.md) into that machine's agent.

### What's new in 1.8.13

- **Cross-category token repair.** If one token category (for example the CLI token) still has a valid access token, it now repairs the expired siblings in the same profile instead of forcing a new login. This fixes the common "standalone expired, CLI valid" state after a long session.
- **Clear login-required state.** `agy-switch refresh` and `agy-switch quota --all` now report `login required (refresh token expired)` instead of a raw 401 when Google rejects the refresh token. The profile is kept; only a fresh sign-in is needed.
- Previous 1.8.12: dashboard switch refresh/quota parity, cleanup button.

### What's new in 1.8.12

- **The dashboard switch is now as safe as the CLI.** Before writing the profile, the dashboard runs `agy-switch refresh <account>` to renew an expired vault token, then `agy-switch quota --all --json` to read the target's 5-hour bucket. If the target is below 10%, the confirmation becomes "Switch anyway & Reload" and explains why. This removes the last CLI-only step from the normal switch flow.
- **Cleanup hubs button.** The dashboard footer can stop orphan `agent-hub` processes without a terminal.
- **Same guards as 1.8.11.** Multiple/stale agent hubs and running T3 Antigravity providers still force an explicit "Switch anyway".
- Previous 1.8.11: expired-token refresh, switch/quota guards, T3 awareness.

### What's new in 1.8.11

- **Expired tokens are refreshed before a switch.** Profiles saved weeks earlier carried access tokens that had already expired. Writing them forced every surface (IDE, Desktop, CLI, agent hubs) to refresh at the same time, producing a refresh storm and repeated auth-state changes. `restore_profile` and `snapshot_active_account` now renew expired tokens with the stored refresh token before writing. Network failures are warnings, not hard errors.
- **The dashboard captures client refreshes.** When the token watcher sees a same-account refresh, it saves the fresh token to the matching profile instead of ignoring it. The next switch starts from a valid token.
- **Switch and quota guards.** `agy-switch load` and the dashboard switch dialog warn when multiple/stale agent hubs or T3 Antigravity providers are running. Switching while tasks are active can force the new account to reprocess the full conversation context. The CLI requires `--force`; the dashboard requires "Switch anyway & Reload". The CLI also refuses to switch to an account below 10% of its 5-hour quota unless `--force` is passed.
- **New commands:** `agy-switch refresh [account]`, `agy-switch cleanup [--yes]`, and `agy-switch quota --all`.
- Previous 1.8.10: T3 can no longer block a switch; the installer keeps the running extension.

### What's new in 1.8.10

- **T3 can no longer block a switch.** T3's token is a best-effort mirror: it is excluded from identity conflicts and verification rollback, and a failed T3 write is only a warning. A T3 problem cannot stop the IDE, Desktop and CLI from switching together.
- **Installer no longer deletes the running extension.** The previous folder is kept while Antigravity is running, avoiding the `package.json` error that broke the dashboard until a restart.
- **`AGY_SWITCH_T3=0`** skips the T3 copy and restart entirely if you prefer to switch T3 manually.
- Previous 1.8.9: T3 Code follows the switch automatically.

### What's new in 1.8.9

- **T3 Code follows the switch.** The switcher now updates T3's private Antigravity token copy (`~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/antigravity-oauth-token`) and restarts its ACP provider, so a switch in Antigravity also applies to T3.
- **No re-save needed.** Profiles saved before 1.8.9 fall back to the `cliToken` copy automatically.
- **Opt-out.** Set `AGY_SWITCH_RESTART_T3=0` to update the file without restarting T3's provider.
- Previous 1.8.8: keyring reconciliation, advisory Doctor, orphan-hub cleanup.

### What's new in 1.8.8

- **Keyring reconciliation on hybrid hosts.** If the Windows Credential Manager still belongs to another account, the switcher derives the target keyring from the profile token, writes it, and verifies the email + refresh fingerprint. If no usable token exists, it removes the foreign credential instead of leaving it to override the switch.
- **Saving is no longer blocked by a stale keyring.** On WSL, a foreign keyring is reported as a warning; the profile is saved without it and the credential is left untouched (or reconciled on the next switch). Native Windows still requires a matching keyring.
- **Doctor separates blocking from advisory.** `ok` now means "no identity divergence"; `healthy` means "no warnings at all". Restart advisories no longer make the extension look broken.
- **Quieter, actionable surface report.** Stale surfaces are aggregated into one warning; orphan `agent-hub` processes (`PPID=1`) are reported separately and can be cleaned without touching open windows.
- **Keyring identity is safer.** The reader prefers `id_token_email` over a regex over the whole blob, and no longer concatenates UTF-8 and UTF-16 decodings.
- Previous 1.8.7: WSL-safe Add account, strict DB verification and profile self-healing.
- Previous 1.8.6: cancel-safe Add account flow.
- Previous 1.8.5: non-blocking async quota and resilient dashboard.

### Product direction

The switcher is for **manual switching between accounts you own**, one active
account at a time. It does **not** run accounts in parallel, pool quotas, proxy
model traffic, auto-rotate on 429, auto-approve permissions or isolate
Antigravity instances. Quota display is read-only; the next action is always
yours. See [docs/MASTER-PLAN.md](docs/MASTER-PLAN.md).

---

## 🌟 Key Features

* **Visual Status Bar Indicator:**  
  Directly displays your active profile and Google email at the bottom of Antigravity IDE:
  ```text
  $(account) [Work] work@company.com
  ```
  When signed out or without active credentials, displays:
  ```text
  $(account) [No Account] Sign In
  ```
  *Hovering displays account metadata, profile label, vault storage status, and synchronization info.*

* **Safeguarded Account Switching with Confirmation Dialog:**  
  Prevents accidental switches during active work. Selecting a profile opens a modal confirmation with a reload alert. Upon confirmation, Antigravity IDE immediately applies the session and reloads.

* **Cancel-safe Add Account Flow:**
  When adding a new Google account:
  1. Saves/refreshes the current profile and captures its token files, databases and keyring.
  2. Signs out of the current account and opens Google sign-in, so the browser can show the account chooser.
  3. Detects the new account, saves it with an automatic label, applies it to the IDE/Desktop/CLI and reloads only after every store converges.
  4. Restores the captured previous state and reloads if sign-in is cancelled or fails.

* **Strict Session Gating (Zero Phantom Accounts):**  
  Validates that a token is usable (a non-expired access token or a refresh token) and never infers a session from historical SQLite onboarding keys. Manual registration only works while a real OAuth token exists and the email matches the token owner.

* **Conflict Detection Instead of Auto-Switching:**
  Every token file and every `state.vscdb` is inspected independently. If two surfaces disagree (for example, the IDE standalone token says account A while the CLI token says account B), or if one database contains two different identities (`antigravityAuthStatus.email` vs `lastLoginUsername`), the status bar shows a warning with the divergent stores and the switcher **does not** flip accounts, prompt in a loop, or overwrite the other surface automatically.

* **Atomic, Verified Switching:**
  A switch captures the current files and database keys, writes the target profile, re-reads every store to verify it converged, and only then reloads the window. If any store fails (for example, a locked database), the previous state is restored. Database auth keys that the profile does not contain are **preserved**, never deleted.

* **Same-Account Refresh Tolerance:**
  Antigravity refreshes tokens hourly. A refresh that keeps the same email is ignored; only a different email or a missing store produces a conflict warning.

* **Canonical Vault Format:**  
  Profiles saved by the CLI (`switch.py`) and the extension (`tokenManager.js`) use the same normalized format. Legacy `cli_token` / `standalone_token` / `oauth_creds` keys are migrated automatically.

* **Local Vault Hardening:**  
  The vault and token files are written atomically with `0600` permissions. The previous vault is preserved as `antigravity_profiles.json.bak`, and corrupt vaults are preserved as `.corrupt-<timestamp>.json` instead of being silently discarded.

* **Built-in Diagnostics:**  
  Run **Antigravity: Show Account Switcher Diagnostics** or `agy-switch diagnostics` to print detected database paths, token paths, runtime support and vault warnings.

* **Reliability Doctor:**
  Run **Antigravity: Run Account Switcher Doctor** or `agy-switch doctor` to detect running surfaces whose main process predates the last switch (the usual cause of a token being rewritten), duplicate main surfaces, store conflicts and unsafe file modes. The Doctor never writes to tokens, databases or profiles.

* **Dual-Host Support (Windows & WSL Remote Workspaces):**  
  Configured with `"extensionKind": ["ui", "workspace"]` to function smoothly whether working on local Windows folders or remote WSL (`wsl+ubuntu`) workspaces.

* **Unified Master Controller:**  
  Switching an account in the IDE automatically synchronizes across all surfaces:
  * **Antigravity IDE** *(active immediately after reload)*
  * **Antigravity 2.0 Desktop App** *(active on restart)*
  * **Terminal CLI (`agy`)** *(active immediately)*

* **Dedicated CLI (`agy-switch`):**  
  Full terminal control for power users, scripts, and terminal workflows.

---

## 💡 Architecture & How It Works

### Unified State Sync (USS)
Google Antigravity utilizes **Unified State Sync (USS)** (`antigravityUnifiedStateSync`) across its desktop surfaces:
1. **Unified Authentication:** The current Antigravity builds keep the live OAuth token in the per-surface token files (`jetski-standalone-oauth-token` and `antigravity-cli/antigravity-oauth-token`) and the account identity in `antigravityAuthStatus` / `google.google-antigravity` inside `state.vscdb`. Older builds also used `antigravityUnifiedStateSync.oauthToken` and related keys; they are captured when present but are no longer required.
2. **Shared Local Daemon:** Antigravity IDE, Antigravity 2.0 Desktop, and the CLI share a local language server daemon and can run on both Windows and WSL, which means the same logical token can exist in up to four copies (IDE/Desktop × WSL/Windows) plus two databases.
3. **Session Vault:** The switcher stores profiles in `antigravity_profiles.json`, keyed by Google email and protected by owner-only permissions (`0600`). Writes are atomic and keep a `.bak` of the previous vault. The vault is **not encrypted**; it relies on filesystem permissions. Each profile records its database keys per database path (`db_tokens_by_path`). When switching, the extension writes the token files and the database identity, verifies every store, records the expected hashes in `antigravity_switch_state.json`, and then reloads the window.

### Multiple Instances and Conflicts

The switcher is designed for **one account at a time** across all surfaces. With the IDE, Desktop 2.0 and the CLI open at the same time, each process keeps its own copy of the OAuth token and may refresh it independently (the CLI refreshes roughly every hour). The switcher cannot force three running processes to keep three different accounts; any tool that writes the shared token files will win the last write.

What the current release does instead:

* runs a cross-process lock (`~/.gemini/.antigravity-switch.lock`) so two switches cannot interleave;
* records the expected identity and hashes in `~/.gemini/antigravity_switch_state.json`;
* polls the four token copies and the two databases every 5 seconds (file watch events on `/mnt/c` are unreliable);
* ignores same-email token refreshes;
* shows a **conflict warning** naming the divergent store instead of switching automatically.

The status bar prefers the surface selected by `antigravityAccountSwitcher.preferredStore` (`standaloneToken` by default, or `cliToken`), and always prefers the account most recently applied by the switcher while that store still exists. It never chooses a winner by modification time.

### Identity rules

* Gmail aliases are canonicalized for comparisons: `user+tag@gmail.com` and `u.ser@gmail.com` collapse to the same canonical address. The original email is still used when writing tokens.
* Each profile stores an `account_id` and a refresh-token fingerprint per token category. Profiles that share a canonical email or a fingerprint are **merged into one** (with `aliases`) instead of creating a second entry.
* A profile menu entry shows its aliases. Labels are unique; a duplicate label is automatically suffixed (`Work 2`).
* A `state.vscdb` is only considered a valid identity when `antigravityAuthStatus.email` and every `lastLoginUsername` / `jetski.onboarding.lastLoginUsername` agree. If they differ, the status bar reports `database-identity-mismatch` and saving/switching is blocked until the account is repaired (apply a profile or sign in again).
* Manual registration requires the typed email to match a token or database identity. It cannot invent an email when the active token belongs to another account.
* The **Add account** flow snapshots the current token files, databases and keyring, signs out, waits for a usable token file from the new login (rejecting multiple identities), then applies the new account to every store. If login is cancelled or fails, the snapshot is restored.
* After every successful switch, the target profile's metadata is refreshed (fingerprints, `account_id`, `db_tokens_by_path`, `complete`). Legacy profiles therefore repair themselves the first time they are applied.

When token files or databases still belong to a different account, saving is blocked with an explicit conflict message. A foreign Windows keyring alone no longer blocks a WSL save; it is reported and reconciled on the next switch. To complete a login instead, use **Add Google Account** or `agy-switch adopt`; for an already-saved profile, use **Reapply target profile** in the menu.

To use three different accounts simultaneously, each surface must run with an isolated profile/data directory. That is not implemented in the current release; see [docs/MASTER-PLAN.md](docs/MASTER-PLAN.md) for why full isolation is not the next core feature.

### Reliability Doctor

The Doctor is the first thing to run when an account appears to flip back after a
switch:

```bash
agy-switch doctor
agy-switch doctor --json
```

It lists the main Antigravity surfaces (`desktop-wsl`, `ide-wsl`, `desktop-win`,
`ide-win`, `agent-hub`, `cli`), their PIDs and start times, and marks any surface
whose process started **before** the last switch. A surface that predates the
switch is still holding the previous refresh token in memory; restart/reload that
surface (or sign in again) before applying the profile again. The Doctor also
reports duplicate main surfaces, store conflicts, keyring/active mismatches and
group/other-readable files in the WSL home. It never modifies state.

### Quota & Dashboard

Open the **Antigravity Accounts** view in the Activity Bar (or run
**Antigravity: Open Accounts Dashboard**) for a rich quota/profile overview.
The status bar also shows a compact Gemini weekly + 5-hour quota indicator;
click it to open the dashboard. Clicking a profile opens the normal manual
switch confirmation; nothing switches automatically.

`agy-switch quota` reads the official CLI `/usage` output (weekly and 5-hour
buckets). It is **read-only**: no rotation, failover, pooling or proxy. Recent
`429` / `RESOURCE_EXHAUSTED` messages in local logs are informational warnings.
If the CLI is unavailable, the view falls back to a local quota cache/log; if
neither exists, it shows **Open Settings > View Usage**.

`agy-switch quota --all` queries every saved account without switching and
prints the Gemini weekly/5-hour buckets plus the Claude/GPT group. Use it before
a long task to avoid switching into an account whose 5-hour bucket is already
exhausted. `agy-switch load` also checks the target's 5-hour bucket and refuses
to switch below 10% unless `--force` is passed.

### Conversation & Chat Sync
* Conversation history is stored in local SQLite databases (`conversation_summaries.db`).
* **In Antigravity IDE:** The sidebar chat list automatically scopes conversations to the currently active workspace directory (`workspace_uris`).
* **In Antigravity 2.0 Desktop:** The left sidebar displays conversations globally across all projects.

---

## 🛠️ Usage Guide

### A. From Antigravity IDE (Visual UI)

1. **Status Bar Menu:**  
   Click the account item in the bottom-right status bar:
   ```text
   $(account) [Work] work@company.com
   ```

2. **Switching Accounts:**
   * Select any saved profile from the list (e.g., `[Personal] personal@example.com`).
   * Confirm the prompt: **`Switch & Reload`**.
   * The window reloads with the selected account active across all surfaces.

3. **Resolving a Conflict:**
   * If the status bar shows a conflict, open the menu and choose **`Reapply [label] email`** under **CONFLICT RESOLUTION**. This writes the target account to every token file and database.
   * If the conflict is a newly signed-in account, choose **`Use newest login: email`** instead.
   * Reload/restart the surface named as divergent if the conflict returns; it is still signed in as the other account.

4. **Adding a New Account:**
   * Click **`Add account`** (dashboard) or **`Add Google Account...`** (menu). Antigravity permits one active Google account at a time, so the extension must sign out of the current one first.
   * Confirm **`Sign Out & Continue`** (or **`Sign In & Continue`** when already signed out). The current profile is saved/refreshed automatically; its token files, databases and keyring are captured before sign-out.
   * In the browser, choose the account you want to add. If the current account is preselected, choose **“Use another account”**.
   * The new account is detected, saved with a label based on the email prefix, applied to the IDE/Desktop/CLI and the window reloads. You can rename the label later.
   * If you cancel or sign-in fails, the previous account is restored and the window reloads. Finish running agent tasks and close other Antigravity windows/CLI sessions before starting.

5. **Saving an Active Account:**
   * Click **`Save Active Account...`** to store the current session into the vault under a custom label (e.g., `Work`, `Personal`, `Contractor`).
   * If the stores disagree, saving is blocked with the full conflict detail. Resolve it first or use the login/reapply flow.

6. **Logging Out:**
   * Click **`Log Out Current Account...`** to disconnect the session without deleting your saved profiles.

7. **Resetting Data:**
   * Click **`Reset / Clear All Switcher Data...`** to perform a clean factory reset of the vault and session data.

8. **Diagnostics:**
   * Click **`Show Diagnostics`** to print paths, runtime support and vault warnings to the "Antigravity Account Switcher" output channel.

9. **Doctor:**
   * Click **`Run Doctor (surfaces, conflicts, permissions)`** to detect running main surfaces that predate the last switch, duplicate main surfaces, store conflicts and unsafe file modes.
   * The JSON report is written to the output channel. Use it when an account flips back after a switch.

---

### B. From the Terminal (`agy-switch` CLI)

```bash
# List all saved profiles and highlight the active account
agy-switch list

# Display the currently active session
agy-switch current

# Save the currently active session as a named profile
agy-switch save "Work"

# Switch active account by email or friendly label
agy-switch load "Personal"
# or
agy-switch load "work@company.com"

# Complete a fresh login: apply the newest token for an account to every surface
agy-switch adopt "work@company.com"
agy-switch adopt "work@company.com" --label "Work Laptop"

# Remove a specific profile from the vault
agy-switch delete "OldProfile"

# Factory reset: clear all profiles and active session tokens
agy-switch clear

# Inspect paths, runtime support and vault warnings
agy-switch diagnostics

# Diagnose running surfaces, stale processes, conflicts and file modes
agy-switch doctor
agy-switch doctor --json

# Official read-only quota (weekly + 5-hour) and local 429 signals
agy-switch quota
agy-switch quota --json
agy-switch quota --local

# Quota for every saved account without switching
agy-switch quota --all

# Refresh expired access tokens in the vault without switching
agy-switch refresh
agy-switch refresh onmultimidiaservice

# Stop orphan agent hubs left behind by old sessions
agy-switch cleanup
agy-switch cleanup --yes

# Switch even when agent hubs are running (use after stopping tasks)
agy-switch load onmultimidiaservice --force

# Print the CLI version
agy-switch --version
```

`agy-switch save` only snapshots a real active session. If the token has no embedded email, pass `--email user@example.com`; an email that does not match the active token is rejected.

`agy-switch load` refuses an incomplete profile and applies a saved profile. `agy-switch adopt` is for a **fresh sign-in**: it finds the newest token file for that account, writes it to all four token copies and both databases, verifies the result, and saves/refreshes the profile. Use it after signing in outside the extension when the other surfaces still show the old account.

---

## 📦 Installation

### Method 1: Using the Automated Installer (Recommended)

From the cloned repository directory:

```bash
./install.sh
```

The installer auto-detects the Windows home (or honours `ANTIGRAVITY_WIN_HOME`), installs into the Windows IDE and WSL server extension folders, removes duplicate/older copies of this extension, and installs the CLI as a real file in `~/.local/bin/agy-switch`.

Preview every action first:

```bash
./install.sh --dry-run
```

The directory copy is the actual installation. If you also want the server CLI to register the VSIX, add `--register-vsix` (some Antigravity server builds crash after registering; the copy still works).

Then reload Antigravity IDE (`Ctrl + Shift + P` → `Developer: Reload Window`).

### Method 2: Installing the VSIX Package Directly

1. In Antigravity IDE, open the Command Palette (`Ctrl + Shift + P`).
2. Type and select **`Extensions: Install from VSIX...`**.
3. Select `antigravity-account-switcher-1.8.13.vsix` located in the repository folder.
4. Reload the window when prompted.

To rebuild the VSIX from source:

```bash
npm run package
```

---

## 🔐 Security & Data

* The vault is **not encrypted**. It is protected by filesystem permissions (`0600`) and must never be committed to Git; the repository `.gitignore` already excludes it.
* The vault stores OAuth access and refresh tokens for every saved account, plus the Antigravity auth status. Treat `~/.gemini/antigravity_profiles.json` as a secret.
* Before each save, the previous vault is copied to `antigravity_profiles.json.bak`. A corrupt vault is preserved as `antigravity_profiles.json.corrupt-<timestamp>.json` instead of being silently discarded.
* Switching accounts writes the target profile's token files and database identity. Database auth keys that the profile does not contain are preserved; token file categories absent from the profile are still removed. If a store cannot be written or verified, the previous state is restored.
* On Windows/WSL, permission enforcement is best-effort. Do not share the Windows user profile with untrusted local users.

---

## 🧪 Testing

```bash
npm test
```

The suite is hermetic: it uses temporary homes and temporary SQLite databases, and never touches your real Antigravity session. The Node tests require `node:sqlite` (Node 22.13+ or Antigravity's bundled runtime); the Python tests use the standard library only.

---

## 🩺 Troubleshooting

* **Keyring not found on WSL:** expected when Antigravity uses file-based token storage. The keyring is optional there and no longer blocks switching. To make Windows IDE/Desktop surfaces follow, sign in once on Windows and save again.
* **Status bar says "Email not detected":** a token exists but has no email claim. Use **Register Email for Active Session** (only accepted when it matches the active token) or sign in again.
* **Database sync unavailable:** the host does not expose `node:sqlite`. Antigravity 1.107+ does; older or embedded hosts may not. Use **Show Diagnostics** to confirm.
* **A switch reports a failure:** the extension does not reload silently on errors. Check the "Antigravity Account Switcher" output channel; when a write fails, the previous session is left intact.
* **The account flips back after a switch:** run `agy-switch doctor`. The report names the surface whose main process started before the last switch; restart/reload it (or sign in again) before reapplying the profile. This is usually the IDE/Desktop/CLI process that still holds the old refresh token.
* **Recovering a profile:** if a vault was corrupt, inspect the generated `.corrupt-*.json` backup before importing it manually.
* **The CLI cannot find the databases:** run `agy-switch diagnostics`. On non-WSL Linux/macOS, database paths are discovered only where Antigravity actually stores `state.vscdb`; file-token switching still works.

---

## 📄 License

This project is open-sourced under the [MIT License](LICENSE).
