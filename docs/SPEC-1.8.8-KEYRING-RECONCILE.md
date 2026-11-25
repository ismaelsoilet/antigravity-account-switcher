# SPEC 1.8.8 — Keyring Reconciliation on Hybrid WSL/Windows Hosts

Status: implemented in 1.8.8 (2026-11-25)
Current build: 1.8.8
Scope: make every switch converge the OS keyring, files and databases, or fail
before claiming success. One manual account at a time; no TOS workarounds.

## 1. TL;DR

The Doctor is correct: the stores really disagree.

| Store | Account |
|---|---|
| WSL + Windows token files | `soilet.ismael@gmail.com` |
| Both `state.vscdb` databases | `soilet.ismael@gmail.com` |
| Windows Credential Manager `gemini:antigravity` | `onlinedistribuidora.servicos@gmail.com` |

The switch state applied at `2026-11-25T18:46:12.678Z` targeted
`soilet.ismael@gmail.com` with `keyring: null`. The keyring was never written.

Root cause: 1.8.7 treats the keyring as optional on WSL. Only the
`onlinedistribuidora` profile ever captured a keyring; `soilet` and
`onmultimidiaservice` have `keyring: null`. A switch to either of them writes
files and databases but leaves the Windows credential on the old account.

This is a policy bug, not a detection bug. The host is not a pure WSL host: the
Windows app/CLI created and may read `gemini:antigravity`. "WSL => optional" is
therefore wrong whenever a credential exists or a Windows surface is running.

## 2. Evidence (2026-11-25, 19:01Z)

* `switchState`: target `soilet.ismael@gmail.com`, applied
  `2026-11-25T18:46:12.678Z`, `keyring: null`, verification
  `keyring.expected: false`.
* Keyring report: `email=onlinedistribuidora.servicos@gmail.com`,
  `hasRefreshToken=true`, `blobLength=579`, `policy=optional`,
  `required=false`.
* Saved profiles: 3 (`soilet`, `onmultimidiaservice`,
  `onlinedistribuidora`). Only `onlinedistribuidora` has a captured keyring.
  The captured blob is byte-identical to the live one (579 bytes), so it has
  not changed since 2026-11-01.
* Doctor: `ok=false`; warnings: 1 `keyring-mismatch`, 2 `store-conflict`,
  7 `stale-surface` (all escalated to error because a conflict exists).
* Surface audit: 3 of the 4 `agent-hub` processes are orphans (`PPID=1`,
  PIDs 1131, 81038, 1170951, up to 5 days old, still listening on ports).
  The IDE WSL server, the Desktop WSL backend and the current hub started
  22–53 s before the switch; the Windows Desktop UI started 36 s after it.
* Keyring provider round-trip against `gemini:antigravity.test` works from
  WSL (write, read back, fingerprint match, delete). Synthesis is viable.

## 3. Root cause

1. **Policy.** `getKeyringPolicy()` (`tokenManager.js:2869-2899`,
   `switch.py:2729`) returns `optional` for every WSL host. `planKeyringRestore()`
   (`tokenManager.js:2901-2922`) returns `skip` when the profile has no keyring,
   and `restoreProfile()` only writes the keyring when a plan action is `write`
   (`tokenManager.js:2124-2209`). The switch is reported as verified because
   keyring verification is disabled when no keyring is written.
2. **Data.** The target profiles have no keyring snapshot, so even a correct
   policy has nothing to write.
3. **Deadlock.** `snapshotActiveAccount()` (`tokenManager.js:1842-1857`) and
   `buildLoginProfile()` (`tokenManager.js:1969-1984`) throw when the live
   keyring belongs to another email. The user cannot capture the missing
   keyring while the stale one exists. The Doctor says "reapply the target
   profile or sign in again", but reapply skips the keyring. This is a loop.
4. **Conflict model.** `detectSessions()` includes the keyring as a normal
   store (`tokenManager.js:799-880`), so one divergence becomes both
   `multiple-emails` and `target-mismatch`. The Doctor expands both into
   separate `store-conflict` errors.
5. **Surface noise.** `evaluateSurfaces()` (`tokenManager.js:2488-2514`) marks
   every process started before `appliedAt` as stale. The Doctor escalates all
   stale surfaces to `error` whenever any conflict exists
   (`tokenManager.js:3570-3577`), then reports `ok=false`
   (`tokenManager.js:3599`). Orphan hubs are not distinguished from live
   surfaces.

## 4. Design decision

Separate three concepts that 1.8.7 conflates:

| Concept | Meaning |
|---|---|
| `required` | Profile completeness. Missing keyring blocks a switch. |
| `mustConverge` | Store consistency. A present credential must match the target. |
| `providerAvailable` | The host can reach Credential Manager. |

On WSL:

* credential absent + no Windows surface -> `optional`; skip is allowed;
* credential present -> `mirror`; `required=false`, `mustConverge=true`;
* profile without keyring + foreign credential -> derive the target keyring
  from the target token, or delete the foreign credential; never leave it.

On native Windows: `managed` / `required=true` (unchanged).

## 5. Fix plan

### 5.1 Policy (JS + Python)

* Replace `wsl-file-storage` with a policy computed from the live credential
  and running surfaces, not the platform alone.
* Return `{ providerAvailable, credentialPresent, policy, required,
  mustConverge, reason }`.
* Keep `required=false` on WSL for profile completeness; add `mustConverge`
  to the switch transaction.
* Cache the credential read for 30 s (already done); one refresh per switch.

### 5.2 Derive a keyring record

Add `deriveKeyringRecord(entry)` in `tokenManager.js` and
`derive_keyring_record()` in `switch.py`:

* source: `standaloneToken`, then `cliToken`, then `oauthCreds`;
* exact shape accepted by the existing provider:
  `{ token: { access_token, token_type, refresh_token, expiry, expires_in },
     auth_method, id_token_email }`;
* drop `writer_id` and unknown fields;
* require a non-empty refresh token, access token and email;
* target `gemini:antigravity`, username `antigravity`, persist from the
  current credential (default 2);
* verify by reading back email + refresh fingerprint;
* never log or return the raw blob outside the vault/provider path.

`planKeyringRestore()` gains actions:

| Situation | Action |
|---|---|
| profile has keyring | `write` (unchanged) |
| profile has no keyring, foreign credential, derivable token | `derive` |
| profile has no keyring, foreign credential, no derivable token | `delete` |
| no credential, no Windows surface | `skip` |
| provider unavailable | `unavailable` |

`restoreProfile()` executes the action inside the existing capture/rollback
transaction. `delete` snapshots the foreign credential first (the profile that
owns it already has a copy; otherwise write it to a 0600 recovery file).

### 5.3 Snapshot / Add account

* Only throw on a foreign keyring when `required` is true (native Windows).
* On WSL `mirror`, save files/DB and record `keyring: null` with a warning; or
  capture the keyring when its email matches the session.
* `buildLoginProfile()` follows the same rule.
* A successful snapshot of the active account should capture the keyring if it
  matches; this closes the "profile has no keyring" gap for future switches.

### 5.4 Detection and Doctor

* Report keyring divergence as its own `keyring-divergence` warning with
  `{ expected, current, target }`; do not emit `multiple-emails` for the
  keyring. `multiple-emails` stays file/DB-only.
* Deduplicate `target-mismatch` against `keyring-divergence`.
* Add `blocking` vs `advisory`:
  * blocking: file/DB identity conflicts, keyring divergence when
    `mustConverge`;
  * advisory: stale surfaces, orphan hubs, permissions, quota, missing
    optional keyring.
* `ok` = no blocking warnings. Add `healthy` = no warnings at all, so normal
  "restart your app" advisories do not read as a broken extension.
* Aggregate stale surfaces into one warning with a PID list; add
  `restartRequired` and `orphanHubs`. Do not escalate all stale surfaces to
  error.
* Classify `agent-hub` with `PPID=1` (or a dead parent) as `orphan`; do not
  count it as a live duplicate.
* Keep `duplicates` for main surfaces only.

### 5.5 Switch state and verification

* Record `keyringStatus`: `written | derived | deleted | skipped | absent |
  unavailable | failed`.
* Record `keyringPolicy` and `mustConverge` in `switchState`.
* `verification.keyring.expected` is true for `written` and `derived`; false
  for `skipped`/`absent`.
* A failed derive/write/verify rolls back files, DBs **and** the keyring to the
  captured state.
* Do not claim success when a Windows surface exists and the keyring was left
  divergent.

### 5.6 UI

* Status bar tooltip: `Keyring: <email> (ok|divergent|absent)`.
* Switch confirmation:
  * if a foreign credential or Windows surface exists, state that the keyring
    will be reconciled to the target;
  * list the surfaces that must be restarted (`restartRequired`);
  * stop saying "optional and will not block" on a host that has a live
    Windows credential.
* "Reapply target profile" must use the reconcile path; otherwise remove the
  hint. Today it cannot fix the mismatch it points to.
* Add `Reconcile stores` / `Fix keyring` command for the current target.
* Add `Clean orphan hubs` with confirmation (only `PPID=1` hubs).
* Never auto-kill the IDE/Desktop UI; ask and tell the user what to reopen.

### 5.7 Keyring parsing hardening

The current PowerShell reader (`tokenManager.js:2553-2613`) concatenates UTF-8
and UTF-16 decodings and takes the first regex email. That can misidentify an
account. Change to:

1. parse the blob as UTF-8 JSON;
2. use `id_token_email`, then `token.email`, then the JWT `email` claim;
3. regex only as a last resort;
4. decode UTF-16LE only if UTF-8 JSON parsing fails;
5. never combine both decodings.

Mirror the same rule in Python.

## 6. Immediate recovery (before 1.8.8 ships)

Back up first (do not skip):

```bash
cp -p ~/.gemini/antigravity_profiles.json \
      ~/.gemini/antigravity_profiles.json.bak-$(date +%Y%m%d-%H%M%S)
chmod 600 ~/.gemini/antigravity_profiles.json.bak-*
```

Then choose one:

* **A — recommended, assisted repair (needs 1.8.8 or a one-off script):**
  derive the `soilet` keyring from its `standaloneToken`, write it, verify the
  email + refresh fingerprint, and update the `soilet` profile with the
  captured keyring. Then close/reopen the Windows app and the IDE.
* **B — no code, converge by switching to the account that owns the keyring:**
  apply `onlinedistribuidora` (its profile carries the keyring). All stores
  converge. Then sign in to `soilet` once on the Windows surface and save.
* **C — fallback:** snapshot the current keyring to a 0600 file, then delete
  `gemini:antigravity`. Windows surfaces will ask for a sign-in; files/DB stay
  on `soilet`.

Do **not** use "Clear all" for this: it deletes session stores instead of
reconciling them.

After recovery:

1. close the Windows IDE (PID 54308), the Windows Desktop UI (PID 66736), the
   WSL IDE server (PID 1303357), the Desktop backend (PID 1304446) and the
   current hub (PID 1303541);
2. kill only the orphan hubs (1131, 81038, 1170951) if present;
3. reopen the surfaces;
4. run `agy-switch doctor` and confirm the keyring email equals the target,
   with no `keyring-divergence` and no `multiple-emails`.

## 7. Test matrix

JavaScript and Python parity:

1. WSL + credential A + target B without keyring + derivable token ->
   `derive`, read back B, A is gone; rollback restores A.
2. WSL + credential A + target B without keyring + no token -> `delete`,
   warning, rollback restores A.
3. WSL + no credential + target B -> `skip`, profile complete.
4. WSL + foreign credential + `snapshotActiveAccount` -> succeeds, keyring
   null, warning (no throw).
5. Native Windows + foreign/missing keyring -> still `required`, still throws.
6. Keyring parser: `id_token_email` wins over regex; UTF-16 blob; blob with two
   emails; invalid JSON.
7. Doctor: one `keyring-divergence`, no duplicate `multiple-emails`; stale
   surfaces aggregated; `ok` true with only advisories; `healthy` false.
8. Orphan hub detection: `PPID=1` -> orphan; live hub -> not orphan.
9. Real provider round-trip on `gemini:antigravity.test` (already passing;
   add to Windows CI).
10. Add-account success/cancel with a foreign credential present.

## 8. Acceptance criteria

* After switching to `soilet`, the keyring email is `soilet`, files and both
  DBs are `soilet`, and Doctor has no `keyring-divergence`/`multiple-emails`.
* No other account's refresh token remains in Credential Manager after a
  successful switch.
* Saving a profile works even when a stale foreign keyring exists.
* A switch with a foreign credential never reports success while leaving it
  divergent.
* `ok` reflects blocking identity problems only; normal "restart your app"
  advisories are `healthy: false` but `ok: true`.
* One keyring read/write per switch; warm switch < 2 s; no process scan in the
  watcher.
* Native Windows behavior and the 1.8.7 Add account flow remain green.

## 9. Rollout

* **1.8.8:** policy + derive/delete + Doctor dedupe + parser hardening +
  tests; install on the four hosts; run the assisted repair on this host.
* **1.8.9:** UI reconcile command, orphan-hub cleanup, dashboard wording.
* **1.9.0:** encrypted vault (DPAPI/Keychain/Secret Service), pending-login
  journal, DB lock preflight, per-surface verification.

## 10. Risks

* A synthesized keyring may be rejected by a future Windows build. Mitigate
  with read-back verification, a `.test` target, rollback and the delete
  fallback.
* Rewriting the keyring can sign out the Windows app. Back up the raw blob and
  keep the owning profile; never delete without a snapshot.
* Killing the wrong hub can break an open IDE window. Only `PPID=1` hubs are
  eligible, and only after confirmation.
* Cross-host clock skew can misclassify surfaces. Keep the conservative
  `appliedAt` comparison, but make it advisory.

## 11. Implementation outcome (this host, 2026-11-25)

* Backups: `antigravity_profiles.json.bak-20261125-162434`,
  `antigravity_switch_state.json.bak-20261125-162434`,
  `antigravity-keyring-20261125-162434.json` (mode `0600`).
* `agy-switch load soilet.ismael@gmail.com` selected `derive`, wrote a 563-byte
  keyring for `soilet`, and verified the email + refresh fingerprint. The
  profile captured the new keyring.
* The three orphan hubs (PIDs 1131, 81038, 1170951) were stopped with SIGTERM.
* Doctor after the repair: `ok: true`, `healthy: false`, no store conflict, no
  keyring mismatch. Remaining advisories: five surfaces started before the last
  switch (restart/reload to reload the token) and a historical 429 signal.
* No production token material was printed or committed; the keyring backup is
  owner-only and contains the previous account's credential.
