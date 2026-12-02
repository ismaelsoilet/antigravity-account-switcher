'use strict';

const fs = require('fs');
const path = require('path');
const os = require('os');
const crypto = require('crypto');
const { execFile, execFileSync } = require('child_process');

let DatabaseSync = null;
try {
    ({ DatabaseSync } = require('node:sqlite'));
} catch {
    DatabaseSync = null;
}

const DB_AUTH_KEYS = [
    'antigravityUnifiedStateSync.oauthToken',
    'antigravityUnifiedStateSync.userStatus',
    'antigravityUnifiedStateSync.modelCredits',
    'antigravityAuthStatus',
    'google.google-antigravity'
];

const DB_SESSION_KEYS = DB_AUTH_KEYS.filter(key => key !== 'google.google-antigravity');
const FILE_CATEGORIES = ['standaloneToken', 'cliToken', 'oauthCreds', 't3Token'];
const FILE_KEY_ALIASES = {
    cliToken: 'cliToken',
    cli_token: 'cliToken',
    standaloneToken: 'standaloneToken',
    standalone_token: 'standaloneToken',
    oauthCreds: 'oauthCreds',
    oauth_creds: 'oauthCreds',
    t3Token: 't3Token',
    t3_token: 't3Token'
};
const EMAIL_REGEX = /^[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+$/;
const FILE_MODE = 0o600;
const VERSION = '1.8.12';
const SWITCH_STATE_FILE = 'antigravity_switch_state.json';
const SWITCH_LOCK_FILE = '.antigravity-switch.lock';
const SWITCH_LOCK_STALE_MS = 15000;
const SWITCH_LOCK_ATTEMPTS = 3;
const SWITCH_LOCK_RETRY_MS = 200;
const PROFILE_SCHEMA_VERSION = 2;

let lastLoadWarnings = [];

function isValidEmail(value) {
    if (!value || typeof value !== 'string') return false;
    return EMAIL_REGEX.test(value.trim());
}

function normalizeEmail(value) {
    return isValidEmail(value) ? value.trim().toLowerCase() : '';
}

function canonicalEmail(value) {
    const email = normalizeEmail(value);
    if (!email) return '';
    const [local, domain] = email.split('@');
    if (domain === 'gmail.com' || domain === 'googlemail.com') {
        return `${local.split('+')[0].replace(/\./g, '')}@gmail.com`;
    }
    return email;
}

function uniqueStrings(values) {
    return [...new Set(values.filter(value => typeof value === 'string' && value.trim()).map(value => value.trim()))];
}

function tokenFingerprint(token) {
    const payload = getTokenPayload(token);
    if (!payload) return '';
    const secret = nonEmptyString(payload.refresh_token)
        ? payload.refresh_token
        : (nonEmptyString(payload.access_token) ? payload.access_token : '');
    if (!nonEmptyString(secret)) return '';
    return crypto.createHash('sha256').update(secret).digest('hex');
}

function clone(value) {
    return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function delay(ms) {
    return new Promise(resolve => setTimeout(resolve, ms));
}

function readdirSafe(dir) {
    try {
        return fs.readdirSync(dir, { withFileTypes: true });
    } catch {
        return [];
    }
}

function isWindowsSystemUser(name) {
    return /^(public|default|default user|all users|desktop\.ini)$/i.test(name);
}

let resolvedWindowsHome = null;
let resolvedWindowsHomeAt = 0;

function resolveCurrentWindowsHome() {
    if (process.platform !== 'linux') return null;
    const now = Date.now();
    if (resolvedWindowsHome !== null && now - resolvedWindowsHomeAt < 60000) {
        return resolvedWindowsHome || null;
    }
    resolvedWindowsHomeAt = now;
    resolvedWindowsHome = '';

    try {
        const raw = execFileSync('cmd.exe', ['/c', 'echo %USERPROFILE%'], {
            encoding: 'utf-8',
            timeout: 1500,
            stdio: ['ignore', 'pipe', 'ignore']
        }).trim();
        if (!raw) return null;
        const converted = execFileSync('wslpath', ['-u', raw], {
            encoding: 'utf-8',
            timeout: 1500,
            stdio: ['ignore', 'pipe', 'ignore']
        }).trim();
        if (converted && fs.existsSync(converted)) {
            resolvedWindowsHome = converted;
            return converted;
        }
    } catch {}
    return null;
}

function getWindowsHomeDirs() {
    if (process.platform === 'win32') return [];

    if (process.env.ANTIGRAVITY_WIN_HOME) {
        return process.env.ANTIGRAVITY_WIN_HOME.split(path.delimiter).filter(Boolean);
    }

    const current = resolveCurrentWindowsHome();
    if (current) return [current];

    const roots = [];
    if (process.platform === 'linux') roots.push('/mnt/c/Users');
    try {
        const parent = path.dirname(os.homedir());
        if (/[\\/]Users$/i.test(parent)) roots.push(parent);
    } catch {}

    const homes = [];
    for (const root of new Set(roots)) {
        for (const entry of readdirSafe(root)) {
            if (!entry.isDirectory() || isWindowsSystemUser(entry.name)) continue;
            const full = path.join(root, entry.name);
            const looksUsed = ['.gemini', '.antigravity-ide', '.antigravity']
                .some(name => fs.existsSync(path.join(full, name)));
            if (looksUsed) homes.push(full);
        }
    }
    return homes;
}

let homeCache = { key: null, value: null };

function getHomeCacheKey() {
    return `${process.env.AGY_SWITCH_HOME || ''}|${process.env.HOME || ''}|${os.homedir()}`;
}

function refreshPaths() {
    homeCache = { key: null, value: null };
    resolvedWindowsHome = null;
    resolvedWindowsHomeAt = 0;
}

function getAllCandidateHomeDirs() {
    const cacheKey = getHomeCacheKey();
    if (homeCache.key === cacheKey && homeCache.value) {
        return [...homeCache.value];
    }

    const explicit = process.env.AGY_SWITCH_HOME;
    if (explicit) {
        const homes = [...new Set(explicit.split(path.delimiter).map(item => item.trim()).filter(Boolean))];
        homeCache = { key: cacheKey, value: homes };
        return [...homes];
    }

    const candidates = [];
    for (const home of [os.homedir(), process.env.HOME, process.env.USERPROFILE]) {
        if (home) candidates.push(home);
    }
    candidates.push(...getWindowsHomeDirs());

    const valid = [];
    for (const home of new Set(candidates)) {
        try {
            if (fs.existsSync(home)) valid.push(path.resolve(home));
        } catch {}
    }
    homeCache = { key: cacheKey, value: [...new Set(valid)] };
    return [...homeCache.value];
}

function getGeminiDirs() {
    return [...new Set(getAllCandidateHomeDirs().map(home => path.join(home, '.gemini')))];
}

function getTokenFilePaths() {
    const paths = { cliToken: [], standaloneToken: [], oauthCreds: [], t3Token: [] };
    for (const geminiDir of getGeminiDirs()) {
        paths.cliToken.push(path.join(geminiDir, 'antigravity-cli', 'antigravity-oauth-token'));
        paths.standaloneToken.push(path.join(geminiDir, 'jetski-standalone-oauth-token'));
        paths.oauthCreds.push(path.join(geminiDir, 'oauth_creds.json'));
    }
    for (const home of getAllCandidateHomeDirs()) {
        const base = path.join(home, '.t3', 'userdata', 'providers', 'antigravity');
        for (const entry of readdirSafe(base)) {
            if (!entry.isDirectory()) continue;
            const acpDir = path.join(base, entry.name, 'antigravity-acp');
            if (fs.existsSync(acpDir)) {
                paths.t3Token.push(path.join(acpDir, 'antigravity-oauth-token'));
            }
        }
    }
    return {
        cliToken: [...new Set(paths.cliToken)],
        standaloneToken: [...new Set(paths.standaloneToken)],
        oauthCreds: [...new Set(paths.oauthCreds)],
        t3Token: [...new Set(paths.t3Token)]
    };
}

function getDbPaths() {
    const explicit = process.env.AGY_SWITCH_DB_PATHS;
    if (explicit) {
        return [...new Set(explicit.split(path.delimiter).map(item => item.trim()).filter(Boolean))];
    }

    const candidates = [];
    for (const home of getAllCandidateHomeDirs()) {
        candidates.push(path.join(home, 'AppData', 'Roaming', 'Antigravity IDE', 'User', 'globalStorage', 'state.vscdb'));
        candidates.push(path.join(home, 'AppData', 'Roaming', 'Antigravity', 'User', 'globalStorage', 'state.vscdb'));
        candidates.push(path.join(home, '.config', 'Antigravity IDE', 'User', 'globalStorage', 'state.vscdb'));
        candidates.push(path.join(home, '.config', 'Antigravity', 'User', 'globalStorage', 'state.vscdb'));
        candidates.push(path.join(home, 'Library', 'Application Support', 'Antigravity IDE', 'User', 'globalStorage', 'state.vscdb'));
        candidates.push(path.join(home, 'Library', 'Application Support', 'Antigravity', 'User', 'globalStorage', 'state.vscdb'));
    }
    if (process.env.APPDATA) {
        candidates.push(path.join(process.env.APPDATA, 'Antigravity IDE', 'User', 'globalStorage', 'state.vscdb'));
        candidates.push(path.join(process.env.APPDATA, 'Antigravity', 'User', 'globalStorage', 'state.vscdb'));
    }

    const valid = [];
    for (const candidate of new Set(candidates)) {
        try {
            if (fs.existsSync(candidate)) valid.push(candidate);
        } catch {}
    }
    return [...new Set(valid)];
}

function getProfilesFilePaths() {
    return [...new Set(getGeminiDirs().map(dir => path.join(dir, 'antigravity_profiles.json')))];
}

function getSwitchStatePaths() {
    return [...new Set(getGeminiDirs().map(dir => path.join(dir, SWITCH_STATE_FILE)))];
}

function getLockPaths() {
    return [...new Set(getGeminiDirs().map(dir => path.join(dir, SWITCH_LOCK_FILE)))];
}

function initialize() {
    refreshPaths();
    return {
        homes: getAllCandidateHomeDirs(),
        geminiDirs: getGeminiDirs(),
        dbPaths: getDbPaths(),
        tokenPaths: getTokenFilePaths()
    };
}

function isDbSupportAvailable() {
    return Boolean(DatabaseSync);
}

function statSafe(filePath) {
    try {
        return fs.statSync(filePath);
    } catch {
        return null;
    }
}

function sha256(text) {
    return crypto.createHash('sha256').update(text).digest('hex');
}

function storeHomeLabel(filePath) {
    if (filePath.startsWith('/mnt/c/') || /^[A-Za-z]:[\\/]/.test(filePath)) return 'win';
    if (process.platform === 'win32') return 'win';
    return 'wsl';
}

function sleepSync(ms) {
    try {
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
    } catch {
        const end = Date.now() + ms;
        while (Date.now() < end) {}
    }
}

function acquireSwitchLock() {
    const targets = getLockPaths().sort();
    const acquired = [];

    const tryAcquire = () => {
        for (const lockPath of targets) {
            fs.mkdirSync(path.dirname(lockPath), { recursive: true });
            try {
                const fd = fs.openSync(lockPath, 'wx', FILE_MODE);
                try {
                    fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, at: Date.now() }));
                } finally {
                    fs.closeSync(fd);
                }
                acquired.push(lockPath);
            } catch (error) {
                if (error.code !== 'EEXIST') throw error;
                const stat = statSafe(lockPath);
                if (stat && Date.now() - stat.mtimeMs > SWITCH_LOCK_STALE_MS) {
                    try {
                        fs.unlinkSync(lockPath);
                    } catch {}
                    const fd = fs.openSync(lockPath, 'wx', FILE_MODE);
                    try {
                        fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, at: Date.now() }));
                    } finally {
                        fs.closeSync(fd);
                    }
                    acquired.push(lockPath);
                    continue;
                }
                throw new Error(`Another account switch is in progress (${lockPath}).`);
            }
        }
    };

    let lastError = null;
    for (let attempt = 0; attempt < SWITCH_LOCK_ATTEMPTS; attempt += 1) {
        try {
            tryAcquire();
            let released = false;
            return {
                release() {
                    if (released) return;
                    released = true;
                    for (const lockPath of acquired.reverse()) {
                        try {
                            fs.unlinkSync(lockPath);
                        } catch {}
                    }
                }
            };
        } catch (error) {
            lastError = error;
            for (const lockPath of acquired.splice(0)) {
                try {
                    fs.unlinkSync(lockPath);
                } catch {}
            }
            if (attempt < SWITCH_LOCK_ATTEMPTS - 1) sleepSync(SWITCH_LOCK_RETRY_MS);
        }
    }
    throw lastError || new Error('Could not acquire the account switch lock.');
}

function normalizeStoreCategory(value) {
    const raw = typeof value === 'string' ? value.trim() : '';
    if (raw === 'cliToken' || raw === 'cli') return 'cliToken';
    if (raw === 'oauthCreds' || raw === 'oauth') return 'oauthCreds';
    return 'standaloneToken';
}

function getLastLoadWarnings() {
    return [...lastLoadWarnings];
}

function readSwitchState() {
    for (const statePath of getSwitchStatePaths()) {
        try {
            if (!fs.existsSync(statePath)) continue;
            const parsed = JSON.parse(fs.readFileSync(statePath, 'utf-8'));
            if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
        } catch {}
    }
    return {};
}

function writeSwitchState(state) {
    const data = JSON.stringify(state, null, 2);
    const written = [];
    const failed = [];
    for (const statePath of getSwitchStatePaths()) {
        try {
            writeFileAtomic(statePath, data, FILE_MODE);
            written.push(statePath);
        } catch (error) {
            failed.push(`${statePath}: ${error.message}`);
        }
    }
    if (failed.length > 0) {
        lastLoadWarnings.push(`Could not persist the switch state: ${failed.join(' | ')}`);
    }
    return { written, failed };
}

function clearSwitchState() {
    const failed = [];
    for (const statePath of getSwitchStatePaths()) {
        try {
            if (fs.existsSync(statePath)) fs.unlinkSync(statePath);
        } catch (error) {
            failed.push(`${statePath}: ${error.message}`);
        }
    }
    return { failed };
}

function getStoreMtimeSignature() {
    const parts = [];
    for (const category of FILE_CATEGORIES) {
        for (const tokenPath of getTokenFilePaths()[category]) {
            const stat = statSafe(tokenPath);
            parts.push(`${tokenPath}:${stat ? stat.mtimeMs : 0}:${stat ? stat.size : 0}`);
        }
    }
    for (const dbPath of getDbPaths()) {
        const stat = statSafe(dbPath);
        parts.push(`${dbPath}:${stat ? stat.mtimeMs : 0}:${stat ? stat.size : 0}`);
    }
    return sha256(parts.join('|'));
}

function getStoreSnapshot() {
    const files = [];
    for (const category of FILE_CATEGORIES) {
        for (const tokenPath of getTokenFilePaths()[category]) {
            const stat = statSafe(tokenPath);
            if (!stat) {
                files.push({ path: tokenPath, category, exists: false, email: '', sha256: '', mtimeMs: 0 });
                continue;
            }
            let content = '';
            try {
                content = fs.readFileSync(tokenPath, 'utf-8');
            } catch {}
            const parsed = safeJsonParse(content);
            files.push({
                path: tokenPath,
                category,
                exists: true,
                email: parsed ? extractEmailFromToken(parsed) : '',
                sha256: sha256(content),
                mtimeMs: stat.mtimeMs
            });
        }
    }
    const databases = readDbStores().map(store => ({
        path: store.path,
        email: store.email,
        identityEmails: store.identityEmails || [],
        identityConflict: Boolean(store.identityConflict),
        hasOauthToken: Boolean(store.hasOauthToken),
        mtimeMs: store.mtimeMs
    }));
    return { files, databases };
}

function diffAgainstSwitchState(state) {
    const targetEmail = state && state.targetEmail ? state.targetEmail : '';
    if (!targetEmail) {
        return { targetEmail: '', refreshes: [], conflicts: [], missing: [] };
    }

    const snapshot = getStoreSnapshot();
    const expected = new Map((state.files || []).map(file => [file.path, file]));
    const refreshes = [];
    const conflicts = [];
    const missing = [];

    const targetCanonical = canonicalEmail(targetEmail);

    for (const file of snapshot.files) {
        if (file.category === 't3Token') continue;
        const previous = expected.get(file.path);
        if (!previous || !previous.exists) {
            if (file.exists && file.email && canonicalEmail(file.email) !== targetCanonical) {
                conflicts.push({
                    kind: 'file',
                    path: file.path,
                    category: file.category,
                    email: file.email,
                    expectedEmail: targetEmail
                });
            }
            continue;
        }
        if (!file.exists) {
            missing.push({ kind: 'file', path: file.path, category: file.category });
            continue;
        }
        if (file.email && canonicalEmail(file.email) !== targetCanonical) {
            conflicts.push({
                kind: 'file',
                path: file.path,
                category: file.category,
                email: file.email,
                expectedEmail: targetEmail
            });
            continue;
        }
        if (file.sha256 !== previous.sha256) {
            refreshes.push({
                kind: 'file',
                path: file.path,
                category: file.category,
                email: file.email,
                expectedEmail: targetEmail
            });
        }
    }

    for (const database of snapshot.databases) {
        const currentEmails = (database.identityEmails || []).length > 0
            ? database.identityEmails
            : (database.email ? [database.email] : []);
        if (currentEmails.length > 1 || currentEmails.some(email => canonicalEmail(email) !== targetCanonical)) {
            conflicts.push({
                kind: 'database',
                path: database.path,
                email: currentEmails.join(', '),
                emails: currentEmails,
                expectedEmail: targetEmail
            });
        }
    }

    for (const expectedDatabase of (state.databases || [])) {
        if (!snapshot.databases.some(database => database.path === expectedDatabase.path)) {
            missing.push({ kind: 'database', path: expectedDatabase.path });
        }
    }

    return { targetEmail, refreshes, conflicts, missing };
}

function buildSwitchState(entry, verification, options = {}) {
    const snapshot = getStoreSnapshot();
    const effectiveKeyring = options.keyring !== undefined ? options.keyring : entry.keyring;
    return {
        version: 1,
        targetEmail: entry.email,
        targetLabel: entry.label || entry.email.split('@')[0],
        appliedAt: new Date().toISOString(),
        pid: process.pid,
        platform: process.platform,
        complete: Boolean(entry.complete),
        files: snapshot.files,
        databases: snapshot.databases,
        keyring: redactedKeyringRecord(effectiveKeyring),
        keyringStatus: options.keyringStatus || (effectiveKeyring ? 'written' : 'absent'),
        keyringPolicy: options.keyringPolicy || '',
        keyringMustConverge: Boolean(options.mustConverge),
        verification: {
            ok: Boolean(verification && verification.ok),
            files: verification ? verification.files : [],
            missingFiles: verification ? verification.missingFiles : [],
            databases: verification ? verification.dbs : [],
            keyring: verification ? verification.keyring : null,
            keyringExpected: Boolean(verification && verification.keyringExpected)
        }
    };
}

function decodeJwtPayload(jwt) {
    if (!jwt || typeof jwt !== 'string') return null;
    const parts = jwt.split('.');
    if (parts.length < 2) return null;
    try {
        let base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
        while (base64.length % 4 !== 0) base64 += '=';
        return JSON.parse(Buffer.from(base64, 'base64').toString('utf-8'));
    } catch {
        return null;
    }
}

function getTokenPayload(content) {
    if (!content || typeof content !== 'object') return null;
    return content.token && typeof content.token === 'object' ? content.token : content;
}

function nonEmptyString(value) {
    return typeof value === 'string' && value.trim().length > 0;
}

function parseExpiry(value) {
    if (value === null || value === undefined || value === '') return null;
    if (typeof value === 'number' && Number.isFinite(value)) {
        return new Date(value > 1e12 ? value : value * 1000);
    }
    if (typeof value === 'string') {
        const trimmed = value.trim();
        if (!trimmed) return null;
        const numeric = Number(trimmed);
        if (Number.isFinite(numeric)) {
            return new Date(numeric > 1e12 ? numeric : numeric * 1000);
        }
        const parsed = new Date(trimmed);
        return Number.isNaN(parsed.getTime()) ? null : parsed;
    }
    return null;
}

function isAccessTokenExpired(content) {
    const payload = getTokenPayload(content);
    if (!payload) return false;
    const expiry = parseExpiry(payload.expiry ?? payload.expires_at ?? payload.expiresAt);
    return expiry ? expiry.getTime() <= Date.now() : false;
}

function hasTokenStrings(content) {
    const payload = getTokenPayload(content);
    if (!payload) return false;
    return nonEmptyString(payload.access_token) || nonEmptyString(payload.refresh_token);
}

function hasUsableTokens(content) {
    const payload = getTokenPayload(content);
    if (!payload) return false;
    if (nonEmptyString(payload.refresh_token)) return true;
    if (!nonEmptyString(payload.access_token)) return false;
    return !isAccessTokenExpired(content);
}

function extractEmailFromToken(content) {
    if (!content || typeof content !== 'object') return '';
    if (isValidEmail(content.id_token_email)) return normalizeEmail(content.id_token_email);
    if (isValidEmail(content.email)) return normalizeEmail(content.email);

    const payload = getTokenPayload(content);
    if (payload && payload.id_token) {
        const decoded = decodeJwtPayload(payload.id_token);
        if (decoded && isValidEmail(decoded.email)) return normalizeEmail(decoded.email);
    }
    if (content.id_token) {
        const decoded = decodeJwtPayload(content.id_token);
        if (decoded && isValidEmail(decoded.email)) return normalizeEmail(decoded.email);
    }
    return '';
}

function toText(value) {
    if (value === null || value === undefined) return null;
    if (typeof value === 'string') return value;
    if (Buffer.isBuffer(value)) return value.toString('utf-8');
    return String(value);
}

function safeJsonParse(text) {
    try {
        return JSON.parse(text);
    } catch {
        return null;
    }
}

function readDbStore(dbPath) {
    if (!DatabaseSync) return null;
    let db;
    try {
        db = openDatabase(dbPath, true, 1000);
        const statement = db.prepare('SELECT value FROM ItemTable WHERE key = ?');
        const tokens = {};
        for (const key of DB_AUTH_KEYS) {
            const row = statement.get(key);
            const text = row ? toText(row.value) : null;
            if (text !== null) tokens[key] = text;
        }

        let authStatusEmail = '';
        const status = safeJsonParse(tokens['antigravityAuthStatus'] || '');
        if (status && isValidEmail(status.email)) authStatusEmail = normalizeEmail(status.email);

        const onboardingEmails = [];
        const google = safeJsonParse(tokens['google.google-antigravity'] || '');
        const storage = google && google['antigravity-storage'];
        if (storage && typeof storage === 'object') {
            for (const key of [
                'agy.onboarding.lastLoginUsername',
                'jetski.onboarding.lastLoginUsername',
                'onboarding.lastLoginUsername',
                'lastLoginUsername'
            ]) {
                if (isValidEmail(storage[key])) onboardingEmails.push(normalizeEmail(storage[key]));
            }
        }

        const identityEmails = uniqueStrings([authStatusEmail, ...onboardingEmails]);
        const identityConflict = identityEmails.length > 1;
        const email = identityConflict ? '' : (identityEmails[0] || '');

        const stat = statSafe(dbPath);
        const rawOauthToken = tokens['antigravityUnifiedStateSync.oauthToken'];
        const hasOauthToken = typeof rawOauthToken === 'string'
            && rawOauthToken.trim().length > 2
            && rawOauthToken.trim() !== '{}'
            && rawOauthToken.trim() !== 'null';
        const hasIdentity = Boolean(tokens['antigravityAuthStatus'] || tokens['google.google-antigravity']);
        return {
            path: dbPath,
            kind: 'database',
            category: 'database',
            home: storeHomeLabel(dbPath),
            email,
            authStatusEmail,
            identityEmails,
            identityConflict,
            tokens,
            mtimeMs: stat ? stat.mtimeMs : 0,
            size: stat ? stat.size : 0,
            usable: true,
            hasToken: hasOauthToken,
            hasIdentity,
            hasOauthToken,
            needsEmail: !email
        };
    } catch {
        return null;
    } finally {
        try {
            if (db) db.close();
        } catch {}
    }
}

function readDbStores() {
    return getDbPaths().map(readDbStore).filter(Boolean);
}

function readCurrentDbTokensByPath() {
    const output = {};
    for (const store of readDbStores()) output[store.path] = store.tokens;
    return output;
}

function readTokenStore(category, tokenPath) {
    const stat = statSafe(tokenPath);
    if (!stat || !stat.isFile()) return null;
    let content;
    try {
        content = JSON.parse(fs.readFileSync(tokenPath, 'utf-8'));
    } catch {
        return null;
    }
    if (!hasTokenStrings(content)) return null;
    const email = extractEmailFromToken(content);
    return {
        path: tokenPath,
        kind: 'file',
        category,
        home: storeHomeLabel(tokenPath),
        email,
        canonicalEmail: canonicalEmail(email),
        fingerprint: tokenFingerprint(content),
        mtimeMs: stat.mtimeMs,
        size: stat.size,
        usable: hasUsableTokens(content),
        hasToken: true,
        needsEmail: !email
    };
}

function readFileStores() {
    const output = [];
    const paths = getTokenFilePaths();
    for (const category of FILE_CATEGORIES) {
        // T3's copy mirrors the CLI token; it is not an independent identity
        // store and must never block a switch or create a conflict.
        if (category === 't3Token') continue;
        for (const tokenPath of paths[category]) {
            const store = readTokenStore(category, tokenPath);
            if (store) output.push(store);
        }
    }
    return output;
}

function selectPrimaryStore(stores, targetEmail, preferredStore) {
    if (!stores.length) return null;
    if (targetEmail) {
        const wanted = canonicalEmail(targetEmail);
        const exact = stores.find(store => canonicalEmail(store.email) === wanted);
        if (exact) return exact;
    }
    const order = normalizeStoreCategory(preferredStore) === 'cliToken'
        ? ['cliToken', 'standaloneToken', 'oauthCreds']
        : ['standaloneToken', 'cliToken', 'oauthCreds'];
    for (const category of order) {
        const hit = stores.find(store => store.category === category && store.email);
        if (hit) return hit;
    }
    const withEmail = stores.find(store => store.email);
    if (withEmail) return withEmail;
    return stores[0];
}

function detectSessions(options = {}) {
    const dbStores = readDbStores();
    const dbIdentityEmails = uniqueStrings(dbStores.flatMap(store => store.identityEmails || []));
    const dbEmail = dbIdentityEmails.length === 1 ? dbIdentityEmails[0] : '';
    const fileStores = readFileStores().map(store => (
        !store.email && dbEmail
            ? { ...store, email: dbEmail, canonicalEmail: canonicalEmail(dbEmail), needsEmail: false }
            : store
    ));
    let keyringStore = null;
    if (options.includeKeyring) {
        const keyringProvider = getKeyringProvider();
        if (keyringProvider && keyringProvider.available) {
            const record = getKeyringCredential({ refresh: false });
            if (record) {
                keyringStore = {
                    path: `keyring://${record.target}`,
                    kind: 'keyring',
                    category: 'keyring',
                    home: 'win',
                    email: record.email,
                    canonicalEmail: canonicalEmail(record.email),
                    fingerprint: record.refreshFingerprint || '',
                    mtimeMs: 0,
                    size: record.blobLength || 0,
                    usable: true,
                    hasToken: true,
                    hasIdentity: true,
                    hasOauthToken: false,
                    needsEmail: false
                };
            }
        }
    }
    const stores = [...fileStores, ...dbStores, ...(keyringStore ? [keyringStore] : [])];
    const usable = stores.filter(store => store.usable && store.hasToken && !store.identityConflict);

    const identityEntries = [];
    for (const store of stores) {
        const emails = store.kind === 'database'
            ? (store.identityEmails || [])
            : (store.email ? [store.email] : []);
        for (const email of emails) {
            identityEntries.push({
                path: store.path,
                category: store.category,
                home: store.home,
                email
            });
        }
    }
    const primaryEntries = identityEntries.filter(entry => entry.category !== 'keyring');
    const keyringEntries = identityEntries.filter(entry => entry.category === 'keyring');

    const state = readSwitchState();
    const primary = selectPrimaryStore(
        usable,
        state.targetEmail || '',
        options.preferredStore || 'standaloneToken'
    );

    const emails = uniqueStrings(primaryEntries.map(entry => entry.email));
    const conflicts = [];
    if (emails.length > 1) {
        conflicts.push({ type: 'multiple-emails', emails, stores: primaryEntries });
    }
    for (const store of stores) {
        if (store.identityConflict) {
            conflicts.push({
                type: 'database-identity-mismatch',
                path: store.path,
                home: store.home,
                emails: store.identityEmails || []
            });
        }
    }
    if (state.targetEmail && emails.some(email => email !== state.targetEmail)) {
        conflicts.push({
            type: 'target-mismatch',
            targetEmail: state.targetEmail,
            emails,
            stores: primaryEntries.filter(entry => entry.email !== state.targetEmail)
        });
    }
    const expectedKeyringEmail = state.targetEmail || (primary ? primary.email : '');
    const keyringEntry = keyringEntries[0] || null;
    if (
        keyringEntry
        && expectedKeyringEmail
        && canonicalEmail(keyringEntry.email) !== canonicalEmail(expectedKeyringEmail)
    ) {
        conflicts.push({
            type: 'keyring-mismatch',
            targetEmail: expectedKeyringEmail,
            email: keyringEntry.email,
            emails: uniqueStrings([expectedKeyringEmail, keyringEntry.email]),
            stores: keyringEntries
        });
    }

    return {
        isActive: Boolean(primary && primary.usable && primary.email),
        hasToken: Boolean(primary && primary.hasToken),
        needsEmail: Boolean(primary && primary.needsEmail),
        email: primary ? primary.email : '',
        canonicalEmail: primary ? canonicalEmail(primary.email) : '',
        source: primary ? primary.path : null,
        category: primary ? primary.category : null,
        fingerprint: primary ? primary.fingerprint : '',
        mtimeMs: primary ? primary.mtimeMs : 0,
        targetEmail: state.targetEmail || '',
        stores: stores.map(store => ({
            path: store.path,
            kind: store.kind,
            category: store.category,
            home: store.home,
            email: store.email,
            canonicalEmail: store.canonicalEmail || '',
            fingerprint: store.fingerprint || '',
            authStatusEmail: store.authStatusEmail || '',
            identityEmails: store.identityEmails || [],
            identityConflict: Boolean(store.identityConflict),
            mtimeMs: store.mtimeMs,
            size: store.size,
            usable: store.usable,
            hasToken: store.hasToken,
            hasIdentity: Boolean(store.hasIdentity),
            hasOauthToken: Boolean(store.hasOauthToken),
            needsEmail: store.needsEmail
        })),
        conflicts
    };
}

function detectActiveSession(options) {
    return detectSessions(options);
}

function detectActiveEmail() {
    return detectActiveSession().email;
}

function normalizeFileTokens(raw) {
    const output = { cliToken: null, standaloneToken: null, oauthCreds: null, t3Token: null };
    if (!raw || typeof raw !== 'object') return output;

    for (const [key, value] of Object.entries(raw)) {
        const canonical = FILE_KEY_ALIASES[key];
        if (!canonical) continue;
        let token = value;
        if (typeof token === 'string') token = safeJsonParse(token);
        if (!token || typeof token !== 'object') continue;
        if (!hasTokenStrings(token)) continue;
        output[canonical] = clone(token);
    }

    if (!output.standaloneToken && output.cliToken) {
        output.standaloneToken = clone(output.cliToken);
    }
    if (!output.cliToken && output.standaloneToken) {
        output.cliToken = clone(output.standaloneToken);
    }
    if (!output.t3Token && output.cliToken) {
        output.t3Token = clone(output.cliToken);
    }
    if (output.t3Token) {
        delete output.t3Token.writer_id;
    }
    return output;
}

function normalizeDbTokens(raw) {
    const output = {};
    if (!raw || typeof raw !== 'object') return output;
    for (const [key, value] of Object.entries(raw)) {
        if (value === null || value === undefined) continue;
        const text = toText(value);
        if (text !== null) output[key] = text;
    }
    return output;
}

function normalizeProfileEntry(raw, fallbackKey) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const email = normalizeEmail(raw.email || fallbackKey);
    if (!email) return null;

    const dbTokens = normalizeDbTokens(raw.db_tokens || raw.tokens);
    const fileTokens = normalizeFileTokens(raw.file_tokens);
    const label = typeof raw.label === 'string' && raw.label.trim()
        ? raw.label.trim()
        : (typeof raw.name === 'string' && raw.name.trim() ? raw.name.trim() : email.split('@')[0]);

    const aliases = Array.isArray(raw.aliases)
        ? uniqueStrings(raw.aliases.filter(isValidEmail).map(normalizeEmail))
        : [];
    const keyring = normalizeKeyringRecord(raw.keyring, email);
    const fingerprints = {};
    if (raw.fingerprints && typeof raw.fingerprints === 'object' && !Array.isArray(raw.fingerprints)) {
        for (const [key, value] of Object.entries(raw.fingerprints)) {
            if (key === 'keyring') {
                if (typeof value === 'string' && value.trim()) fingerprints.keyring = value.trim();
                continue;
            }
            const canonical = FILE_KEY_ALIASES[key];
            if (canonical && typeof value === 'string' && value.trim()) {
                fingerprints[canonical] = value.trim();
            }
        }
    }
    if (!fingerprints.keyring && keyring && keyring.refreshFingerprint) {
        fingerprints.keyring = keyring.refreshFingerprint;
    }

    return {
        ...raw,
        email,
        label,
        saved_at: typeof raw.saved_at === 'string' ? raw.saved_at : '',
        aliases,
        fingerprints,
        account_id: typeof raw.account_id === 'string' ? raw.account_id.trim() : '',
        db_tokens: dbTokens,
        file_tokens: fileTokens,
        tokens: dbTokens,
        keyring: keyring || null
    };
}

function profileIdentitySet(profile) {
    const set = new Set();
    if (profile.email) set.add(`email:${canonicalEmail(profile.email)}`);
    for (const alias of profile.aliases || []) {
        if (isValidEmail(alias)) set.add(`email:${canonicalEmail(alias)}`);
    }
    for (const fingerprint of Object.values(profile.fingerprints || {})) {
        if (fingerprint) set.add(`fp:${fingerprint}`);
    }
    if (profile.account_id) set.add(`id:${profile.account_id}`);
    return set;
}

function findProfileByIdentity(profiles, entry) {
    const wanted = profileIdentitySet(entry);
    if (wanted.size === 0) return null;
    for (const profile of Object.values(profiles)) {
        const existing = profileIdentitySet(profile);
        if ([...wanted].some(key => existing.has(key))) return profile;
    }
    return null;
}

function mergeProfileEntries(existing, incoming) {
    const newer = (incoming.saved_at || '') >= (existing.saved_at || '') ? incoming : existing;
    const older = newer === incoming ? existing : incoming;
    const primaryEmail = String(existing.email || '').toLowerCase();
    const aliases = uniqueStrings([
        ...(existing.aliases || []),
        ...(incoming.aliases || []),
        existing.email,
        incoming.email
    ]).filter(alias => alias.toLowerCase() !== primaryEmail);

    return {
        ...older,
        ...newer,
        email: existing.email,
        label: existing.label || incoming.label,
        aliases,
        fingerprints: { ...(existing.fingerprints || {}), ...(incoming.fingerprints || {}) },
        account_id: existing.account_id || incoming.account_id,
        db_tokens: newer.db_tokens || older.db_tokens,
        db_tokens_by_path: newer.db_tokens_by_path || older.db_tokens_by_path,
        file_tokens: newer.file_tokens || older.file_tokens,
        tokens: newer.tokens || older.tokens,
        keyring: newer.keyring || older.keyring || null,
        complete: newer.complete !== undefined ? newer.complete : older.complete,
        saved_at: newer.saved_at || older.saved_at
    };
}

function normalizeProfilesMap(profiles) {
    const byEmail = {};
    if (!profiles || typeof profiles !== 'object') return byEmail;
    for (const [key, value] of Object.entries(profiles)) {
        const entry = normalizeProfileEntry(value, key);
        if (!entry) continue;
        const previous = byEmail[entry.email];
        if (!previous || (entry.saved_at && (!previous.saved_at || entry.saved_at >= previous.saved_at))) {
            byEmail[entry.email] = entry;
        }
    }

    const output = {};
    const ordered = Object.values(byEmail).sort((left, right) => (
        String(right.saved_at || '').localeCompare(String(left.saved_at || ''))
    ));
    for (const profile of ordered) {
        const existing = findProfileByIdentity(output, profile);
        if (existing && existing.email !== profile.email) {
            output[existing.email] = mergeProfileEntries(existing, profile);
        } else {
            output[profile.email] = profile;
        }
    }
    return output;
}

function assessProfileCompleteness(entry, options = {}) {
    const policy = options.policy || getKeyringPolicy();
    const fileTokens = normalizeFileTokens(entry && entry.file_tokens);
    const tokenOk = Boolean(fileTokens.standaloneToken || fileTokens.cliToken || fileTokens.oauthCreds);
    const dbTokensByPath = normalizeDbTokensByPath(entry && entry.db_tokens_by_path);
    const mergedDbTokens = normalizeDbTokens(entry && entry.db_tokens);
    const claimedDbPaths = Object.keys(dbTokensByPath);
    const dbClaimed = claimedDbPaths.length > 0 || Object.keys(mergedDbTokens).length > 0;
    const dbPresent = getDbPaths().length;
    const dbOk = dbPresent === 0 || dbClaimed || Boolean(policy.wsl);
    const keyringOk = !policy.required || Boolean(entry && entry.keyring);
    const complete = tokenOk && dbOk && keyringOk;
    const reasons = [];
    if (!tokenOk) reasons.push('no-file-tokens');
    if (!dbOk) reasons.push('no-db-identity');
    if (!keyringOk) reasons.push('keyring-required-missing');
    return {
        complete,
        tokenOk,
        dbOk,
        keyringOk,
        keyringRequired: Boolean(policy.required),
        dbPresent,
        dbClaimed,
        claimedDbPaths,
        policy: policy.policy,
        reasons
    };
}

function repairProfilesCompleteness(profiles) {
    const policy = getKeyringPolicy();
    for (const entry of Object.values(profiles)) {
        const completeness = assessProfileCompleteness(entry, { policy });
        if (entry.complete !== true && completeness.complete) entry.complete = true;
        entry.completeness = completeness;
    }
    return profiles;
}

function loadProfiles() {
    lastLoadWarnings = [];
    for (const profilePath of getProfilesFilePaths()) {
        let rawText;
        try {
            if (!fs.existsSync(profilePath)) continue;
            rawText = fs.readFileSync(profilePath, 'utf-8');
        } catch (error) {
            lastLoadWarnings.push(`Could not read vault ${profilePath}: ${error.message}`);
            continue;
        }

        let raw;
        try {
            raw = JSON.parse(rawText);
        } catch (error) {
            lastLoadWarnings.push(`Vault is not valid JSON (${profilePath}): ${error.message}`);
            continue;
        }
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
            lastLoadWarnings.push(`Vault has an unexpected format: ${profilePath}`);
            continue;
        }

        return repairProfilesCompleteness(normalizeProfilesMap(raw));
    }
    return {};
}

function writeFileAtomic(filePath, content, mode = FILE_MODE) {
    const directory = path.dirname(filePath);
    fs.mkdirSync(directory, { recursive: true });
    const tempPath = path.join(
        directory,
        `.${path.basename(filePath)}.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2)}.tmp`
    );

    let fd = null;
    try {
        fd = fs.openSync(tempPath, 'w', mode);
        fs.writeFileSync(fd, content, 'utf-8');
        try {
            fs.fsyncSync(fd);
        } catch {}
        fs.closeSync(fd);
        fd = null;
        try {
            fs.chmodSync(tempPath, mode);
        } catch {}
        fs.renameSync(tempPath, filePath);
        try {
            fs.chmodSync(filePath, mode);
        } catch {}
    } catch (error) {
        if (fd !== null) {
            try {
                fs.closeSync(fd);
            } catch {}
        }
        try {
            fs.unlinkSync(tempPath);
        } catch {}
        throw error;
    }
}

function backupExistingVault(filePath, options = {}) {
    let content;
    try {
        if (!fs.existsSync(filePath)) return;
        content = fs.readFileSync(filePath, 'utf-8');
    } catch {
        return;
    }

    const valid = safeJsonParse(content) !== null;
    const backupPath = valid
        ? `${filePath}.bak`
        : `${filePath}.corrupt-${new Date().toISOString().replace(/[:.]/g, '-')}.json`;
    if (options.preserveExistingBackup && fs.existsSync(backupPath)) {
        try {
            if (fs.statSync(backupPath).size > 2) return;
        } catch {}
    }
    writeFileAtomic(backupPath, content, FILE_MODE);
}

function saveProfiles(profiles) {
    const normalized = normalizeProfilesMap(profiles);
    const data = JSON.stringify(normalized, null, 2);
    const targets = getProfilesFilePaths();
    if (targets.length === 0) {
        throw new Error('No Antigravity vault path is available.');
    }

    const written = [];
    const failed = [];
    for (const target of targets) {
        try {
            fs.mkdirSync(path.dirname(target), { recursive: true });
            backupExistingVault(target, {
                preserveExistingBackup: Object.keys(normalized).length === 0
            });
            writeFileAtomic(target, data, FILE_MODE);
            written.push(target);
        } catch (error) {
            failed.push(`${target}: ${error.message}`);
        }
    }

    if (written.length === 0) {
        throw new Error(`Could not write the profile vault. ${failed.join(' | ')}`);
    }
    if (failed.length > 0) {
        throw new Error(`Profile vault was only partially written. ${failed.join(' | ')}`);
    }
    return { written };
}

function openDatabase(dbPath, readOnly, busyTimeout = 5000) {
    const db = new DatabaseSync(dbPath, readOnly ? { readOnly: true } : {});
    try {
        db.exec(`PRAGMA busy_timeout = ${Number(busyTimeout) || 5000}`);
    } catch {}
    return db;
}

function readCurrentDbTokens() {
    const tokens = {};
    if (!DatabaseSync) return tokens;
    for (const store of readDbStores()) {
        for (const key of DB_AUTH_KEYS) {
            if (Object.prototype.hasOwnProperty.call(tokens, key)) continue;
            const value = store.tokens[key];
            if (value !== undefined && value !== null) tokens[key] = value;
        }
    }
    return tokens;
}

function readCurrentFileTokens(activeEmail) {
    const paths = getTokenFilePaths();
    const result = { cliToken: null, standaloneToken: null, oauthCreds: null, t3Token: null };
    const wantedEmail = activeEmail ? normalizeEmail(activeEmail) : '';

    for (const category of FILE_CATEGORIES) {
        for (const tokenPath of paths[category]) {
            try {
                if (!fs.existsSync(tokenPath)) continue;
                const parsed = JSON.parse(fs.readFileSync(tokenPath, 'utf-8'));
                if (!parsed || typeof parsed !== 'object' || !hasTokenStrings(parsed)) continue;
                const tokenEmail = extractEmailFromToken(parsed);
                if (wantedEmail && tokenEmail && tokenEmail !== wantedEmail) continue;
                result[category] = parsed;
                break;
            } catch {
                // Try the next candidate.
            }
        }
    }

    if (!result.standaloneToken && result.cliToken) {
        result.standaloneToken = clone(result.cliToken);
    }
    if (!result.cliToken && result.standaloneToken) {
        result.cliToken = clone(result.standaloneToken);
    }
    if (!result.t3Token && result.cliToken) {
        result.t3Token = clone(result.cliToken);
    }
    if (result.t3Token) {
        delete result.t3Token.writer_id;
    }
    return result;
}

function patchTokenEmail(fileTokens, email) {
    for (const category of ['cliToken', 'standaloneToken', 't3Token']) {
        const token = fileTokens[category];
        if (token && typeof token === 'object') token.id_token_email = email;
    }
}

function patchDbIdentity(dbTokens, email) {
    if (!email) return dbTokens;

    let agData = {};
    if (dbTokens['google.google-antigravity']) {
        const parsed = safeJsonParse(dbTokens['google.google-antigravity']);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) agData = parsed;
    }
    if (!agData['antigravity-storage'] || typeof agData['antigravity-storage'] !== 'object') {
        agData['antigravity-storage'] = {};
    }
    const storage = agData['antigravity-storage'];
    storage['agy.onboarding.lastLoginUsername'] = email;
    storage['jetski.onboarding.lastLoginUsername'] = email;
    storage['agy.onboarding.lastLoginIsGcpTos'] = 'false';
    storage['jetski.onboarding.lastLoginIsGcpTos'] = 'false';
    dbTokens['google.google-antigravity'] = JSON.stringify(agData);

    let status = {};
    if (dbTokens['antigravityAuthStatus']) {
        const parsed = safeJsonParse(dbTokens['antigravityAuthStatus']);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) status = parsed;
    }
    status.email = email;
    if (typeof status.apiKey !== 'string') status.apiKey = '';
    dbTokens['antigravityAuthStatus'] = JSON.stringify(status);
    return dbTokens;
}

function buildDbTokensForRestore(profileDbTokens, currentDbTokens, email) {
    const output = { ...profileDbTokens };

    let agData = {};
    const agRaw = profileDbTokens['google.google-antigravity'] ?? currentDbTokens['google.google-antigravity'];
    if (agRaw) {
        const parsed = safeJsonParse(agRaw);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) agData = parsed;
    }
    if (!agData['antigravity-storage'] || typeof agData['antigravity-storage'] !== 'object') {
        agData['antigravity-storage'] = {};
    }
    agData['antigravity-storage']['agy.onboarding.lastLoginUsername'] = email;
    agData['antigravity-storage']['jetski.onboarding.lastLoginUsername'] = email;
    agData['antigravity-storage']['agy.onboarding.lastLoginIsGcpTos'] = 'false';
    agData['antigravity-storage']['jetski.onboarding.lastLoginIsGcpTos'] = 'false';
    output['google.google-antigravity'] = JSON.stringify(agData);

    let status = {};
    if (profileDbTokens['antigravityAuthStatus']) {
        const parsed = safeJsonParse(profileDbTokens['antigravityAuthStatus']);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) status = parsed;
    }
    status.email = email;
    if (typeof status.apiKey !== 'string') status.apiKey = '';
    output['antigravityAuthStatus'] = JSON.stringify(status);

    return output;
}

function writeTokensToDbs(dbTokens, options = {}) {
    const {
        replaceSessionKeys = false,
        deleteKeys = [],
        dbPaths = null
    } = options;
    const paths = Array.isArray(dbPaths) ? dbPaths : getDbPaths();
    if (paths.length === 0) {
        return { skipped: true, written: [], failed: [] };
    }
    if (!DatabaseSync) {
        throw new Error('This Antigravity host does not provide the node:sqlite runtime required to update the IDE database.');
    }

    const keysToDelete = replaceSessionKeys
        ? DB_SESSION_KEYS
        : DB_SESSION_KEYS.filter(key => deleteKeys.includes(key));

    const written = [];
    const failed = [];
    const skipped = [];
    for (const dbPath of paths) {
        let db;
        try {
            db = openDatabase(dbPath, false);
            db.exec('BEGIN IMMEDIATE');
            if (keysToDelete.length > 0) {
                const deleteStatement = db.prepare('DELETE FROM ItemTable WHERE key = ?');
                for (const key of keysToDelete) deleteStatement.run(key);
            }
            const upsert = db.prepare('INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)');
            for (const [key, value] of Object.entries(dbTokens)) {
                if (value === null || value === undefined) continue;
                upsert.run(key, toText(value));
            }
            db.exec('COMMIT');
            written.push(dbPath);
        } catch (error) {
            try {
                if (db) db.exec('ROLLBACK');
            } catch {}
            if (/no such table:\s*ItemTable/i.test(error.message)) {
                skipped.push(`${dbPath}: missing ItemTable`);
            } else {
                failed.push(`${dbPath}: ${error.message}`);
            }
        } finally {
            try {
                if (db) db.close();
            } catch {}
        }
    }

    if (written.length === 0 && failed.length === 0) {
        return { skipped: true, written: [], failed: [], skipped };
    }
    if (written.length === 0) {
        throw new Error(`Could not write the Antigravity database. ${failed.join(' | ')}`);
    }
    if (failed.length > 0) {
        throw new Error(`Antigravity database was only partially written. ${failed.join(' | ')}`);
    }
    return { skipped: false, written, failed, skipped };
}

function writeDbSnapshot(dbPath, tokens) {
    if (!DatabaseSync) throw new Error('node:sqlite is unavailable.');
    let db;
    try {
        db = openDatabase(dbPath, false, 5000);
        db.exec('BEGIN IMMEDIATE');
        const deleteStatement = db.prepare('DELETE FROM ItemTable WHERE key = ?');
        const upsert = db.prepare('INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)');
        for (const key of DB_AUTH_KEYS) {
            const value = tokens[key];
            if (value === null || value === undefined) {
                deleteStatement.run(key);
            } else {
                upsert.run(key, toText(value));
            }
        }
        db.exec('COMMIT');
    } catch (error) {
        try {
            if (db) db.exec('ROLLBACK');
        } catch {}
        throw error;
    } finally {
        try {
            if (db) db.close();
        } catch {}
    }
}

function writeTokensToFiles(fileTokens, email) {
    const normalized = normalizeFileTokens(fileTokens);
    if (email) patchTokenEmail(normalized, email);

    const paths = getTokenFilePaths();
    const written = [];
    const removed = [];
    const failed = [];
    const warnings = [];
    const t3Enabled = !['0', 'false', 'no', 'off'].includes(
        String(process.env.AGY_SWITCH_T3 ?? '1').trim().toLowerCase()
    );

    for (const category of FILE_CATEGORIES) {
        if (category === 't3Token' && !t3Enabled) continue;
        const token = normalized[category];
        const targets = paths[category];

        if (!token) {
            // T3 owns its copy; a switch must not delete it.
            if (category === 't3Token') continue;
            for (const target of targets) {
                try {
                    if (fs.existsSync(target)) {
                        fs.unlinkSync(target);
                        removed.push(target);
                    }
                } catch (error) {
                    failed.push(`${target}: ${error.message}`);
                }
            }
            continue;
        }

        const content = JSON.stringify(token, null, 2);
        for (const target of targets) {
            try {
                writeFileAtomic(target, content, FILE_MODE);
                written.push(target);
            } catch (error) {
                if (category === 't3Token') {
                    warnings.push(`T3 token was not updated at ${target}: ${error.message}`);
                } else {
                    failed.push(`${target}: ${error.message}`);
                }
            }
        }
    }

    if (failed.length > 0) {
        throw new Error(`Could not update OAuth token files. ${failed.join(' | ')}`);
    }
    return { written, removed, failed, warnings };
}

function normalizeDbTokensByPath(raw) {
    const output = {};
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return output;
    for (const [dbPath, tokens] of Object.entries(raw)) {
        if (!tokens || typeof tokens !== 'object') continue;
        const normalized = normalizeDbTokens(tokens);
        if (Object.keys(normalized).length > 0) output[dbPath] = normalized;
    }
    return output;
}

function mergeDbTokensByPath(byPath) {
    const output = {};
    for (const tokens of Object.values(byPath)) {
        for (const [key, value] of Object.entries(tokens)) {
            if (!Object.prototype.hasOwnProperty.call(output, key)) output[key] = value;
        }
    }
    return output;
}

function captureCurrentState(options = {}) {
    const files = {};
    for (const category of FILE_CATEGORIES) {
        for (const tokenPath of getTokenFilePaths()[category]) {
            const stat = statSafe(tokenPath);
            if (!stat) {
                files[tokenPath] = { exists: false };
                continue;
            }
            try {
                files[tokenPath] = {
                    exists: true,
                    content: fs.readFileSync(tokenPath, 'utf-8'),
                    mode: stat.mode & 0o777
                };
            } catch {
                files[tokenPath] = { exists: null };
            }
        }
    }

    const databases = {};
    for (const store of readDbStores()) {
        const tokens = {};
        for (const key of DB_AUTH_KEYS) {
            tokens[key] = Object.prototype.hasOwnProperty.call(store.tokens, key) ? store.tokens[key] : null;
        }
        databases[store.path] = tokens;
    }

    const keyringProvider = getKeyringProvider();
    let keyring = null;
    if (options.includeKeyring && keyringProvider && keyringProvider.available) {
        const record = getKeyringCredential({ refresh: true });
        keyring = record ? { ...record } : { absent: true, target: KEYRING_TARGET };
    }
    return { files, databases, keyring };
}

function restoreCapturedState(captured) {
    const failed = [];
    for (const [filePath, value] of Object.entries(captured.files || {})) {
        try {
            if (value.exists === true) {
                writeFileAtomic(filePath, value.content, value.mode || FILE_MODE);
            } else if (value.exists === false && fs.existsSync(filePath)) {
                fs.unlinkSync(filePath);
            }
        } catch (error) {
            failed.push(`${filePath}: ${error.message}`);
        }
    }
    for (const [dbPath, tokens] of Object.entries(captured.databases || {})) {
        try {
            writeDbSnapshot(dbPath, tokens);
        } catch (error) {
            failed.push(`${dbPath}: ${error.message}`);
        }
    }

    if (captured.keyring) {
        const keyringProvider = getKeyringProvider();
        if (keyringProvider && keyringProvider.available) {
            try {
                if (captured.keyring.absent) {
                    keyringProvider.delete(KEYRING_TARGET);
                } else {
                    keyringProvider.write(captured.keyring);
                }
            } catch (error) {
                failed.push(`keyring: ${error.message}`);
            }
        }
    }

    if (failed.length > 0) {
        lastLoadWarnings.push(`Rollback was incomplete: ${failed.join(' | ')}`);
    }
    return { failed };
}

function verifyRestore(entry, options = {}) {
    const email = entry.email;
    const wanted = canonicalEmail(email);
    const fileStores = readFileStores();
    const files = fileStores.map(store => ({
        path: store.path,
        category: store.category,
        email: store.email,
        matches: canonicalEmail(store.email) === wanted
    }));

    const missingFiles = [];
    for (const category of FILE_CATEGORIES) {
        if (category === 't3Token') continue;
        if (!entry.file_tokens || !entry.file_tokens[category]) continue;
        for (const tokenPath of getTokenFilePaths()[category]) {
            if (!fs.existsSync(tokenPath)) missingFiles.push({ path: tokenPath, category });
        }
    }

    const byPath = normalizeDbTokensByPath(entry.db_tokens_by_path);
    const merged = normalizeDbTokens(entry.db_tokens);
    const claimedDbPaths = new Set(Object.keys(byPath));
    if (claimedDbPaths.size === 0 && Object.keys(merged).length > 0) {
        for (const dbPath of getDbPaths()) claimedDbPaths.add(dbPath);
    }

    const dbs = readDbStores().map(store => {
        const identityEmails = store.identityEmails || [];
        const claimed = claimedDbPaths.has(store.path);
        const hasAuthStatus = Boolean(store.tokens && store.tokens.antigravityAuthStatus);
        let matches;
        let reason = '';
        if (identityEmails.length > 1) {
            matches = false;
            reason = 'identity-conflict';
        } else if (identityEmails.length === 0) {
            matches = !claimed;
            reason = claimed ? 'empty-identity' : '';
        } else {
            matches = canonicalEmail(identityEmails[0]) === wanted;
            reason = matches ? '' : 'identity-mismatch';
        }
        if (claimed && !hasAuthStatus) {
            matches = false;
            if (!reason) reason = 'missing-auth-status';
        }
        return {
            path: store.path,
            email: store.email,
            identityEmails,
            claimed,
            hasOauthToken: Boolean(store.hasOauthToken),
            hasAuthStatus,
            matches,
            reason
        };
    });

    const keyringExpected = options.keyringExpected !== undefined
        ? Boolean(options.keyringExpected)
        : Boolean(options.keyring);
    const keyringExpectAbsent = Boolean(options.keyringExpectAbsent);
    let keyring;
    if (keyringExpected) {
        keyring = verifyKeyringRecord(options.keyring || entry.keyring);
    } else if (keyringExpectAbsent) {
        const current = getKeyringCredential({ refresh: true });
        keyring = {
            ok: !current,
            matches: !current,
            present: Boolean(current),
            absent: !current,
            expected: false,
            email: current ? current.email : '',
            target: KEYRING_TARGET
        };
    } else {
        keyring = {
            ok: true,
            matches: true,
            present: false,
            expected: false,
            email: '',
            target: KEYRING_TARGET
        };
    }
    const filesOk = files.every(file => !file.email || file.matches) && missingFiles.length === 0;
    const dbsOk = dbs.every(database => database.matches);
    const keyringOk = keyringExpected
        ? keyring.matches
        : (keyringExpectAbsent ? !keyring.present : true);
    return {
        ok: filesOk && dbsOk && keyringOk,
        files,
        missingFiles,
        dbs,
        keyring,
        keyringExpected,
        keyringExpectAbsent,
        expectedDbPaths: [...claimedDbPaths]
    };
}

function writeProfileDbTokens(entry, email) {
    const dbPaths = getDbPaths();
    if (dbPaths.length === 0) {
        return { skipped: true, written: [], failed: [], reason: 'no Antigravity database found' };
    }

    const byPath = normalizeDbTokensByPath(entry.db_tokens_by_path);
    const merged = normalizeDbTokens(entry.db_tokens);
    if (Object.keys(byPath).length === 0 && Object.keys(merged).length === 0) {
        return { skipped: true, written: [], failed: [], reason: 'profile has no database tokens' };
    }

    const written = [];
    const failed = [];
    const skippedPaths = [];
    for (const dbPath of dbPaths) {
        const tokens = byPath[dbPath] || merged;
        if (Object.keys(tokens).length === 0) continue;
        const current = readDbStore(dbPath);
        if (!current) {
            skippedPaths.push(`${dbPath}: unreadable database or missing ItemTable`);
            continue;
        }
        const prepared = buildDbTokensForRestore(tokens, current.tokens, email);
        try {
            const result = writeTokensToDbs(prepared, { dbPaths: [dbPath] });
            written.push(...result.written);
            if (result.skipped) skippedPaths.push(...result.skipped);
        } catch (error) {
            failed.push(error.message);
        }
    }

    if (written.length === 0 && failed.length > 0) {
        throw new Error(`Could not write the Antigravity database. ${failed.join(' | ')}`);
    }
    if (failed.length > 0) {
        throw new Error(`Antigravity database was only partially written. ${failed.join(' | ')}`);
    }
    return {
        skipped: written.length === 0 && skippedPaths.length > 0,
        written,
        failed,
        skippedPaths
    };
}

function makeUniqueLabel(profiles, email, requestedLabel) {
    let candidate = String(requestedLabel || '').trim() || email.split('@')[0];
    const taken = new Set(
        Object.values(profiles)
            .filter(profile => canonicalEmail(profile.email) !== canonicalEmail(email))
            .map(profile => String(profile.label || '').trim().toLowerCase())
            .filter(Boolean)
    );
    if (!taken.has(candidate.toLowerCase())) return candidate;
    let index = 2;
    while (taken.has(`${candidate} ${index}`.toLowerCase())) index += 1;
    return `${candidate} ${index}`;
}

function snapshotActiveAccount(customLabel, manualEmail) {
    const lock = acquireSwitchLock();
    try {
        const session = detectActiveSession({ includeKeyring: true });
        if (!session.hasToken) {
            throw new Error('No active Antigravity session was detected. Sign in first.');
        }

        const requestedEmail = manualEmail ? normalizeEmail(manualEmail) : '';
        if (manualEmail && !requestedEmail) {
            throw new Error('The provided email address is not valid.');
        }

        const blockingConflicts = (session.conflicts || []).filter(
            conflict => conflict.type === 'multiple-emails' || conflict.type === 'database-identity-mismatch'
        );
        if (blockingConflicts.length > 0) {
            const detail = blockingConflicts.map(conflict => (
                conflict.type === 'database-identity-mismatch'
                    ? `${conflict.path}: ${conflict.emails.join(' vs ')}`
                    : `emails: ${conflict.emails.join(' vs ')}`
            )).join(' | ');
            throw new Error(`The Antigravity stores disagree about the active account (${detail}). Resolve the conflict before saving a profile.`);
        }

        const evidenceEmails = uniqueStrings(session.stores.flatMap(store => (
            store.kind === 'database' ? (store.identityEmails || []) : [store.email]
        )));
        const email = requestedEmail || session.email;
        if (!email) {
            throw new Error('An active session was found, but its email could not be determined. Sign in again or provide the email explicitly.');
        }

        const profiles = loadProfiles();
        if (requestedEmail) {
            const wanted = canonicalEmail(requestedEmail);
            const evidenceMatch = evidenceEmails.some(candidate => canonicalEmail(candidate) === wanted);
            const existingIdentity = findProfileByIdentity(profiles, { email: requestedEmail });
            if (!evidenceMatch && !existingIdentity && evidenceEmails.length > 0) {
                throw new Error(`The active session belongs to ${evidenceEmails.join(', ')}, not ${requestedEmail}.`);
            }
        }

        const dbPaths = getDbPaths();
        if (dbPaths.length > 0 && !DatabaseSync) {
            throw new Error('This Antigravity host does not provide the node:sqlite runtime required to snapshot the IDE database.');
        }

        const dbStores = readDbStores();
        const conflictingDbs = dbStores.filter(store => store.identityConflict);
        if (conflictingDbs.length > 0) {
            const detail = conflictingDbs.map(store => `${store.path}: ${store.identityEmails.join(' vs ')}`).join(' | ');
            throw new Error(`The Antigravity database contains conflicting identities (${detail}). Sign in again before saving a profile.`);
        }

        const matchingStores = dbStores.filter(store => (
            (store.identityEmails || []).some(candidate => canonicalEmail(candidate) === canonicalEmail(email))
        ));
        const emptyIdentityStores = dbStores.filter(store => (
            !store.identityConflict && (store.identityEmails || []).length === 0
        ));
        if (dbStores.length > 0 && matchingStores.length === 0 && emptyIdentityStores.length === 0) {
            lastLoadWarnings.push(
                'No database matched the active email; the profile was saved without database identity. Sign in live and save it again.'
            );
        }
        if (emptyIdentityStores.length > 0) {
            lastLoadWarnings.push(
                `The profile will write the active identity to ${emptyIdentityStores.length} empty database(s).`
            );
        }
        const selectedStores = [...matchingStores];
        for (const store of emptyIdentityStores) {
            if (!selectedStores.includes(store)) selectedStores.push(store);
        }
        const dbTokensByPath = {};
        for (const store of selectedStores) {
            const tokens = normalizeDbTokens(store.tokens);
            patchDbIdentity(tokens, email);
            dbTokensByPath[store.path] = tokens;
        }
        const dbTokens = mergeDbTokensByPath(dbTokensByPath);
        const hasDbIdentity = Object.values(dbTokensByPath).some(
            tokens => Boolean(tokens['antigravityAuthStatus'] || tokens['google.google-antigravity'])
        );
        if (dbStores.length > 0 && !hasDbIdentity) {
            lastLoadWarnings.push(
                'Profile saved without an Antigravity database identity (antigravityAuthStatus); sign in live and save it again before switching.'
            );
        }

        const fileTokens = readCurrentFileTokens(email);
        if (!fileTokens.cliToken && !fileTokens.standaloneToken && !fileTokens.oauthCreds) {
            throw new Error('No OAuth token files were found for the active session.');
        }
        patchTokenEmail(fileTokens, email);
        const keyringProvider = getKeyringProvider();
        const currentKeyring = keyringProvider && keyringProvider.available
            ? getKeyringCredential({ refresh: true })
            : null;
        const keyringPolicy = getKeyringPolicy({
            credentialPresent: Boolean(currentKeyring)
        });
        let keyring = null;
        if (currentKeyring && canonicalEmail(currentKeyring.email) === canonicalEmail(email)) {
            keyring = currentKeyring;
        } else if (currentKeyring && keyringPolicy.required) {
            throw new Error(
                `The Windows keyring belongs to ${currentKeyring.email}, not ${email}. `
                + 'Sign in again or resolve the keyring conflict before saving a profile.'
            );
        } else if (currentKeyring) {
            lastLoadWarnings.push(
                `The Windows keyring belongs to ${currentKeyring.email}; the profile was saved without it and the keyring was left untouched.`
            );
        } else if (keyringPolicy.required) {
            lastLoadWarnings.push(
                'Profile saved without the required Windows keyring; capture one before switching Windows surfaces.'
            );
        }
        const completeness = assessProfileCompleteness(
            {
                file_tokens: fileTokens,
                db_tokens_by_path: dbTokensByPath,
                keyring
            },
            { policy: keyringPolicy }
        );
        const complete = completeness.complete;
        const fingerprints = {};
        for (const category of FILE_CATEGORIES) {
            if (!fileTokens[category]) continue;
            const fingerprint = tokenFingerprint(fileTokens[category]);
            if (fingerprint) fingerprints[category] = fingerprint;
        }
        if (keyring && keyring.refreshFingerprint) fingerprints.keyring = keyring.refreshFingerprint;
        const accountId = fingerprints.standaloneToken
            || fingerprints.cliToken
            || fingerprints.oauthCreds
            || fingerprints.keyring
            || canonicalEmail(email);

        for (const category of FILE_CATEGORIES) {
            for (const tokenPath of getTokenFilePaths()[category]) {
                try {
                    if (fs.existsSync(tokenPath)) fs.chmodSync(tokenPath, FILE_MODE);
                } catch {}
            }
        }

        const previous = profiles[email] || {};
        const aliases = uniqueStrings([
            ...(previous.aliases || []),
            email
        ]).filter(alias => alias.toLowerCase() !== email.toLowerCase());
        const rawLabel = customLabel && customLabel.trim()
            ? customLabel.trim()
            : (previous.label || email.split('@')[0]);
        let entry = {
            ...previous,
            schema: PROFILE_SCHEMA_VERSION,
            email,
            label: makeUniqueLabel(profiles, email, rawLabel),
            saved_at: new Date().toISOString(),
            complete,
            completeness,
            aliases,
            account_id: previous.account_id || accountId,
            fingerprints: { ...(previous.fingerprints || {}), ...fingerprints },
            db_tokens: dbTokens,
            db_tokens_by_path: dbTokensByPath,
            file_tokens: fileTokens,
            tokens: dbTokens,
            keyring
        };

        const existing = findProfileByIdentity(profiles, entry);
        if (existing && existing.email.toLowerCase() !== email.toLowerCase()) {
            entry = mergeProfileEntries(existing, entry);
            profiles[existing.email] = entry;
            delete profiles[email];
            lastLoadWarnings.push(
                `Merged ${email} into the existing profile ${existing.email} because they share the same identity.`
            );
        } else {
            profiles[email] = entry;
        }
        saveProfiles(profiles);

        for (const [dbPath, tokens] of Object.entries(dbTokensByPath)) {
            try {
                writeTokensToDbs(tokens, { dbPaths: [dbPath] });
            } catch (error) {
                lastLoadWarnings.push(`Could not persist the database identity for ${dbPath}: ${error.message}`);
            }
        }

        return entry;
    } finally {
        lock.release();
    }
}

function buildLoginProfile(candidate, label) {
    if (!candidate || !candidate.path) {
        throw new Error('No fresh login token was found.');
    }
    let parsed;
    try {
        parsed = JSON.parse(fs.readFileSync(candidate.path, 'utf-8'));
    } catch (error) {
        throw new Error(`Could not read the fresh login token: ${error.message}`);
    }
    if (!hasTokenStrings(parsed)) {
        throw new Error('The fresh login token is not usable.');
    }
    const email = normalizeEmail(candidate.email) || extractEmailFromToken(parsed);
    if (!email) {
        throw new Error('Could not determine the email of the fresh login.');
    }
    const category = FILE_KEY_ALIASES[candidate.category] || 'standaloneToken';
    const fileTokens = normalizeFileTokens({ [category]: parsed });
    patchTokenEmail(fileTokens, email);

    const dbTokensByPath = {};
    for (const store of readDbStores()) {
        const tokens = normalizeDbTokens(store.tokens);
        patchDbIdentity(tokens, email);
        dbTokensByPath[store.path] = tokens;
    }
    const dbTokens = mergeDbTokensByPath(dbTokensByPath);
    const keyringProvider = getKeyringProvider();
    const currentKeyring = keyringProvider && keyringProvider.available
        ? getKeyringCredential({ refresh: true })
        : null;
    const keyringPolicy = getKeyringPolicy({
        credentialPresent: Boolean(currentKeyring)
    });
    let keyring = null;
    if (currentKeyring && canonicalEmail(currentKeyring.email) === canonicalEmail(email)) {
        keyring = currentKeyring;
    } else if (currentKeyring && keyringPolicy.required) {
        throw new Error(
            `The Windows keyring belongs to ${currentKeyring.email}, not ${email}. `
            + 'Sign in again before adopting this login.'
        );
    } else if (currentKeyring) {
        lastLoadWarnings.push(
            `The Windows keyring belongs to ${currentKeyring.email}; the login profile was saved without it.`
        );
    } else if (keyringPolicy.required) {
        lastLoadWarnings.push(
            'The fresh login has no required Windows keyring; Windows surfaces may need one live sign-in.'
        );
    }
    const completeness = assessProfileCompleteness(
        {
            file_tokens: fileTokens,
            db_tokens_by_path: dbTokensByPath,
            keyring
        },
        { policy: keyringPolicy }
    );
    const complete = completeness.complete;

    const fingerprints = {};
    for (const key of FILE_CATEGORIES) {
        if (!fileTokens[key]) continue;
        const fingerprint = tokenFingerprint(fileTokens[key]);
        if (fingerprint) fingerprints[key] = fingerprint;
    }
    if (keyring && keyring.refreshFingerprint) fingerprints.keyring = keyring.refreshFingerprint;
    const accountId = fingerprints.standaloneToken
        || fingerprints.cliToken
        || fingerprints.oauthCreds
        || fingerprints.keyring
        || canonicalEmail(email);
    const profiles = loadProfiles();
    const rawLabel = label && label.trim() ? label.trim() : email.split('@')[0];

    return {
        schema: PROFILE_SCHEMA_VERSION,
        email,
        label: makeUniqueLabel(profiles, email, rawLabel),
        saved_at: new Date().toISOString(),
        complete,
        completeness,
        aliases: [],
        account_id: accountId,
        fingerprints,
        db_tokens: dbTokens,
        db_tokens_by_path: dbTokensByPath,
        file_tokens: fileTokens,
        tokens: dbTokens,
        keyring
    };
}

function switchToLoginSession(candidate, label) {
    const entry = buildLoginProfile(candidate, label);
    const result = restoreProfile(entry);

    const profiles = loadProfiles();
    const existing = findProfileByIdentity(profiles, entry);
    let savedEntry = entry;
    if (existing && existing.email.toLowerCase() !== entry.email.toLowerCase()) {
        savedEntry = mergeProfileEntries(existing, entry);
        profiles[existing.email] = savedEntry;
        delete profiles[entry.email];
    } else {
        savedEntry = { ...entry, saved_at: new Date().toISOString() };
        profiles[entry.email] = savedEntry;
    }
    saveProfiles(profiles);
    return { entry: savedEntry, result };
}

function refreshProfileMetadata(entry, verification) {
    if (!verification || !verification.ok) return null;
    const profiles = loadProfiles();
    const existing = findProfileByIdentity(profiles, { email: entry.email });
    if (!existing) return null;

    const email = entry.email;
    const wanted = canonicalEmail(email);
    const fileTokens = readCurrentFileTokens(email);
    if (!fileTokens.cliToken && !fileTokens.standaloneToken && !fileTokens.oauthCreds) {
        return null;
    }
    patchTokenEmail(fileTokens, email);

    const dbTokensByPath = {};
    for (const store of readDbStores()) {
        const identityEmails = store.identityEmails || [];
        if (!identityEmails.some(candidate => canonicalEmail(candidate) === wanted)) continue;
        const tokens = normalizeDbTokens(store.tokens);
        patchDbIdentity(tokens, email);
        if (Object.keys(tokens).length > 0) dbTokensByPath[store.path] = tokens;
    }
    const dbTokens = mergeDbTokensByPath(dbTokensByPath);
    const currentKeyring = getKeyringCredential({ refresh: true });
    const keyringPolicy = getKeyringPolicy({
        credentialPresent: Boolean(currentKeyring)
    });
    const keyring = currentKeyring;
    if (keyring && canonicalEmail(keyring.email) !== wanted) {
        lastLoadWarnings.push(`The Windows keyring belongs to ${keyring.email}; the profile was not refreshed with it.`);
    }
    const fingerprints = {};
    for (const category of FILE_CATEGORIES) {
        if (!fileTokens[category]) continue;
        const fingerprint = tokenFingerprint(fileTokens[category]);
        if (fingerprint) fingerprints[category] = fingerprint;
    }
    if (keyring && canonicalEmail(keyring.email) === wanted && keyring.refreshFingerprint) {
        fingerprints.keyring = keyring.refreshFingerprint;
    }
    const accountId = fingerprints.standaloneToken
        || fingerprints.cliToken
        || fingerprints.oauthCreds
        || fingerprints.keyring
        || canonicalEmail(email);
    const completeness = assessProfileCompleteness(
        {
            file_tokens: fileTokens,
            db_tokens_by_path: dbTokensByPath,
            keyring: keyring && canonicalEmail(keyring.email) === wanted ? keyring : (existing.keyring || null)
        },
        { policy: keyringPolicy }
    );
    const complete = Boolean(existing.complete) || completeness.complete;

    const refreshed = {
        ...existing,
        schema: PROFILE_SCHEMA_VERSION,
        email: existing.email,
        complete,
        completeness,
        fingerprints: { ...(existing.fingerprints || {}), ...fingerprints },
        account_id: existing.account_id || accountId,
        db_tokens: dbTokens,
        db_tokens_by_path: dbTokensByPath,
        file_tokens: fileTokens,
        tokens: dbTokens,
        keyring: keyring && canonicalEmail(keyring.email) === wanted ? keyring : (existing.keyring || null)
    };
    profiles[existing.email] = refreshed;
    try {
        saveProfiles(profiles);
    } catch (error) {
        lastLoadWarnings.push(`Could not refresh the profile metadata: ${error.message}`);
    }
    return refreshed;
}

function refreshSavedProfileToken() {
    const session = detectActiveSession();
    if (!session || !session.email) return null;
    if ((session.conflicts || []).some(conflict => (
        conflict.type === 'multiple-emails' || conflict.type === 'database-identity-mismatch'
    ))) {
        return null;
    }
    const email = session.email;
    const profiles = loadProfiles();
    const existing = profiles[email] || findProfileByIdentity(profiles, { email });
    if (!existing) return null;

    const stores = readFileStores()
        .filter(store => store.email && canonicalEmail(store.email) === canonicalEmail(email))
        .filter(store => store.hasToken && !store.identityConflict);
    if (!stores.length) return null;

    const byCategory = new Map();
    for (const store of stores) {
        const current = byCategory.get(store.category);
        if (!current || (store.mtimeMs || 0) > (current.mtimeMs || 0)) {
            byCategory.set(store.category, store);
        }
    }

    try {
        const freshFileTokens = { ...(existing.file_tokens || {}) };
        const fingerprints = { ...(existing.fingerprints || {}) };
        let changed = false;
        let accountId = existing.account_id || '';

        for (const [category, store] of byCategory) {
            let parsed;
            try {
                parsed = JSON.parse(fs.readFileSync(store.path, 'utf-8'));
            } catch {
                continue;
            }
            // Only capture a live token that is itself valid. If the live
            // surface is still expired, the Python `agy-switch refresh`
            // command (or the client) will renew it first.
            if (isAccessTokenExpired(parsed)) continue;

            const stored = freshFileTokens[category];
            if (stored && !isAccessTokenExpired(stored)) {
                const storedPayload = getTokenPayload(stored) || {};
                const livePayload = getTokenPayload(parsed) || {};
                const storedExpiry = parseExpiry(
                    storedPayload.expiry ?? storedPayload.expires_at ?? storedPayload.expiresAt
                );
                const liveExpiry = parseExpiry(
                    livePayload.expiry ?? livePayload.expires_at ?? livePayload.expiresAt
                );
                if (storedExpiry && liveExpiry && liveExpiry.getTime() <= storedExpiry.getTime()) {
                    continue;
                }
            }

            freshFileTokens[category] = parsed;
            const fingerprint = tokenFingerprint(parsed);
            if (fingerprint) {
                fingerprints[category] = fingerprint;
                if (!accountId) accountId = fingerprint;
            }
            changed = true;
        }

        if (!changed) return null;
        patchTokenEmail(freshFileTokens, email);
        const refreshed = {
            ...existing,
            saved_at: new Date().toISOString(),
            file_tokens: normalizeFileTokens(freshFileTokens),
            fingerprints,
            account_id: accountId || canonicalEmail(email)
        };
        profiles[existing.email] = refreshed;
        saveProfiles(profiles);
        return refreshed;
    } catch {
        return null;
    }
}

function restoreProfile(profile) {
    const entry = normalizeProfileEntry(profile, profile && profile.email);
    if (!entry) {
        throw new Error('Invalid or incomplete profile.');
    }

    const keyringProvider = getKeyringProvider();
    const currentKeyring = keyringProvider && keyringProvider.available
        ? getKeyringCredential({ refresh: true })
        : null;
    const keyringPolicy = getKeyringPolicy({ credentialPresent: Boolean(currentKeyring) });
    const keyringPlan = planKeyringRestore(entry, keyringPolicy, currentKeyring);
    let keyring = null;
    let keyringStatus = keyringPlan.action;
    if (keyringPlan.action === 'write') {
        keyring = normalizeKeyringRecord(entry.keyring, entry.email);
        if (!keyring) {
            keyringStatus = 'invalid';
            lastLoadWarnings.push(
                `Profile ${entry.email} carries an invalid keyring; it was not written.`
            );
            if (keyringPolicy.required) {
                throw new Error(`Profile ${entry.email} carries an invalid Windows keyring.`);
            }
            if (
                currentKeyring
                && canonicalEmail(currentKeyring.email) !== canonicalEmail(entry.email)
            ) {
                keyringStatus = 'delete';
                lastLoadWarnings.push(
                    `The foreign Windows keyring (${currentKeyring.email}) will be removed instead.`
                );
            }
        }
    } else if (keyringPlan.action === 'derive') {
        keyring = normalizeKeyringRecord(keyringPlan.record, entry.email);
        if (!keyring) {
            keyringStatus = 'invalid';
            lastLoadWarnings.push(
                `Could not derive a valid keyring for ${entry.email}; the Windows credential was left untouched.`
            );
        } else {
            lastLoadWarnings.push(
                `Derived the Windows keyring for ${entry.email} from its profile token.`
            );
        }
    } else if (keyringPlan.action === 'delete') {
        lastLoadWarnings.push(
            `The Windows keyring belonged to ${keyringPlan.currentEmail || 'another account'}; it will be removed so it cannot override ${entry.email}.`
        );
    } else if (keyringPlan.action === 'missing') {
        lastLoadWarnings.push(
            `Profile ${entry.email} has no captured keyring; Windows surfaces may need one live sign-in.`
        );
    } else if (keyringPlan.action === 'unavailable') {
        lastLoadWarnings.push(
            `Profile ${entry.email} carries a keyring, but the keyring provider is unavailable; it was not written.`
        );
    }

    const lock = acquireSwitchLock();
    let captured = null;
    try {
        captured = captureCurrentState({ includeKeyring: true });
        const fileResult = writeTokensToFiles(entry.file_tokens, entry.email);
        const dbResult = writeProfileDbTokens(entry, entry.email);
        if (keyring) {
            keyringProvider.write(keyring);
        } else if (keyringStatus === 'delete') {
            keyringProvider.delete(KEYRING_TARGET);
        }
        const verification = verifyRestore(entry, {
            keyring,
            keyringExpected: Boolean(keyring),
            keyringExpectAbsent: keyringStatus === 'delete'
        });

        if (!verification.ok) {
            const diverged = [
                ...verification.files.filter(file => file.email && !file.matches)
                    .map(file => `${file.path}=${file.email}`),
                ...verification.dbs.filter(database => !database.matches)
                    .map(database => `${database.path}=${(database.identityEmails || []).join(' vs ')} (${database.reason || 'mismatch'})`),
                ...verification.missingFiles.map(file => `${file.path}=missing`),
                ...(verification.keyringExpected && verification.keyring && !verification.keyring.matches
                    ? [`keyring=${verification.keyring.email || 'missing'} expected ${entry.email}`]
                    : []),
                ...(verification.keyringExpectAbsent && verification.keyring && verification.keyring.present
                    ? [`keyring=${verification.keyring.email || 'present'} expected absent`]
                    : [])
            ];
            throw new Error(`Switch verification failed after writing. ${diverged.join(' | ') || 'stores did not converge'}`);
        }

        writeSwitchState(buildSwitchState(entry, verification, {
            keyring,
            keyringStatus,
            keyringPolicy: keyringPolicy.policy,
            mustConverge: keyringPolicy.mustConverge
        }));
        let t3Restart = { found: 0, restarted: [], failed: [], skipped: 'disabled' };
        const t3Sync = !['0', 'false', 'no', 'off'].includes(
            String(process.env.AGY_SWITCH_T3 ?? '1').trim().toLowerCase()
        );
        if (t3Sync && !['0', 'false', 'no', 'off'].includes(
            String(process.env.AGY_SWITCH_RESTART_T3 ?? '1').trim().toLowerCase()
        )) {
            t3Restart = restartT3Provider();
        }
        const refreshedProfile = refreshProfileMetadata(entry, verification);
        const completeness = assessProfileCompleteness(
            { ...entry, keyring },
            { policy: keyringPolicy }
        );
        return {
            email: entry.email,
            db: dbResult,
            files: fileResult,
            keyring: keyring ? redactedKeyringRecord(keyring) : null,
            keyringStatus,
            keyringPolicy: keyringPolicy.policy,
            keyringRequired: Boolean(keyringPolicy.required),
            keyringMustConverge: Boolean(keyringPolicy.mustConverge),
            verification,
            completeness,
            complete: Boolean(entry.complete) || completeness.complete,
            t3: t3Restart,
            profile: refreshedProfile
        };
    } catch (error) {
        if (captured) {
            const rollback = restoreCapturedState(captured);
            if (rollback.failed.length > 0) {
                throw new Error(`${error.message} (rollback incomplete: ${rollback.failed.join(' | ')})`);
            }
        }
        throw error;
    } finally {
        lock.release();
    }
}

function clearAllSessionTokens() {
    const lock = acquireSwitchLock();
    try {
        return clearAllSessionTokensUnlocked();
    } finally {
        lock.release();
    }
}

function clearAllSessionTokensUnlocked() {
    const failed = [];

    if (DatabaseSync) {
        for (const dbPath of getDbPaths()) {
            let db;
            try {
                db = openDatabase(dbPath, false);
                db.exec('BEGIN IMMEDIATE');
                const deleteStatement = db.prepare('DELETE FROM ItemTable WHERE key = ?');
                for (const key of DB_SESSION_KEYS) deleteStatement.run(key);

                const row = db.prepare('SELECT value FROM ItemTable WHERE key = ?').get('google.google-antigravity');
                const raw = row ? toText(row.value) : null;
                if (raw) {
                    const parsed = safeJsonParse(raw);
                    if (parsed && parsed['antigravity-storage']) {
                        const storage = parsed['antigravity-storage'];
                        delete storage['agy.onboarding.lastLoginUsername'];
                        delete storage['jetski.onboarding.lastLoginUsername'];
                        delete storage['onboarding.lastLoginUsername'];
                        delete storage['lastLoginUsername'];
                        delete storage['agy.onboarding.lastLoginIsGcpTos'];
                        delete storage['jetski.onboarding.lastLoginIsGcpTos'];
                        db.prepare('INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)')
                            .run('google.google-antigravity', JSON.stringify(parsed));
                    }
                }
                db.exec('COMMIT');
            } catch (error) {
                try {
                    if (db) db.exec('ROLLBACK');
                } catch {}
                failed.push(`${dbPath}: ${error.message}`);
            } finally {
                try {
                    if (db) db.close();
                } catch {}
            }
        }
    }

    if (!DatabaseSync && getDbPaths().length > 0) {
        failed.push('node:sqlite is unavailable; database session keys were not cleared.');
    }

    const paths = getTokenFilePaths();
    for (const category of FILE_CATEGORIES) {
        for (const tokenPath of paths[category]) {
            try {
                if (fs.existsSync(tokenPath)) fs.unlinkSync(tokenPath);
            } catch (error) {
                failed.push(`${tokenPath}: ${error.message}`);
            }
        }
    }

    const keyringProvider = getKeyringProvider();
    if (keyringProvider && keyringProvider.available) {
        const credential = getKeyringCredential({ refresh: false });
        if (credential) {
            try {
                keyringProvider.delete(KEYRING_TARGET);
            } catch (error) {
                failed.push(`keyring: ${error.message}`);
            }
        }
    }

    const stateResult = clearSwitchState();
    for (const failure of stateResult.failed) failed.push(failure);

    if (failed.length > 0) {
        throw new Error(`Could not clear every session store. ${failed.join(' | ')}`);
    }
}

function classifySurfaceCommand(command) {
    const text = String(command || '');
    if (!text) return null;
    if (/Antigravity IDE\.exe/i.test(text)) {
        if (/--type=/.test(text)) return null;
        return { kind: 'ide-win', label: 'Antigravity IDE (Windows UI)' };
    }
    if (/(^|[\\/])Antigravity\.exe/i.test(text)) {
        if (/--type=/.test(text)) return null;
        return { kind: 'desktop-win', label: 'Antigravity Desktop 2.0 (Windows UI)' };
    }
    if (/language_server/i.test(text) && /--app_data_dir\s+antigravity/i.test(text)) {
        return { kind: 'desktop-wsl', label: 'Antigravity Desktop 2.0 (WSL backend)' };
    }
    if (/antigravity-ide-server|server-main\.js/i.test(text)) {
        if (/bootstrap-fork|--type=extensionHost|--type=fileWatcher|--type=ptyHost|--type=renderer|--type=nodeService|--type=utility|--type=gpu-process/i.test(text)) {
            return null;
        }
        if (/server-main\.js/.test(text) && /--start-server/.test(text)) {
            return { kind: 'ide-wsl', label: 'Antigravity IDE (WSL server)' };
        }
        return null;
    }
    if (/(^|[\\/])antigravity\s+acp\b/i.test(text) && /\.t3[\\/]/.test(text)) {
        return { kind: 't3-acp', label: 'T3 Antigravity provider (ACP)' };
    }
    if (/(^|[\\/])agy(?:\.exe)?\s+--hub/i.test(text)) {
        return { kind: 'agent-hub', label: 'Antigravity agent hub' };
    }
    if (/(^|[\\/])agy(?:\.exe)?(?:\s|$)/i.test(text) && !/--hub/i.test(text)) {
        return { kind: 'cli', label: 'Antigravity CLI (agy)' };
    }
    return null;
}

function parseProcStartTime(procRoot, pid, bootTimeMs, clockTicksPerSecond) {
    const stat = fs.readFileSync(path.join(procRoot, String(pid), 'stat'), 'utf-8');
    const close = stat.lastIndexOf(')');
    if (close < 0) return 0;
    const fields = stat.slice(close + 2).trim().split(/\s+/);
    const startTicks = Number(fields[19]);
    if (!Number.isFinite(startTicks) || !bootTimeMs) return 0;
    return bootTimeMs + (startTicks / (clockTicksPerSecond || 100)) * 1000;
}

function getLinuxBootTimeMs() {
    try {
        const stat = fs.readFileSync('/proc/stat', 'utf-8');
        const match = stat.match(/^btime\s+(\d+)/m);
        return match ? Number(match[1]) * 1000 : 0;
    } catch {
        return 0;
    }
}

let linuxClockTicks = 0;
function getLinuxClockTicks() {
    if (linuxClockTicks) return linuxClockTicks;
    try {
        linuxClockTicks = Number(execFileSync('getconf', ['CLK_TCK'], {
            encoding: 'utf-8',
            timeout: 1000,
            stdio: ['ignore', 'pipe', 'ignore']
        }).trim()) || 100;
    } catch {
        linuxClockTicks = 100;
    }
    return linuxClockTicks;
}

function listLinuxSurfaces(options = {}) {
    const procRoot = options.procRoot || '/proc';
    const bootTimeMs = options.bootTimeMs !== undefined ? options.bootTimeMs : getLinuxBootTimeMs();
    const clockTicksPerSecond = options.clockTicksPerSecond || getLinuxClockTicks();
    const surfaces = [];
    let pids = [];
    try {
        pids = fs.readdirSync(procRoot).filter(name => /^\d+$/.test(name));
    } catch {
        return surfaces;
    }

    for (const pid of pids) {
        let command = '';
        try {
            command = fs.readFileSync(path.join(procRoot, pid, 'cmdline'), 'utf-8').replace(/\0/g, ' ').trim();
        } catch {
            continue;
        }
        const surface = classifySurfaceCommand(command);
        if (!surface) continue;
        let startedAtMs = 0;
        try {
            startedAtMs = parseProcStartTime(procRoot, pid, bootTimeMs, clockTicksPerSecond);
        } catch {}
        let ppid = 0;
        try {
            const status = fs.readFileSync(path.join(procRoot, pid, 'status'), 'utf-8');
            const match = status.match(/^PPid:\s*(\d+)/m);
            if (match) ppid = Number(match[1]);
        } catch {}
        surfaces.push({
            pid: Number(pid),
            ppid,
            kind: surface.kind,
            label: surface.label,
            command,
            startedAtMs,
            startedAt: startedAtMs ? new Date(startedAtMs).toISOString() : '',
            source: 'linux'
        });
    }
    return surfaces;
}

function parseWindowsDate(value) {
    if (typeof value === 'number' && Number.isFinite(value)) {
        return value < 1e12 ? value * 1000 : value;
    }
    if (typeof value === 'string') {
        const match = value.match(/\/Date\((\d+)\)\//);
        if (match) return Number(match[1]);
        const parsed = Date.parse(value);
        if (Number.isFinite(parsed)) return parsed;
    }
    return 0;
}

function listWindowsSurfaces() {
    try {
        const script = "@(Get-CimInstance Win32_Process -Filter \"Name='Antigravity.exe' OR Name='Antigravity IDE.exe'\" | Select-Object ProcessId,Name,CreationDate,CommandLine) | ConvertTo-Json -Compress";
        const raw = execFileSync('powershell.exe', ['-NoProfile', '-Command', script], {
            encoding: 'utf-8',
            timeout: 8000,
            stdio: ['ignore', 'pipe', 'ignore']
        });
        const parsed = JSON.parse(raw);
        const list = Array.isArray(parsed) ? parsed : (parsed ? [parsed] : []);
        return list.map(item => {
            const surface = classifySurfaceCommand(item.CommandLine || item.Name || '');
            if (!surface) return null;
            const startedAtMs = parseWindowsDate(item.CreationDate);
            return {
                pid: Number(item.ProcessId) || 0,
                kind: surface.kind,
                label: surface.label,
                command: item.CommandLine || item.Name || '',
                startedAtMs,
                startedAt: startedAtMs ? new Date(startedAtMs).toISOString() : '',
                source: 'windows'
            };
        }).filter(Boolean);
    } catch {
        return [];
    }
}

function listMacSurfaces() {
    try {
        const raw = execFileSync('ps', ['-axo', 'pid=,lstart=,command='], {
            encoding: 'utf-8',
            timeout: 3000,
            stdio: ['ignore', 'pipe', 'ignore']
        });
        return raw.split('\n').map(line => {
            const match = line.trim().match(/^(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.*)$/);
            if (!match) return null;
            const surface = classifySurfaceCommand(match[3]);
            if (!surface) return null;
            const startedAtMs = Date.parse(match[2]) || 0;
            return {
                pid: Number(match[1]),
                kind: surface.kind,
                label: surface.label,
                command: match[3],
                startedAtMs,
                startedAt: startedAtMs ? new Date(startedAtMs).toISOString() : '',
                source: 'mac'
            };
        }).filter(Boolean);
    } catch {
        return [];
    }
}

let surfaceCache = { at: 0, value: [] };

function getRunningSurfaces(options = {}) {
    if (!options.refresh && surfaceCache.value.length > 0 && Date.now() - surfaceCache.at < 30000) {
        return clone(surfaceCache.value);
    }
    const surfaces = [];
    if (process.platform === 'linux') surfaces.push(...listLinuxSurfaces(options));
    if (process.platform === 'darwin') surfaces.push(...listMacSurfaces());
    if (process.platform === 'win32' || process.platform === 'linux') {
        surfaces.push(...listWindowsSurfaces());
    }
    surfaceCache = { at: Date.now(), value: surfaces };
    return clone(surfaces);
}

function restartT3Provider() {
    if (process.platform !== 'linux') {
        return { found: 0, restarted: [], failed: [], skipped: 'unsupported-platform' };
    }
    let surfaces = [];
    try {
        surfaces = getRunningSurfaces({ refresh: true })
            .filter(surface => surface.kind === 't3-acp');
    } catch (error) {
        return { found: 0, restarted: [], failed: [String((error && error.message) || error)] };
    }
    const pids = [...new Set(surfaces.map(surface => Number(surface.pid)).filter(Boolean))];
    if (pids.length === 0) return { found: 0, restarted: [], failed: [] };
    const failed = [];
    for (const pid of pids) {
        try {
            process.kill(pid, 'SIGTERM');
        } catch (error) {
            failed.push(`${pid}: ${error.message}`);
        }
    }
    return { found: pids.length, restarted: pids, failed };
}

function evaluateSurfaces(surfaces, appliedAt) {
    const appliedAtMs = Date.parse(appliedAt || '') || 0;
    const counts = new Map();
    const enriched = (surfaces || []).map(surface => {
        const startedAtMs = Number(
            surface.startedAtMs
            || (surface.startedAt ? Date.parse(surface.startedAt) : 0)
        ) || 0;
        counts.set(surface.kind, (counts.get(surface.kind) || 0) + 1);
        const orphan = Boolean(
            surface.kind === 'agent-hub'
            && Number(surface.ppid) === 1
        );
        return {
            ...surface,
            startedAtMs,
            startedAt: startedAtMs ? new Date(startedAtMs).toISOString() : (surface.startedAt || ''),
            orphan,
            stale: Boolean(appliedAtMs && startedAtMs && startedAtMs < appliedAtMs)
        };
    });
    const mainSurfaceKinds = new Set(['desktop-wsl', 'ide-wsl', 'desktop-win', 'ide-win']);
    const duplicates = [...counts.entries()]
        .filter(([kind, count]) => count > 1 && mainSurfaceKinds.has(kind))
        .map(([kind, count]) => ({ kind, count }));
    const orphanHubs = enriched.filter(surface => surface.orphan);
    return {
        appliedAt: appliedAt || '',
        surfaces: enriched,
        stale: enriched.filter(surface => surface.stale),
        restartRequired: enriched.filter(surface => surface.stale && !surface.orphan),
        orphanHubs,
        duplicates
    };
}

function getPermissionWarnings() {
    if (process.platform === 'win32') return [];
    const warnings = [];
    const targets = [
        ...getProfilesFilePaths(),
        ...Object.values(getTokenFilePaths()).flat()
    ];
    for (const filePath of new Set(targets)) {
        if (filePath.startsWith('/mnt/c/')) continue;
        try {
            if (!fs.existsSync(filePath)) continue;
            const mode = fs.statSync(filePath).mode & 0o777;
            if ((mode & 0o077) !== 0) {
                warnings.push({
                    path: filePath,
                    mode: mode.toString(8),
                    reason: 'group/other permissions are set; expected 600'
                });
            }
        } catch {}
    }
    return warnings;
}

const KEYRING_TARGET = 'gemini:antigravity';
const KEYRING_TEST_TARGET = 'gemini:antigravity.test';

function isWslEnvironment() {
    if (process.platform !== 'linux') return false;
    if (process.env.WSL_DISTRO_NAME || process.env.WSL_INTEROP) return true;
    try {
        return /microsoft/i.test(fs.readFileSync('/proc/version', 'utf-8'));
    } catch {
        return false;
    }
}

const WINDOWS_KEYRING_SCRIPT = String.raw`
$ErrorActionPreference = 'Stop'
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgyCredReader {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct CREDENTIAL {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern bool CredRead(string target, uint type, uint flags, out IntPtr credential);
    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern void CredFree(IntPtr credential);
}
"@
$target = '__AGY_KEYRING_TARGET__'
$ptr = [IntPtr]::Zero
if (-not [AgyCredReader]::CredRead($target, 1, 0, [ref]$ptr)) {
    [pscustomobject]@{ Found = $false } | ConvertTo-Json -Compress
    exit 0
}
try {
    $cred = [Runtime.InteropServices.Marshal]::PtrToStructure($ptr, [type][AgyCredReader+CREDENTIAL])
    $bytes = New-Object byte[] $cred.CredentialBlobSize
    if ($cred.CredentialBlobSize -gt 0 -and $cred.CredentialBlob -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::Copy($cred.CredentialBlob, $bytes, 0, $bytes.Length)
    }
    $utf8 = [Text.Encoding]::UTF8.GetString($bytes)
    $raw = $utf8
    $decoded = $null
    try { $decoded = $utf8 | ConvertFrom-Json } catch { }
    if (-not $decoded) {
        $unicode = [Text.Encoding]::Unicode.GetString($bytes)
        try {
            $decoded = $unicode | ConvertFrom-Json
            $raw = $unicode
        } catch { }
    }
    $email = ''
    if ($decoded) {
        if ($decoded.id_token_email) { $email = [string]$decoded.id_token_email }
        elseif ($decoded.email) { $email = [string]$decoded.email }
        elseif ($decoded.token -and $decoded.token.email) { $email = [string]$decoded.token.email }
    }
    if ($email) {
        $emails = @($email)
    } else {
        $emails = [regex]::Matches($raw, '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}') |
            ForEach-Object { $_.Value } | Sort-Object -Unique
    }
    [pscustomobject]@{
        Found = $true
        TargetName = $cred.TargetName
        UserName = $cred.UserName
        BlobLength = $cred.CredentialBlobSize
        Persist = $cred.Persist
        Raw = $raw
        Email = $email
        Emails = @($emails)
        HasRefresh = ($raw -match 'refresh_token')
        HasAccess = ($raw -match 'access_token')
        HasIdToken = ($raw -match 'id_token')
    } | ConvertTo-Json -Depth 4 -Compress
}
finally {
    [AgyCredReader]::CredFree($ptr)
}
`;

function parseKeyringReport(payload) {
    const found = Boolean(payload && payload.Found);
    const rawEmails = payload && payload.Emails;
    const emails = Array.isArray(rawEmails) ? rawEmails : (rawEmails ? [rawEmails] : []);
    const email = normalizeEmail(
        (payload && payload.Email)
        || emails.find(value => typeof value === 'string' && value.includes('@'))
        || ''
    );
    return {
        available: found,
        provider: 'windows-credential-manager',
        target: KEYRING_TARGET,
        username: payload && payload.UserName ? String(payload.UserName) : 'antigravity',
        email,
        emails: email ? [email] : emails,
        hasRefreshToken: Boolean(payload && payload.HasRefresh),
        hasAccessToken: Boolean(payload && payload.HasAccess),
        hasIdToken: Boolean(payload && payload.HasIdToken),
        blobLength: Number(payload && payload.BlobLength) || 0,
        managed: true
    };
}

function parseKeyringCredential(payload) {
    if (!payload || !payload.Found) return null;
    const raw = typeof payload.Raw === 'string' ? payload.Raw : '';
    if (!raw.trim()) return null;
    const parsed = safeJsonParse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const rawEmails = payload.Emails;
    const emails = Array.isArray(rawEmails) ? rawEmails : (rawEmails ? [rawEmails] : []);
    const email = normalizeEmail(
        extractEmailFromToken(parsed)
        || payload.Email
        || emails.find(value => typeof value === 'string' && value.includes('@'))
        || ''
    );
    if (!email) return null;
    const tokenPayload = getTokenPayload(parsed) || {};
    return {
        provider: 'windows-credential-manager',
        target: String(payload.TargetName || KEYRING_TARGET),
        username: String(payload.UserName || 'antigravity'),
        email,
        hasRefreshToken: nonEmptyString(tokenPayload.refresh_token),
        hasAccessToken: nonEmptyString(tokenPayload.access_token),
        hasIdToken: Boolean(tokenPayload.id_token),
        blobLength: Number(payload.BlobLength) || Buffer.byteLength(raw, 'utf-8'),
        persist: Number(payload.Persist) || 0,
        refreshFingerprint: tokenFingerprint(parsed),
        raw
    };
}

function readWindowsKeyring(options = {}) {
    const credential = readWindowsKeyringCredential(options);
    if (!credential) {
        return {
            available: false,
            provider: 'windows-credential-manager',
            target: options.target || KEYRING_TARGET,
            managed: true,
            reason: 'not-found'
        };
    }
    return redactedKeyringRecord(credential);
}

function readWindowsKeyringCredential(options = {}) {
    if (process.platform !== 'win32' && !options.force && !isWslEnvironment()) {
        return null;
    }
    const target = options.target || KEYRING_TARGET;
    if (target !== KEYRING_TARGET && target !== KEYRING_TEST_TARGET) return null;
    try {
        const script = WINDOWS_KEYRING_SCRIPT.replace('__AGY_KEYRING_TARGET__', target);
        const raw = execFileSync('powershell.exe', [
            '-NoProfile',
            '-ExecutionPolicy',
            'Bypass',
            '-Command',
            script
        ], {
            encoding: 'utf-8',
            timeout: options.timeout || 8000,
            stdio: ['ignore', 'pipe', 'ignore']
        });
        const trimmed = raw.trim();
        if (!trimmed) return null;
        return parseKeyringCredential(JSON.parse(trimmed));
    } catch {
        return null;
    }
}

const WINDOWS_KEYRING_WRITE_SCRIPT = String.raw`
$ErrorActionPreference = 'Stop'
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgyCredWriter {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct CREDENTIAL {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern bool CredWrite(ref CREDENTIAL credential, uint flags);
}
"@
$payloadText = [Console]::In.ReadToEnd()
if ([string]::IsNullOrWhiteSpace($payloadText)) { throw 'no payload' }
$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($payloadText.Trim())) | ConvertFrom-Json
$bytes = [Convert]::FromBase64String($payload.blobBase64)
$blob = [Runtime.InteropServices.Marshal]::AllocHGlobal($bytes.Length)
try {
    [Runtime.InteropServices.Marshal]::Copy($bytes, 0, $blob, $bytes.Length)
    $cred = New-Object AgyCredWriter+CREDENTIAL
    $cred.Type = 1
    $cred.TargetName = [string]$payload.target
    $cred.UserName = [string]$payload.username
    $cred.Persist = [uint32]$payload.persist
    $cred.CredentialBlobSize = [uint32]$bytes.Length
    $cred.CredentialBlob = $blob
    if (-not [AgyCredWriter]::CredWrite([ref]$cred, 0)) {
        throw "CredWrite failed: $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
    }
    [pscustomobject]@{ Written = $true } | ConvertTo-Json -Compress
}
finally {
    [Runtime.InteropServices.Marshal]::FreeHGlobal($blob)
}
`;

function writeWindowsKeyringCredential(record, options = {}) {
    const target = record && record.target ? record.target : KEYRING_TARGET;
    if (target !== KEYRING_TARGET && target !== KEYRING_TEST_TARGET) {
        throw new Error('Refusing to write an unknown keyring target.');
    }
    const raw = record && typeof record.raw === 'string' ? record.raw : '';
    if (!raw.trim()) throw new Error('The keyring credential has no payload.');
    if (Buffer.byteLength(raw, 'utf-8') > 65536) throw new Error('The keyring credential is too large.');
    const parsed = safeJsonParse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('The keyring credential is not valid JSON.');
    }
    const persist = [1, 2, 3].includes(Number(record.persist)) ? Number(record.persist) : 2;
    const payload = Buffer.from(JSON.stringify({
        target,
        username: record.username || 'antigravity',
        persist,
        blobBase64: Buffer.from(raw, 'utf-8').toString('base64')
    }), 'utf-8').toString('base64');

    const output = execFileSync('powershell.exe', [
        '-NoProfile',
        '-ExecutionPolicy',
        'Bypass',
        '-Command',
        WINDOWS_KEYRING_WRITE_SCRIPT
    ], {
        input: payload,
        encoding: 'utf-8',
        timeout: options.timeout || 15000,
        stdio: ['pipe', 'pipe', 'pipe']
    });
    const result = JSON.parse(output.trim() || '{}');
    if (!result.Written) throw new Error('Could not write the Windows Credential Manager entry.');
    keyringCache = { at: 0, value: null };
    return true;
}

const WINDOWS_KEYRING_DELETE_SCRIPT = String.raw`
$ErrorActionPreference = 'Stop'
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class AgyCredDeleter {
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern bool CredDelete(string target, uint type, uint flags);
}
"@
$target = '__AGY_KEYRING_TARGET__'
if ([AgyCredDeleter]::CredDelete($target, 1, 0)) {
    [pscustomobject]@{ Deleted = $true } | ConvertTo-Json -Compress
} else {
    [pscustomobject]@{ Deleted = $false; ErrorCode = [Runtime.InteropServices.Marshal]::GetLastWin32Error() } | ConvertTo-Json -Compress
}
`;

function deleteWindowsKeyringCredential(target = KEYRING_TARGET, options = {}) {
    if (target !== KEYRING_TARGET && target !== KEYRING_TEST_TARGET) {
        throw new Error('Refusing to delete an unknown keyring target.');
    }
    const script = WINDOWS_KEYRING_DELETE_SCRIPT.replace('__AGY_KEYRING_TARGET__', target);
    const output = execFileSync('powershell.exe', [
        '-NoProfile',
        '-ExecutionPolicy',
        'Bypass',
        '-Command',
        script
    ], {
        encoding: 'utf-8',
        timeout: options.timeout || 8000,
        stdio: ['ignore', 'pipe', 'ignore']
    });
    const result = JSON.parse(output.trim() || '{}');
    keyringCache = { at: 0, value: null };
    return Boolean(result.Deleted);
}

function getRealKeyringProvider() {
    const available = process.platform === 'win32' || isWslEnvironment();
    return {
        id: 'windows-credential-manager',
        target: KEYRING_TARGET,
        available,
        read(options = {}) {
            return readWindowsKeyringCredential(options);
        },
        write(record) {
            return writeWindowsKeyringCredential(record);
        },
        delete(target = KEYRING_TARGET) {
            return deleteWindowsKeyringCredential(target);
        }
    };
}

let keyringProviderOverride = null;

function getKeyringProvider() {
    return keyringProviderOverride || getRealKeyringProvider();
}

function setKeyringProviderForTests(provider) {
    keyringProviderOverride = provider;
    keyringCache = { at: 0, value: null };
}

let keyringPolicyOverride = null;

function setKeyringPolicyForTests(policy) {
    keyringPolicyOverride = policy ? { ...policy } : null;
    keyringCache = { at: 0, value: null };
}

function getKeyringPolicy(options = {}) {
    if (keyringPolicyOverride) return { ...keyringPolicyOverride };
    const provider = getKeyringProvider();
    const providerAvailable = Boolean(provider && provider.available);
    const wsl = isWslEnvironment();
    const credentialPresent = options.credentialPresent === undefined
        ? null
        : Boolean(options.credentialPresent);
    if (!providerAvailable) {
        return {
            providerAvailable: false,
            credentialPresent: false,
            policy: 'unsupported',
            required: false,
            mustConverge: false,
            reason: 'unsupported-platform',
            wsl
        };
    }
    if (wsl) {
        if (credentialPresent) {
            return {
                providerAvailable: true,
                credentialPresent: true,
                policy: 'mirror',
                required: false,
                mustConverge: true,
                reason: 'windows-credential-present',
                wsl: true
            };
        }
        return {
            providerAvailable: true,
            credentialPresent: Boolean(credentialPresent),
            policy: 'optional',
            required: false,
            mustConverge: false,
            reason: 'wsl-file-storage',
            wsl: true
        };
    }
    return {
        providerAvailable: true,
        credentialPresent: Boolean(credentialPresent),
        policy: 'managed',
        required: true,
        mustConverge: true,
        reason: 'windows-credential-manager',
        wsl: false
    };
}

function deriveKeyringRecord(entry, fallbackEmail) {
    if (!entry || typeof entry !== 'object') return null;
    const fileTokens = normalizeFileTokens(entry.file_tokens || entry);
    let source = null;
    for (const category of FILE_CATEGORIES) {
        if (fileTokens[category] && hasTokenStrings(fileTokens[category])) {
            source = fileTokens[category];
            break;
        }
    }
    if (!source) return null;

    const payload = getTokenPayload(source) || {};
    const email = normalizeEmail(
        entry.email
        || fallbackEmail
        || extractEmailFromToken(source)
        || ''
    );
    if (!email) return null;

    const refreshToken = nonEmptyString(payload.refresh_token) ? payload.refresh_token : '';
    const accessToken = nonEmptyString(payload.access_token) ? payload.access_token : '';
    const expiry = payload.expiry || payload.expires_at || payload.expiresAt || '';
    if (!refreshToken || !accessToken || !expiry) return null;

    const raw = JSON.stringify({
        token: {
            access_token: accessToken,
            token_type: payload.token_type || 'Bearer',
            refresh_token: refreshToken,
            expiry,
            expires_in: Number(payload.expires_in) || 3600
        },
        auth_method: source.auth_method || 'consumer',
        id_token_email: email
    });

    return normalizeKeyringRecord({
        provider: 'windows-credential-manager',
        target: KEYRING_TARGET,
        username: 'antigravity',
        email,
        raw,
        refreshFingerprint: tokenFingerprint(JSON.parse(raw)),
        persist: 2
    }, email);
}

function planKeyringRestore(entry, policy = getKeyringPolicy(), currentKeyring = undefined) {
    const email = entry && entry.email ? entry.email : '';
    if (!policy.providerAvailable) {
        return {
            action: 'unavailable',
            required: Boolean(policy.required),
            mustConverge: Boolean(policy.mustConverge),
            reason: 'provider-unavailable'
        };
    }

    const current = currentKeyring === undefined
        ? getKeyringCredential({ refresh: true })
        : currentKeyring;
    const foreign = Boolean(
        current
        && email
        && canonicalEmail(current.email) !== canonicalEmail(email)
    );

    if (entry && entry.keyring) {
        return {
            action: 'write',
            required: Boolean(policy.required),
            mustConverge: Boolean(policy.mustConverge),
            reason: 'profile-keyring'
        };
    }
    if (foreign) {
        const derived = deriveKeyringRecord(entry, email);
        if (derived) {
            return {
                action: 'derive',
                required: Boolean(policy.required),
                mustConverge: true,
                reason: 'derived-from-profile-token',
                record: derived,
                currentEmail: current.email || ''
            };
        }
        return {
            action: 'delete',
            required: Boolean(policy.required),
            mustConverge: true,
            reason: 'foreign-keyring-without-token',
            currentEmail: current.email || ''
        };
    }
    if (policy.required) {
        return {
            action: 'missing',
            required: true,
            mustConverge: true,
            reason: 'keyring-required-missing'
        };
    }
    return {
        action: 'skip',
        required: false,
        mustConverge: Boolean(policy.mustConverge),
        reason: 'keyring-optional'
    };
}

function getKeyringStatus(options = {}) {
    const provider = getKeyringProvider();
    const record = provider && provider.available
        ? getKeyringCredential({ refresh: Boolean(options.refresh) })
        : null;
    const policy = getKeyringPolicy({ credentialPresent: Boolean(record) });
    return {
        ...policy,
        credentialPresent: Boolean(record),
        email: record ? record.email : ''
    };
}

function normalizeKeyringRecord(raw, fallbackEmail) {
    if (!raw) return null;
    const source = typeof raw === 'string' ? { raw } : raw;
    if (!source || typeof source !== 'object') return null;
    const target = source.target || KEYRING_TARGET;
    if (target !== KEYRING_TARGET && target !== KEYRING_TEST_TARGET) return null;
    const rawText = typeof source.raw === 'string' ? source.raw : '';
    if (!rawText.trim() || Buffer.byteLength(rawText, 'utf-8') > 65536) return null;
    const parsed = safeJsonParse(rawText);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const email = normalizeEmail(
        source.email
        || extractEmailFromToken(parsed)
        || fallbackEmail
        || ''
    );
    if (!email) return null;
    const tokenPayload = getTokenPayload(parsed) || {};
    const refreshFingerprint = source.refreshFingerprint || tokenFingerprint(parsed);
    return {
        provider: source.provider || 'windows-credential-manager',
        target,
        username: source.username || 'antigravity',
        email,
        hasRefreshToken: nonEmptyString(tokenPayload.refresh_token),
        hasAccessToken: nonEmptyString(tokenPayload.access_token),
        hasIdToken: Boolean(tokenPayload.id_token),
        blobLength: Number(source.blobLength) || Buffer.byteLength(rawText, 'utf-8'),
        persist: Number(source.persist) || 0,
        refreshFingerprint,
        raw: rawText
    };
}

function redactedKeyringRecord(record) {
    if (!record) return null;
    return {
        available: true,
        provider: record.provider || 'windows-credential-manager',
        target: record.target || KEYRING_TARGET,
        username: record.username || 'antigravity',
        email: record.email || '',
        emails: record.email ? [record.email] : [],
        hasRefreshToken: Boolean(record.hasRefreshToken),
        hasAccessToken: Boolean(record.hasAccessToken),
        hasIdToken: Boolean(record.hasIdToken),
        blobLength: Number(record.blobLength) || 0,
        managed: true
    };
}

function getKeyringCredential(options = {}) {
    const provider = getKeyringProvider();
    if (!provider || !provider.available) return null;
    const target = options.target || provider.target || KEYRING_TARGET;
    const record = provider.read({ ...options, target });
    return normalizeKeyringRecord(record, options.email);
}

function verifyKeyringRecord(record) {
    if (!record) return { ok: false, matches: false, present: false, email: '', target: KEYRING_TARGET };
    const current = getKeyringCredential({ refresh: true, target: record.target, email: record.email });
    if (!current) {
        return {
            ok: false,
            matches: false,
            present: false,
            email: '',
            target: record.target || KEYRING_TARGET,
            expectedEmail: record.email
        };
    }
    const emailMatches = canonicalEmail(current.email) === canonicalEmail(record.email);
    const fingerprintMatches = !record.refreshFingerprint
        || current.refreshFingerprint === record.refreshFingerprint;
    return {
        ok: emailMatches && fingerprintMatches,
        matches: emailMatches && fingerprintMatches,
        present: true,
        email: current.email,
        expectedEmail: record.email,
        target: current.target || record.target || KEYRING_TARGET,
        refreshFingerprint: current.refreshFingerprint || ''
    };
}

let keyringCache = { at: 0, value: null };

function getKeyringReport(options = {}) {
    const provider = getKeyringProvider();
    if (!provider || !provider.available) {
        const policy = getKeyringPolicy({ credentialPresent: false });
        return {
            available: false,
            providerAvailable: false,
            credentialPresent: false,
            policy: policy.policy,
            required: Boolean(policy.required),
            mustConverge: Boolean(policy.mustConverge),
            provider: provider && provider.id ? provider.id : 'none',
            target: KEYRING_TARGET,
            managed: false,
            reason: 'unsupported-platform'
        };
    }
    if (!options.refresh && keyringCache.value && Date.now() - keyringCache.at < 30000) {
        return clone(keyringCache.value);
    }
    const record = getKeyringCredential({ refresh: true, target: options.target || KEYRING_TARGET });
    const policy = getKeyringPolicy({ credentialPresent: Boolean(record) });
    const report = record
        ? {
            ...redactedKeyringRecord(record),
            available: true,
            providerAvailable: true,
            credentialPresent: true,
            email: record.email,
            policy: policy.policy,
            required: Boolean(policy.required),
            mustConverge: Boolean(policy.mustConverge)
        }
        : {
            available: false,
            providerAvailable: true,
            credentialPresent: false,
            email: '',
            policy: policy.policy,
            required: Boolean(policy.required),
            mustConverge: Boolean(policy.mustConverge),
            provider: provider.id || 'windows-credential-manager',
            target: options.target || KEYRING_TARGET,
            managed: true,
            reason: 'not-found'
        };
    keyringCache = { at: Date.now(), value: report };
    return clone(report);
}

function parseQuotaDate(value) {
    if (value === null || value === undefined || value === '') return '';
    if (typeof value === 'number' && Number.isFinite(value)) {
        const ms = value > 1e12 ? value : value * 1000;
        const date = new Date(ms);
        return Number.isNaN(date.getTime()) ? '' : date.toISOString();
    }
    if (typeof value === 'string') {
        const numeric = Number(value.trim());
        if (Number.isFinite(numeric)) return parseQuotaDate(numeric);
        const parsed = Date.parse(value);
        return Number.isNaN(parsed) ? '' : new Date(parsed).toISOString();
    }
    return '';
}

function quotaNumber(value) {
    if (typeof value === 'number' && Number.isFinite(value)) return value;
    if (typeof value === 'string') {
        const match = value.replace(',', '.').match(/-?\d+(?:\.\d+)?/);
        if (match) return Number(match[0]);
    }
    return null;
}

function quotaString(value) {
    return typeof value === 'string' && value.trim() ? value.trim() : '';
}

function parseQuotaModel(raw, now = Date.now()) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const label = quotaString(raw.label)
        || quotaString(raw.name)
        || quotaString(raw.model)
        || quotaString(raw.modelName)
        || quotaString(raw.id);
    if (!label) return null;
    const remainingRaw = quotaNumber(
        raw.remainingPercentage
        ?? raw.remaining_percentage
        ?? raw.remainingPct
        ?? raw.remaining_pct
        ?? raw.remaining
        ?? raw.remainingFraction
    );
    if (remainingRaw === null) return null;
    let fraction = remainingRaw > 1 ? remainingRaw / 100 : remainingRaw;
    fraction = Math.max(0, Math.min(1, fraction));
    const timeUntilResetMs = quotaNumber(raw.timeUntilResetMs ?? raw.time_until_reset_ms);
    const resetAt = parseQuotaDate(
        raw.resetTime
        ?? raw.reset_time
        ?? raw.resetAt
        ?? raw.reset_at
        ?? raw.quotaResetTime
    ) || (timeUntilResetMs !== null ? new Date(now + timeUntilResetMs).toISOString() : '');
    const exhausted = Boolean(
        raw.isExhausted
        ?? raw.exhausted
        ?? raw.is_exhausted
        ?? (typeof raw.status === 'string' && raw.status.toLowerCase() === 'exhausted')
    ) || fraction <= 0;
    return {
        label,
        remainingPercent: Math.round(fraction * 1000) / 10,
        exhausted,
        resetAt
    };
}

function parseQuotaPayload(payload, now = Date.now()) {
    if (!payload) return [];
    let candidates = [];
    if (Array.isArray(payload)) {
        candidates = payload;
    } else if (Array.isArray(payload.models)) {
        candidates = payload.models;
    } else if (payload.quota && Array.isArray(payload.quota.models)) {
        candidates = payload.quota.models;
    } else if (payload.data && Array.isArray(payload.data.models)) {
        candidates = payload.data.models;
    } else if (
        payload.remainingPercentage !== undefined
        || payload.remaining_percentage !== undefined
        || payload.remaining !== undefined
    ) {
        candidates = [payload];
    }
    return candidates.map(item => parseQuotaModel(item, now)).filter(Boolean);
}

function discoverQuotaPaths() {
    const paths = [];
    for (const geminiDir of getGeminiDirs()) {
        for (const sub of ['', 'antigravity', 'antigravity-cli', 'antigravity-ide', 'cache', 'antigravity-cli/cache', 'antigravity-ide/cache']) {
            const directory = path.join(geminiDir, sub);
            for (const entry of readdirSafe(directory)) {
                if (entry.isFile() && /(quota|usage).*\.json$/i.test(entry.name)) {
                    paths.push(path.join(directory, entry.name));
                }
            }
        }
    }
    return [...new Set(paths)];
}

function readQuotaFromFiles(options = {}) {
    const candidates = (options.quotaPaths || discoverQuotaPaths())
        .map(filePath => ({ filePath, stat: statSafe(filePath) }))
        .filter(item => item.stat && item.stat.isFile())
        .sort((left, right) => right.stat.mtimeMs - left.stat.mtimeMs)
        .slice(0, 8);
    for (const { filePath, stat } of candidates) {
        try {
            const payload = JSON.parse(fs.readFileSync(filePath, 'utf-8'));
            const models = parseQuotaPayload(payload);
            if (models.length > 0) {
                return {
                    models,
                    source: filePath,
                    updatedAt: new Date(stat.mtimeMs).toISOString()
                };
            }
        } catch {}
    }
    return { models: [], source: '', updatedAt: '' };
}

function readFileTail(filePath, maxBytes = 200000) {
    const stat = statSafe(filePath);
    if (!stat || !stat.isFile()) return '';
    const length = Math.min(stat.size, maxBytes);
    if (length <= 0) return '';
    const buffer = Buffer.alloc(length);
    const fd = fs.openSync(filePath, 'r');
    try {
        fs.readSync(fd, buffer, 0, length, stat.size - length);
    } finally {
        fs.closeSync(fd);
    }
    return buffer.toString('utf-8');
}

function discoverQuotaLogDirs() {
    const dirs = [];
    for (const geminiDir of getGeminiDirs()) {
        for (const sub of ['antigravity-cli/log', 'antigravity/log', 'antigravity-ide/log', 'log']) {
            dirs.push(path.join(geminiDir, sub));
        }
    }
    return [...new Set(dirs)];
}

function readQuotaFromLogs(options = {}) {
    const directories = options.logDirs || discoverQuotaLogDirs();
    const files = [];
    for (const directory of directories) {
        for (const entry of readdirSafe(directory)) {
            if (!entry.isFile() || !/\.log$/i.test(entry.name)) continue;
            const filePath = path.join(directory, entry.name);
            const stat = statSafe(filePath);
            if (stat && Date.now() - stat.mtimeMs < 24 * 60 * 60 * 1000) {
                files.push({ filePath, stat });
            }
        }
    }
    files.sort((left, right) => right.stat.mtimeMs - left.stat.mtimeMs);

    const signals = [];
    let models = [];
    let source = '';
    for (const { filePath, stat } of files.slice(0, 4)) {
        const text = readFileTail(filePath);
        if (!text) continue;
        for (const line of text.split(/\r?\n/)) {
            if (signals.length < 5 && /\b429\b|RESOURCE_EXHAUSTED|quota exhausted|rate limit/i.test(line)) {
                const modelMatch = line.match(/(?:model|models?)[=:\s"']+([A-Za-z0-9._-]+)/i);
                signals.push({
                    kind: 'rate-limit',
                    at: new Date(stat.mtimeMs).toISOString(),
                    model: modelMatch ? modelMatch[1] : ''
                });
            }
            if (/remainingPercentage|remaining_percentage|remainingPct/i.test(line) && line.includes('{')) {
                const start = line.indexOf('{');
                const end = line.lastIndexOf('}');
                if (start >= 0 && end > start) {
                    const payload = safeJsonParse(line.slice(start, end + 1));
                    const parsed = parseQuotaPayload(payload);
                    if (parsed.length > 0) {
                        models = parsed;
                        source = filePath;
                        break;
                    }
                }
            }
        }
        if (models.length > 0) break;
    }
    return {
        models,
        rateLimited: signals.length > 0,
        signals,
        source,
        updatedAt: files[0] ? new Date(files[0].stat.mtimeMs).toISOString() : ''
    };
}

function parseUsageText(text) {
    const models = [];
    for (const line of String(text || '').split(/\r?\n/)) {
        const parts = line.split('\t').map(part => part.trim()).filter(Boolean);
        if (parts.length < 4) continue;
        const percent = quotaNumber(parts[2]);
        if (percent === null) continue;
        const model = parseQuotaModel({
            label: `${parts[0]} — ${parts[1]}`,
            remainingPercentage: percent,
            resetTime: parts[3]
        });
        if (model) models.push(model);
    }
    return models;
}

function parseUsageOutput(output) {
    if (!output) return { models: [], source: 'agy /usage' };
    let parsed = output;
    if (typeof output === 'string') {
        parsed = safeJsonParse(output);
        if (!parsed) {
            return { models: parseUsageText(output), source: 'agy /usage' };
        }
    }
    const data = (parsed && parsed.command && parsed.command.data)
        || (parsed && parsed.data)
        || parsed;
    const models = [];
    if (data && Array.isArray(data.groups)) {
        for (const group of data.groups) {
            const groupName = quotaString(group.name) || 'Quota';
            for (const bucket of Array.isArray(group.buckets) ? group.buckets : []) {
                const fraction = quotaNumber(
                    bucket.remaining_fraction
                    ?? bucket.remainingFraction
                    ?? bucket.remaining
                );
                if (fraction === null) continue;
                const model = parseQuotaModel({
                    label: `${groupName} — ${quotaString(bucket.name) || quotaString(bucket.window) || 'limit'}`,
                    remainingPercentage: fraction,
                    resetTime: bucket.reset_time ?? bucket.resetTime,
                    isExhausted: fraction <= 0
                });
                if (model) models.push(model);
            }
        }
    }
    if (models.length === 0 && parsed && typeof parsed.response === 'string') {
        models.push(...parseUsageText(parsed.response));
    }
    return { models, source: 'agy /usage' };
}

function getUsageCandidates(options = {}) {
    return [
        options.cliPath,
        process.env.AGY_CLI_PATH,
        path.join(os.homedir(), '.gemini', 'bin', 'agy'),
        'agy'
    ].filter(Boolean);
}

function runUsageCommand(options = {}) {
    const candidates = getUsageCandidates(options);
    for (const candidate of candidates) {
        if (candidate !== 'agy' && !fs.existsSync(candidate)) continue;
        try {
            const output = execFileSync(candidate, ['--print', '/usage', '--output-format', 'json'], {
                encoding: 'utf-8',
                timeout: options.usageTimeout || 20000,
                stdio: ['ignore', 'pipe', 'ignore']
            });
            const parsed = parseUsageOutput(output);
            if (parsed.models.length > 0) return parsed;
        } catch {}
    }
    return { models: [], source: 'agy /usage' };
}

let usageCommandPromise = null;

function runUsageCommandAsync(options = {}) {
    if (usageCommandPromise) return usageCommandPromise;
    usageCommandPromise = new Promise(resolve => {
        const candidates = getUsageCandidates(options);
        const tryNext = index => {
            if (index >= candidates.length) {
                resolve({ models: [], source: 'agy /usage' });
                return;
            }
            const candidate = candidates[index];
            if (candidate !== 'agy' && !fs.existsSync(candidate)) {
                tryNext(index + 1);
                return;
            }
            execFile(candidate, ['--print', '/usage', '--output-format', 'json'], {
                encoding: 'utf-8',
                timeout: options.usageTimeout || 6000,
                maxBuffer: 4 * 1024 * 1024,
                windowsHide: true
            }, (error, stdout) => {
                if (error) {
                    if (error.code === 'ENOENT') {
                        tryNext(index + 1);
                        return;
                    }
                    resolve({ models: [], source: 'agy /usage' });
                    return;
                }
                if (stdout) {
                    const parsed = parseUsageOutput(stdout);
                    if (parsed.models.length > 0) {
                        resolve(parsed);
                        return;
                    }
                }
                resolve({ models: [], source: 'agy /usage' });
            });
        };
        tryNext(0);
    });
    usageCommandPromise.finally(() => {
        usageCommandPromise = null;
    });
    return usageCommandPromise;
}

let quotaCache = { at: 0, value: null };

function buildQuotaReport(files, logs, liveModels, wantsLive) {
    const seen = new Set();
    const models = [];
    for (const model of [...liveModels, ...files.models, ...logs.models]) {
        const key = String(model.label || '').toLowerCase();
        if (!key || seen.has(key)) continue;
        seen.add(key);
        models.push(model);
    }
    return {
        available: models.length > 0,
        live: liveModels.length > 0,
        source: liveModels.length > 0 ? 'agy /usage' : (files.source || logs.source || ''),
        updatedAt: liveModels.length > 0 ? new Date().toISOString() : (files.updatedAt || logs.updatedAt || ''),
        models,
        rateLimited: Boolean(logs.rateLimited),
        signals: logs.signals || [],
        reason: models.length > 0 ? '' : (wantsLive ? 'usage-unavailable' : 'no-local-quota-cache')
    };
}

function getQuotaReport(options = {}) {
    const wantsLive = Boolean(options.live || options.usageRunner || options.usageOutput);
    if (
        !options.refresh
        && quotaCache.value
        && Date.now() - quotaCache.at < 60000
        && (!wantsLive || quotaCache.value.live)
    ) {
        return clone(quotaCache.value);
    }
    const files = readQuotaFromFiles(options);
    const logs = readQuotaFromLogs(options);
    let live = null;
    if (options.usageOutput) {
        live = parseUsageOutput(options.usageOutput);
    } else if (typeof options.usageRunner === 'function') {
        live = options.usageRunner(options);
    } else if (options.live) {
        live = runUsageCommand(options);
    }
    const liveModels = live && Array.isArray(live.models) ? live.models : [];
    const report = buildQuotaReport(files, logs, liveModels, wantsLive);
    quotaCache = { at: Date.now(), value: report };
    return clone(report);
}

function getQuotaReportAsync(options = {}) {
    const wantsLive = options.live !== false;
    if (!wantsLive) {
        return Promise.resolve(getQuotaReport({ ...options, live: false, refresh: false }));
    }
    if (
        !options.refresh
        && quotaCache.value
        && quotaCache.value.live
        && Date.now() - quotaCache.at < 60000
    ) {
        return Promise.resolve(clone(quotaCache.value));
    }
    const files = readQuotaFromFiles(options);
    const logs = readQuotaFromLogs(options);
    let livePromise;
    if (options.usageOutput) {
        livePromise = Promise.resolve(parseUsageOutput(options.usageOutput));
    } else if (typeof options.usageRunnerAsync === 'function') {
        livePromise = Promise.resolve(options.usageRunnerAsync(options));
    } else {
        livePromise = runUsageCommandAsync(options);
    }
    return livePromise.then(live => {
        const liveModels = live && Array.isArray(live.models) ? live.models : [];
        const report = buildQuotaReport(files, logs, liveModels, true);
        quotaCache = { at: Date.now(), value: report };
        return clone(report);
    });
}

function getDoctorReport(options = {}) {
    const session = detectSessions({
        preferredStore: options.preferredStore || 'standaloneToken',
        includeKeyring: true
    });
    const state = readSwitchState();
    const surfaceReport = evaluateSurfaces(
        options.surfaces || getRunningSurfaces({ refresh: options.refresh }),
        state.appliedAt || ''
    );
    const permissions = getPermissionWarnings();
    const keyring = options.keyring === undefined ? getKeyringReport() : options.keyring;
    const quota = options.quota === undefined ? getQuotaReport() : options.quota;
    const warnings = [];

    if (
        keyring
        && keyring.available
        && keyring.email
        && session.email
        && canonicalEmail(keyring.email) !== canonicalEmail(session.email)
    ) {
        warnings.push({
            code: 'keyring-mismatch',
            severity: 'error',
            blocking: true,
            message: `Windows Credential Manager ${keyring.target} is ${keyring.email}, but the active account is ${session.email}; apply the target profile to reconcile the keyring.`
        });
    }

    if (keyring && keyring.required) {
        const profiles = loadProfiles();
        const missingKeyring = Object.values(profiles)
            .filter(profile => profile.complete && !profile.keyring)
            .map(profile => profile.email);
        if (missingKeyring.length > 0) {
            warnings.push({
                code: 'keyring-profile-missing',
                severity: 'warning',
                blocking: false,
                message: `Profiles without a required keyring: ${missingKeyring.join(', ')}. Sign in to each account and run agy-switch save before switching Windows surfaces.`
            });
        }
    }

    if (quota && quota.rateLimited) {
        warnings.push({
            code: 'quota-rate-limit',
            severity: 'warning',
            blocking: false,
            message: 'A recent 429 / RESOURCE_EXHAUSTED / quota signal was found in the local logs. This is informational; the switcher will not change accounts automatically.'
        });
    }
    const exhaustedModels = (quota && Array.isArray(quota.models) ? quota.models : [])
        .filter(model => model.exhausted)
        .map(model => model.label);
    if (exhaustedModels.length > 0) {
        warnings.push({
            code: 'quota-exhausted',
            severity: 'warning',
            blocking: false,
            message: `Local quota data marks these models as exhausted: ${exhaustedModels.join(', ')}.`
        });
    }

    for (const conflict of session.conflicts || []) {
        if (conflict.type === 'multiple-emails') {
            warnings.push({
                code: 'store-conflict',
                severity: 'error',
                blocking: true,
                message: `Multiple identities: ${conflict.emails.join(', ')}`
            });
        } else if (conflict.type === 'database-identity-mismatch') {
            warnings.push({
                code: 'store-conflict',
                severity: 'error',
                blocking: true,
                message: `Database identity mismatch: ${conflict.emails.join(' vs ')} (${conflict.path})`
            });
        } else if (conflict.type === 'target-mismatch') {
            const divergent = (conflict.stores || [])
                .map(store => `${store.category}@${store.home}=${store.email}`)
                .join(', ');
            warnings.push({
                code: 'store-conflict',
                severity: 'error',
                blocking: true,
                message: `Expected ${conflict.targetEmail}; divergent: ${divergent}`
            });
        }
    }

    const restartRequired = surfaceReport.restartRequired
        || surfaceReport.stale.filter(surface => !surface.orphan);
    if (restartRequired.length > 0) {
        const detail = restartRequired
            .map(surface => `${surface.label} (PID ${surface.pid || '?'})`)
            .join(', ');
        warnings.push({
            code: 'stale-surface',
            severity: 'warning',
            blocking: false,
            message: `${restartRequired.length} surface(s) started before the last switch; restart them to reload the token: ${detail}.`,
            surfaces: restartRequired
        });
    }
    const orphanHubs = surfaceReport.orphanHubs || [];
    if (orphanHubs.length > 0) {
        const detail = orphanHubs
            .map(surface => `PID ${surface.pid || '?'}`)
            .join(', ');
        warnings.push({
            code: 'orphan-hub',
            severity: 'warning',
            blocking: false,
            message: `${orphanHubs.length} orphan agent hub(s) are still listening (${detail}); close them to free resources.`,
            surfaces: orphanHubs
        });
    }
    for (const duplicate of surfaceReport.duplicates) {
        warnings.push({
            code: 'duplicate-surface',
            severity: 'warning',
            blocking: false,
            message: `${duplicate.count} ${duplicate.kind} processes are running; close the duplicates.`,
            duplicate
        });
    }
    for (const permission of permissions) {
        warnings.push({
            code: 'permissions',
            severity: 'warning',
            blocking: false,
            message: `${permission.path} has mode ${permission.mode}; expected 600.`,
            permission
        });
    }
    for (const warning of lastLoadWarnings) {
        warnings.push({ code: 'vault', severity: 'warning', blocking: false, message: warning });
    }

    return {
        ok: warnings.filter(warning => warning.blocking).length === 0,
        healthy: warnings.length === 0,
        activeSession: {
            email: session.email,
            targetEmail: session.targetEmail,
            conflicts: session.conflicts || []
        },
        switchState: {
            appliedAt: state.appliedAt || '',
            targetEmail: state.targetEmail || ''
        },
        surfaces: surfaceReport,
        restartRequired,
        orphanHubs,
        permissions,
        keyring,
        quota,
        warnings
    };
}

function getDiagnostics() {
    const profiles = loadProfiles();
    const warnings = getLastLoadWarnings();
    const session = detectActiveSession({ includeKeyring: true });
    const state = readSwitchState();
    const keyring = getKeyringReport();
    return {
        version: VERSION,
        platform: process.platform,
        node: process.version,
        sqliteAvailable: isDbSupportAvailable(),
        dbPaths: getDbPaths(),
        tokenPaths: getTokenFilePaths(),
        profilePaths: getProfilesFilePaths(),
        activeSession: session,
        stores: session.stores,
        conflicts: session.conflicts,
        switchState: state,
        storeDiff: diffAgainstSwitchState(state),
        keyring,
        keyringPolicy: getKeyringStatus(),
        quota: getQuotaReport(),
        doctor: getDoctorReport(),
        savedProfiles: Object.keys(profiles),
        profileCompleteness: Object.fromEntries(Object.entries(profiles).map(([email, profile]) => {
            const assessment = profile.completeness
                || assessProfileCompleteness(profile, { policy: getKeyringPolicy() });
            return [
                email,
                {
                    complete: Boolean(profile.complete) || assessment.complete,
                    ...assessment,
                    saved_at: profile.saved_at || '',
                    aliases: profile.aliases || [],
                    account_id: profile.account_id || '',
                    fingerprints: Object.keys(profile.fingerprints || {}),
                    dbPaths: Object.keys(profile.db_tokens_by_path || {}),
                    keyring: Boolean(profile.keyring),
                    keyringFingerprint: profile.fingerprints && profile.fingerprints.keyring ? profile.fingerprints.keyring : ''
                }
            ];
        })),
        vaultWarnings: warnings
    };
}

module.exports = {
    DB_AUTH_KEYS,
    FILE_CATEGORIES,
    EMAIL_REGEX,
    VERSION,
    isValidEmail,
    normalizeEmail,
    canonicalEmail,
    tokenFingerprint,
    delay,
    initialize,
    refreshPaths,
    getAllCandidateHomeDirs,
    getGeminiDirs,
    getTokenFilePaths,
    getDbPaths,
    getProfilesFilePaths,
    getSwitchStatePaths,
    isDbSupportAvailable,
    getLastLoadWarnings,
    decodeJwtPayload,
    detectSessions,
    detectActiveSession,
    detectActiveEmail,
    normalizeFileTokens,
    normalizeDbTokens,
    normalizeProfileEntry,
    loadProfiles,
    saveProfiles,
    readCurrentDbTokens,
    readCurrentDbTokensByPath,
    readCurrentFileTokens,
    readDbStores,
    readFileStores,
    patchTokenEmail,
    patchDbIdentity,
    writeFileAtomic,
    writeTokensToDbs,
    writeTokensToFiles,
    captureCurrentState,
    restoreCapturedState,
    verifyRestore,
    readSwitchState,
    writeSwitchState,
    clearSwitchState,
    getStoreSnapshot,
    getStoreMtimeSignature,
    diffAgainstSwitchState,
    classifySurfaceCommand,
    evaluateSurfaces,
    getRunningSurfaces,
    getPermissionWarnings,
    KEYRING_TARGET,
    KEYRING_TEST_TARGET,
    parseKeyringReport,
    parseKeyringCredential,
    readWindowsKeyring,
    readWindowsKeyringCredential,
    writeWindowsKeyringCredential,
    deleteWindowsKeyringCredential,
    getKeyringProvider,
    getKeyringPolicy,
    getKeyringStatus,
    planKeyringRestore,
    deriveKeyringRecord,
    setKeyringProviderForTests,
    setKeyringPolicyForTests,
    assessProfileCompleteness,
    repairProfilesCompleteness,
    normalizeKeyringRecord,
    redactedKeyringRecord,
    getKeyringCredential,
    verifyKeyringRecord,
    getKeyringReport,
    parseQuotaModel,
    parseQuotaPayload,
    parseUsageOutput,
    runUsageCommand,
    runUsageCommandAsync,
    getQuotaReport,
    getQuotaReportAsync,
    getDoctorReport,
    acquireSwitchLock,
    snapshotActiveAccount,
    buildLoginProfile,
    switchToLoginSession,
    refreshSavedProfileToken,
    restoreProfile,
    clearAllSessionTokens,
    getDiagnostics
};
