// Run with: node --test tests/vault.test.js   (also run by tests/test_vault_js.py)
const test = require("node:test");
const assert = require("node:assert/strict");
const V = require("../static/vault.js");

const FAST = { iterations: 1000 }; // the real default is 600000; tests don't need to wait for it
const PASS = "correct horse battery staple";

const png = () => Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4, 5, 6, 7, 8]);

test("text round trip, including emoji and multi-line", async () => {
  const { key } = await V.createVault(PASS, FAST);
  for (const text of ["hello", "line one\nline two", "naïve café 日本語 🔒", "x".repeat(2000)]) {
    const env = await V.encryptText(key, text);
    assert.match(env, /^v1\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{22,}$/);
    assert.equal(await V.decryptText(key, env), text);
  }
});

test("ciphertext never contains the plaintext and differs every time", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const a = await V.encryptText(key, "my secret diary entry");
  const b = await V.encryptText(key, "my secret diary entry");
  assert.notEqual(a, b);
  assert.ok(!a.includes("secret"));
});

test("the largest allowed note fits the server's envelope limit", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const worst = "𝔘".repeat(2000); // 4 bytes per character in UTF-8
  const env = await V.encryptText(key, worst);
  assert.ok(env.length < 16000, `envelope was ${env.length} characters`);
  assert.equal(await V.decryptText(key, env), worst);
});

test("tampering is detected", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const env = await V.encryptText(key, "do not change me");
  const [v, iv, ct] = env.split(".");
  const flipped = ct[0] === "A" ? "B" + ct.slice(1) : "A" + ct.slice(1);
  await assert.rejects(V.decryptText(key, `${v}.${iv}.${flipped}`), { code: "decrypt-failed" });
  await assert.rejects(V.decryptText(key, "plain text, not an envelope"), { code: "bad-format" });
  await assert.rejects(V.decryptText(key, `v2.${iv}.${ct}`), { code: "bad-format" });
});

test("a different account's key can't decrypt", async () => {
  const a = await V.createVault(PASS, FAST);
  const b = await V.createVault(PASS, FAST);
  const env = await V.encryptText(a.key, "mine");
  await assert.rejects(V.decryptText(b.key, env), { code: "decrypt-failed" });
});

test("a note ciphertext can't be passed off as a photo, or the reverse", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const env = await V.encryptText(key, "text");
  const [, ivB64, ctB64] = env.split(".");
  const fake = new Uint8Array([0x4d, 0x53, 0x45, 0x31, ...V.b64uDecode(ivB64), ...V.b64uDecode(ctB64)]);
  await assert.rejects(V.decryptBytes(key, fake), { code: "decrypt-failed" });

  const blob = await V.encryptBytes(key, png());
  const iv = V.b64uEncode(blob.subarray(4, 16));
  const ct = V.b64uEncode(blob.subarray(16));
  await assert.rejects(V.decryptText(key, `v1.${iv}.${ct}`), { code: "decrypt-failed" });
});

test("photo round trip, and the blob carries the MSE1 header the server checks for", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const original = png();
  const blob = await V.encryptBytes(key, original);
  assert.deepEqual([...blob.subarray(0, 4)], [0x4d, 0x53, 0x45, 0x31]);
  assert.equal(blob.length, 4 + 12 + original.length + 16);
  assert.equal(V.sniffImageType(blob), null, "ciphertext must not look like an image");
  const back = await V.decryptBytes(key, blob);
  assert.deepEqual([...back], [...original]);
  assert.equal(V.sniffImageType(back), "image/png");
});

test("large photos (5 MB) work", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const big = new Uint8Array(5 * 1024 * 1024);
  for (let i = 0; i < big.length; i += 65536) crypto.getRandomValues(big.subarray(i, Math.min(i + 65536, big.length)));
  const blob = await V.encryptBytes(key, big);
  assert.equal(blob.length, big.length + 32);
  const back = await V.decryptBytes(key, blob);
  assert.equal(Buffer.compare(Buffer.from(back), Buffer.from(big)), 0);
});

test("truncated or corrupted photo blobs are rejected", async () => {
  const { key } = await V.createVault(PASS, FAST);
  const blob = await V.encryptBytes(key, png());
  await assert.rejects(V.decryptBytes(key, blob.subarray(0, 20)), { code: "bad-format" });
  const bad = blob.slice();
  bad[bad.length - 1] ^= 1;
  await assert.rejects(V.decryptBytes(key, bad), { code: "decrypt-failed" });
  await assert.rejects(V.decryptBytes(key, png()), { code: "bad-format" });
});

test("unlock with the passphrase gives a key that opens existing entries", async () => {
  const made = await V.createVault(PASS, FAST);
  const env = await V.encryptText(made.key, "written before the page reloaded");
  const later = await V.unlockWithPassphrase(made.vault, PASS);
  assert.equal(await V.decryptText(later, env), "written before the page reloaded");
});

test("wrong passphrase is refused with a clear error", async () => {
  const { vault } = await V.createVault(PASS, FAST);
  await assert.rejects(V.unlockWithPassphrase(vault, PASS + "!"), { code: "bad-passphrase" });
  await assert.rejects(V.unlockWithPassphrase(vault, ""), { code: "bad-passphrase" });
});

test("passphrase is normalised so another keyboard or OS derives the same key", async () => {
  const composed = "caf\u00e9 au lait 123";
  const decomposed = "cafe\u0301 au lait 123";
  const { vault, key } = await V.createVault(composed, FAST);
  const env = await V.encryptText(key, "x");
  const again = await V.unlockWithPassphrase(vault, decomposed);
  assert.equal(await V.decryptText(again, env), "x");
});

test("session keys are not extractable", async () => {
  const made = await V.createVault(PASS, FAST);
  assert.equal(made.key.extractable, false);
  const unlocked = await V.unlockWithPassphrase(made.vault, PASS);
  assert.equal(unlocked.extractable, false);
  await assert.rejects(crypto.subtle.exportKey("raw", unlocked));
});

test("recovery key unlocks the same data", async () => {
  const made = await V.createVault(PASS, FAST);
  const env = await V.encryptText(made.key, "recoverable");
  assert.match(made.recoveryKey, /^([0-9A-HJKMNP-TV-Z]{4}-){12}[0-9A-HJKMNP-TV-Z]{4}$/);
  const key = await V.unlockWithRecoveryKey(made.vault, made.recoveryKey);
  assert.equal(await V.decryptText(key, env), "recoverable");
});

test("recovery key tolerates case, spacing and look-alike letters", async () => {
  const made = await V.createVault(PASS, FAST);
  const env = await V.encryptText(made.key, "ok");
  const sloppy = made.recoveryKey.toLowerCase().replace(/-/g, " ").replace(/0/g, "o").replace(/1/g, "l");
  const key = await V.unlockWithRecoveryKey(made.vault, sloppy);
  assert.equal(await V.decryptText(key, env), "ok");
});

test("wrong or malformed recovery keys are refused", async () => {
  const a = await V.createVault(PASS, FAST);
  const b = await V.createVault(PASS, FAST);
  await assert.rejects(V.unlockWithRecoveryKey(a.vault, b.recoveryKey), { code: "bad-recovery-key" });
  await assert.rejects(V.unlockWithRecoveryKey(a.vault, "TOO-SHORT"), { code: "bad-recovery-key" });
  await assert.rejects(V.unlockWithRecoveryKey(a.vault, ""), { code: "bad-recovery-key" });
});

test("the passphrase wrap can't be opened with the recovery key path or vice versa", async () => {
  const made = await V.createVault(PASS, FAST);
  const swapped = { ...made.vault, wrapped_key: made.vault.recovery_wrapped_key };
  await assert.rejects(V.unlockWithPassphrase(swapped, PASS), { code: "bad-passphrase" });
});

test("changing the passphrase keeps old entries readable and retires the old passphrase", async () => {
  const made = await V.createVault(PASS, FAST);
  const env = await V.encryptText(made.key, "survives a passphrase change");
  const dek = await V.openForRewrap(made.vault, { passphrase: PASS });
  const next = await V.rewrapPassphrase(dek, "a brand new passphrase", FAST);
  const vault2 = { ...made.vault, ...next };
  assert.notEqual(vault2.kdf_salt, made.vault.kdf_salt);
  const key = await V.unlockWithPassphrase(vault2, "a brand new passphrase");
  assert.equal(await V.decryptText(key, env), "survives a passphrase change");
  await assert.rejects(V.unlockWithPassphrase(vault2, PASS), { code: "bad-passphrase" });
});

test("forgot the passphrase: recovery key sets a new one", async () => {
  const made = await V.createVault(PASS, FAST);
  const env = await V.encryptText(made.key, "still here");
  const dek = await V.openForRewrap(made.vault, { recoveryKey: made.recoveryKey });
  const next = await V.rewrapPassphrase(dek, "my replacement passphrase", FAST);
  const key = await V.unlockWithPassphrase({ ...made.vault, ...next }, "my replacement passphrase");
  assert.equal(await V.decryptText(key, env), "still here");
});

test("a new recovery key replaces the old one", async () => {
  const made = await V.createVault(PASS, FAST);
  const env = await V.encryptText(made.key, "data");
  const dek = await V.openForRewrap(made.vault, { passphrase: PASS });
  const fresh = await V.rewrapRecovery(dek);
  const vault2 = { ...made.vault, recovery_wrapped_key: fresh.recovery_wrapped_key };
  assert.notEqual(fresh.recoveryKey, made.recoveryKey);
  const key = await V.unlockWithRecoveryKey(vault2, fresh.recoveryKey);
  assert.equal(await V.decryptText(key, env), "data");
  await assert.rejects(V.unlockWithRecoveryKey(vault2, made.recoveryKey), { code: "bad-recovery-key" });
});

test("the uploaded vault record has exactly the shapes the server validates", async () => {
  const { vault } = await V.createVault(PASS, FAST);
  assert.deepEqual(Object.keys(vault).sort(), ["kdf_iterations", "kdf_salt", "recovery_wrapped_key", "wrapped_key"]);
  assert.match(vault.kdf_salt, /^[A-Za-z0-9_-]{22}$/);
  assert.match(vault.wrapped_key, /^v1\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{64}$/);
  assert.match(vault.recovery_wrapped_key, /^v1\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{64}$/);
  assert.equal(vault.kdf_iterations, 1000);
});

test("the vault record never contains the passphrase, recovery key or raw data key", async () => {
  const made = await V.createVault("distinct-passphrase-marker", FAST);
  const blob = JSON.stringify(made.vault);
  assert.ok(!blob.includes("distinct-passphrase-marker"));
  assert.ok(!blob.includes(made.recoveryKey.replace(/-/g, "")));
});

test("default key derivation is 600,000 PBKDF2 iterations", async () => {
  assert.equal(V.KDF_ITERATIONS, 600000);
  const { vault, key } = await V.createVault(PASS);
  assert.equal(vault.kdf_iterations, 600000);
  const env = await V.encryptText(key, "slow but fine");
  const again = await V.unlockWithPassphrase(vault, PASS);
  assert.equal(await V.decryptText(again, env), "slow but fine");
});

test("passphrase rules", () => {
  assert.ok(V.checkPassphrase("short"));
  assert.ok(V.checkPassphrase("aaaaaaaaaaaaaaaa"));
  assert.ok(V.checkPassphrase("12345678901") /* 11 chars */);
  assert.equal(V.checkPassphrase("tree lamp river cloud"), null);
  assert.equal(V.checkPassphrase("日本語のパスフレーズです長い"), null);
});

test("base64url helpers round trip, including odd lengths and large inputs", () => {
  for (const n of [0, 1, 2, 3, 4, 15, 16, 17, 100000]) {
    const bytes = new Uint8Array(n);
    for (let i = 0; i < n; i += 65536) crypto.getRandomValues(bytes.subarray(i, Math.min(i + 65536, n)));
    assert.deepEqual([...V.b64uDecode(V.b64uEncode(bytes))], [...bytes]);
  }
  assert.throws(() => V.b64uDecode("not valid!"), { code: "bad-format" });
  assert.throws(() => V.b64uDecode("a"), { code: "bad-format" });
});

test("key store keeps the key in memory when IndexedDB isn't there, and honours expiry and user", async () => {
  const { key } = await V.createVault(PASS, FAST);
  await V.keystore.clear();
  assert.equal(await V.keystore.load(7), null);
  await V.keystore.save(7, key);
  assert.equal(await V.keystore.load(7), key);
  assert.equal(await V.keystore.load(8), null, "another user must not get this key");
  assert.equal(await V.keystore.load(7), null, "and the mismatch clears it");
  await V.keystore.save(7, key, { ttlMs: -1 });
  assert.equal(await V.keystore.load(7), null, "expired keys are dropped");
  await V.keystore.save(7, key);
  await V.keystore.clear();
  assert.equal(await V.keystore.load(7), null);
});

test("logout forgets a session-only key but keeps a remembered one; Lock always wipes", async () => {
  const { key } = await V.createVault(PASS, FAST);
  await V.keystore.save(7, key, { remember: false });
  await V.keystore.endSession();
  assert.equal(await V.keystore.load(7), null);
  await V.keystore.save(7, key, { remember: true });
  await V.keystore.endSession();
  assert.equal(await V.keystore.load(7), key, "remembered devices stay unlocked across logout");
  await V.keystore.clear();
  assert.equal(await V.keystore.load(7), null, "Lock wipes it regardless");
});
