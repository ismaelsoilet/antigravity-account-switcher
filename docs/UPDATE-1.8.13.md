# Updating another machine to v1.8.13

This release fixes the quota-burning failure mode caused by stale access tokens
in the vault and by switching accounts while long tasks are running.

## 1. Update the checkout

```bash
cd ~/antigravity-account-switcher
git pull --ff-only
git log -1 --oneline   # should be the v1.8.13 release commit
```

## 2. Install the extension and CLI

```bash
./install.sh
```

The installer copies the extension into every Antigravity surface it finds
(Windows IDE, Antigravity Desktop, WSL server) and installs `agy-switch` in
`~/.local/bin`.

If you prefer a VSIX, use `antigravity-account-switcher-1.8.13.vsix`:

1. Antigravity IDE → Command Palette → `Extensions: Install from VSIX...`
2. Select the VSIX.
3. Reload the window.

## 3. Reload every Antigravity surface

- WSL: Command Palette → `Developer: Reload Window`.
- Windows UI: close and reopen Antigravity IDE (a reload alone may not replace
  the extension host on the Windows side).
- Check that the extension page shows **Version 1.8.13** and the dashboard
  header shows **v1.8.13** (not v1.8.8).

## 4. Refresh the vault and verify

```bash
agy-switch refresh          # renew expired access tokens in every profile
agy-switch doctor           # expect no warnings; restart stale surfaces if any
agy-switch cleanup --yes    # optional: stop orphan agent hubs
agy-switch quota --all      # weekly/5h for every saved account
```

`agy-switch doctor` should report `(none)` under warnings. If it reports stale
surfaces, restart them and run it again.

## 5. T3 Code

The switch writes T3's private Antigravity token copy and restarts its ACP
provider. New T3 Antigravity threads use the new account. Existing threads may
hold the old token; start a new thread after switching.

If T3's ACP log complains about a missing project file, copy the default
project into the provider config:

```bash
T3_PROVIDER=$(find ~/.t3/userdata/providers/antigravity -maxdepth 1 -mindepth 1 -type d | head -1)
mkdir -p "$T3_PROVIDER/config/projects"
cp ~/.gemini/config/projects/default-cli-project.json "$T3_PROVIDER/config/projects/"
```

## 6. Working rules after the update

- Do not switch accounts while Antigravity tasks or T3 Antigravity threads are
  running. Stop them first; the CLI now requires `--force` and the dashboard
  asks for confirmation.
- Do not resume a 400K–500K-token conversation after switching accounts. Start
  a new conversation; otherwise the new account pays the full context again.
- Check `agy-switch quota --all` before a long task. The 5-hour bucket is the
  binding constraint.
- If the 5-hour bucket is below 10%, `agy-switch load` refuses to switch unless
  `--force` is passed.
- Run `agy-switch refresh` after a long period without switching, so the vault
  never writes an expired access token.

## 7. Rollback

The installer keeps the previous extension folder while Antigravity is running.
To roll back, reinstall the previous VSIX or copy the previous folder into the
extension manifest. The CLI can be restored from the git checkout:

```bash
git checkout <previous-tag> -- switch.py
./install.sh
```
