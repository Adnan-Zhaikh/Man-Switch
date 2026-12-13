/*
 * Man Switch vault: end-to-end encryption for Journal entries and photos.
 *
 * Everything here runs in the browser. The server only ever receives ciphertext and
 * never sees the passphrase, the recovery key or the data key.
 *
 * Key hierarchy
 *   data key (DEK)  random AES-256-GCM key, generated once per account. Encrypts every
 *                   journal note and photo.
 *   passphrase key  PBKDF2-SHA256(passphrase, salt, iterations) -> AES-GCM key that wraps the DEK.
 *   recovery key    32 random bytes shown once to the user. Wraps the same DEK, so a
 *                   forgotten passphrase is recoverable. Lose both and the data is gone.
 *
 * Changing the passphrase only re-wraps the DEK; no entry has to be re-encrypted.
 *
 * Formats
 *   text      "v1.<iv>.<ciphertext+tag>"   (base64url, 96-bit random IV per message)
 *   photo     "MSE1" + 12-byte IV + ciphertext+tag  (binary)
 *   additional authenticated data separates notes, photos and key wraps, so a blob made for
 *   one purpose can't be passed off as another.
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory(globalThis);
  else root.MSVault = factory(root);
})(typeof self !== "undefined" ? self : this, function (g) {
  "use strict";

  const subtle = g.crypto.subtle;
  const VERSION = "v1";
  const KDF_ITERATIONS = 600000;
  const SALT_BYTES = 16;
  const IV_BYTES = 12;
  const TAG_BYTES = 16;
  const MIN_PASSPHRASE_LENGTH = 12;
  const SESSION_TTL_MS = 12 * 60 * 60 * 1000; // unlocked for this login only
  const REMEMBER_TTL_MS = 90 * 24 * 60 * 60 * 1000; // "keep unlocked on this device"
  const IMAGE_MAGIC = [0x4d, 0x53, 0x45, 0x31]; // "MSE1"
  const AAD = {
    note: "man-switch:v1:note",
    image: "man-switch:v1:image",
    wrapPassphrase: "man-switch:v1:wrap:passphrase",
    wrapRecovery: "man-switch:v1:wrap:recovery",
  };

  class VaultError extends Error {
    constructor(code, message) {
      super(message || code);
      this.name = "VaultError";
      this.code = code;
    }
  }

  const utf8 = (s) => new TextEncoder().encode(s);
  const unutf8 = (b) => new TextDecoder("utf-8", { fatal: true }).decode(b);

  function randomBytes(n) {
    const out = new Uint8Array(n);
    g.crypto.getRandomValues(out);
    return out;
  }

  // ---- encodings ----------------------------------------------------------

  function b64uEncode(bytes) {
    let s = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return g.btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function b64uDecode(str) {
    if (typeof str !== "string" || !/^[A-Za-z0-9_-]*$/.test(str)) throw new VaultError("bad-format");
    let bin;
    try {
      bin = g.atob(str.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (str.length % 4)) % 4));
    } catch (e) {
      throw new VaultError("bad-format");
    }
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  // Crockford base32: no I, L, O or U, so a hand-copied recovery key is hard to misread.
  const B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

  function base32Encode(bytes) {
    let value = 0, bits = 0, out = "";
    for (const b of bytes) {
      value = (value << 8) | b;
      bits += 8;
      while (bits >= 5) {
        out += B32[(value >>> (bits - 5)) & 31];
        bits -= 5;
      }
      value &= (1 << bits) - 1;
    }
    if (bits > 0) out += B32[(value << (5 - bits)) & 31];
    return out;
  }

  function base32Decode(str) {
    let value = 0, bits = 0;
    const out = [];
    for (const ch of str) {
      const idx = B32.indexOf(ch);
      if (idx < 0) throw new VaultError("bad-recovery-key");
      value = (value << 5) | idx;
      bits += 5;
      if (bits >= 8) {
        out.push((value >>> (bits - 8)) & 255);
        bits -= 8;
        value &= (1 << bits) - 1;
      }
    }
    return Uint8Array.from(out);
  }

  function formatRecoveryKey(bytes) {
    return base32Encode(bytes).match(/.{1,4}/g).join("-");
  }

  function parseRecoveryKey(text) {
    const cleaned = String(text || "")
      .toUpperCase()
      .replace(/[^0-9A-Z]/g, "")
      .replace(/O/g, "0")
      .replace(/[IL]/g, "1");
    if (cleaned.length !== 52) throw new VaultError("bad-recovery-key", "A recovery key has 52 letters and numbers.");
    const bytes = base32Decode(cleaned);
    if (bytes.length !== 32) throw new VaultError("bad-recovery-key");
    return bytes;
  }

  // ---- passphrase rules ---------------------------------------------------

  function normalizePassphrase(p) {
    // NFKC so the same passphrase typed on a different keyboard or OS derives the same key.
    return String(p == null ? "" : p).normalize("NFKC");
  }

  function checkPassphrase(p) {
    const n = [...normalizePassphrase(p)].length;
    if (n < MIN_PASSPHRASE_LENGTH) return `Use at least ${MIN_PASSPHRASE_LENGTH} characters. A few random words works well.`;
    if (new Set([...normalizePassphrase(p)]).size < 5) return "That passphrase is too repetitive.";
    return null;
  }

  // ---- key derivation and wrapping ---------------------------------------

  async function kekFromPassphrase(passphrase, salt, iterations) {
    const base = await subtle.importKey("raw", utf8(normalizePassphrase(passphrase)), "PBKDF2", false, ["deriveKey"]);
    return subtle.deriveKey(
      { name: "PBKDF2", hash: "SHA-256", salt, iterations },
      base,
      { name: "AES-GCM", length: 256 },
      false,
      ["wrapKey", "unwrapKey"]
    );
  }

  function kekFromRecovery(bytes) {
    return subtle.importKey("raw", bytes, { name: "AES-GCM" }, false, ["wrapKey", "unwrapKey"]);
  }

  async function wrapDek(dek, kek, aad) {
    const iv = randomBytes(IV_BYTES);
    const ct = new Uint8Array(await subtle.wrapKey("raw", dek, kek, { name: "AES-GCM", iv, additionalData: utf8(aad) }));
    return `${VERSION}.${b64uEncode(iv)}.${b64uEncode(ct)}`;
  }

  async function unwrapDek(wrapped, kek, aad, extractable) {
    const parts = String(wrapped).split(".");
    if (parts.length !== 3 || parts[0] !== VERSION) throw new VaultError("bad-format");
    return subtle.unwrapKey(
      "raw",
      b64uDecode(parts[2]),
      kek,
      { name: "AES-GCM", iv: b64uDecode(parts[1]), additionalData: utf8(aad) },
      { name: "AES-GCM", length: 256 },
      extractable,
      ["encrypt", "decrypt"]
    );
  }

  // ---- vault lifecycle ----------------------------------------------------

  /** Make a brand-new vault. Returns the record to upload, the recovery key to show once,
   *  and a non-extractable session key. */
  async function createVault(passphrase, opts) {
    const iterations = (opts && opts.iterations) || KDF_ITERATIONS;
    const dek = await subtle.generateKey({ name: "AES-GCM", length: 256 }, true, ["encrypt", "decrypt"]);
    const salt = randomBytes(SALT_BYTES);
    const kek = await kekFromPassphrase(passphrase, salt, iterations);
    const wrapped = await wrapDek(dek, kek, AAD.wrapPassphrase);
    const recovery = await rewrapRecovery(dek);
    // Unwrapping what we just wrapped proves the passphrase key works before anything is uploaded.
    const key = await unwrapDek(wrapped, kek, AAD.wrapPassphrase, false);
    return {
      vault: {
        kdf_salt: b64uEncode(salt),
        kdf_iterations: iterations,
        wrapped_key: wrapped,
        recovery_wrapped_key: recovery.recovery_wrapped_key,
      },
      recoveryKey: recovery.recoveryKey,
      key,
    };
  }

  async function openWith(vault, secret, extractable) {
    if (secret && secret.passphrase != null) {
      const kek = await kekFromPassphrase(secret.passphrase, b64uDecode(vault.kdf_salt), vault.kdf_iterations);
      try {
        return await unwrapDek(vault.wrapped_key, kek, AAD.wrapPassphrase, extractable);
      } catch (e) {
        if (e instanceof VaultError) throw e;
        throw new VaultError("bad-passphrase", "That passphrase isn't right.");
      }
    }
    if (secret && secret.recoveryKey != null) {
      const kek = await kekFromRecovery(parseRecoveryKey(secret.recoveryKey));
      try {
        return await unwrapDek(vault.recovery_wrapped_key, kek, AAD.wrapRecovery, extractable);
      } catch (e) {
        if (e instanceof VaultError) throw e;
        throw new VaultError("bad-recovery-key", "That recovery key isn't right.");
      }
    }
    throw new VaultError("bad-format");
  }

  const unlockWithPassphrase = (vault, passphrase) => openWith(vault, { passphrase }, false);
  const unlockWithRecoveryKey = (vault, recoveryKey) => openWith(vault, { recoveryKey }, false);
  /** Extractable data key, only for re-wrapping. Never store or keep this one around. */
  const openForRewrap = (vault, secret) => openWith(vault, secret, true);

  async function rewrapPassphrase(dek, newPassphrase, opts) {
    const iterations = (opts && opts.iterations) || KDF_ITERATIONS;
    const salt = randomBytes(SALT_BYTES);
    const kek = await kekFromPassphrase(newPassphrase, salt, iterations);
    return {
      kdf_salt: b64uEncode(salt),
      kdf_iterations: iterations,
      wrapped_key: await wrapDek(dek, kek, AAD.wrapPassphrase),
    };
  }

  async function rewrapRecovery(dek) {
    const bytes = randomBytes(32);
    const kek = await kekFromRecovery(bytes);
    return {
      recoveryKey: formatRecoveryKey(bytes),
      recovery_wrapped_key: await wrapDek(dek, kek, AAD.wrapRecovery),
    };
  }

  // ---- entries ------------------------------------------------------------

  async function encryptText(key, text) {
    const iv = randomBytes(IV_BYTES);
    const ct = new Uint8Array(
      await subtle.encrypt({ name: "AES-GCM", iv, additionalData: utf8(AAD.note) }, key, utf8(String(text)))
    );
    return `${VERSION}.${b64uEncode(iv)}.${b64uEncode(ct)}`;
  }

  async function decryptText(key, envelope) {
    const parts = String(envelope).split(".");
    if (parts.length !== 3 || parts[0] !== VERSION) throw new VaultError("bad-format");
    const iv = b64uDecode(parts[1]);
    const ct = b64uDecode(parts[2]);
    if (iv.length !== IV_BYTES || ct.length < TAG_BYTES) throw new VaultError("bad-format");
    try {
      return unutf8(new Uint8Array(await subtle.decrypt({ name: "AES-GCM", iv, additionalData: utf8(AAD.note) }, key, ct)));
    } catch (e) {
      throw new VaultError("decrypt-failed", "This entry can't be decrypted with the current key.");
    }
  }

  async function encryptBytes(key, bytes) {
    const iv = randomBytes(IV_BYTES);
    const ct = new Uint8Array(
      await subtle.encrypt({ name: "AES-GCM", iv, additionalData: utf8(AAD.image) }, key, bytes)
    );
    const out = new Uint8Array(IMAGE_MAGIC.length + IV_BYTES + ct.length);
    out.set(IMAGE_MAGIC, 0);
    out.set(iv, IMAGE_MAGIC.length);
    out.set(ct, IMAGE_MAGIC.length + IV_BYTES);
    return out;
  }

  async function decryptBytes(key, blob) {
    const data = blob instanceof Uint8Array ? blob : new Uint8Array(blob);
    const head = IMAGE_MAGIC.length + IV_BYTES;
    if (data.length < head + TAG_BYTES || IMAGE_MAGIC.some((b, i) => data[i] !== b)) throw new VaultError("bad-format");
    try {
      return new Uint8Array(
        await subtle.decrypt(
          { name: "AES-GCM", iv: data.subarray(IMAGE_MAGIC.length, head), additionalData: utf8(AAD.image) },
          key,
          data.subarray(head)
        )
      );
    } catch (e) {
      throw new VaultError("decrypt-failed", "This photo can't be decrypted with the current key.");
    }
  }

  function sniffImageType(b) {
    if (b.length > 3 && b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) return "image/jpeg";
    if (b.length > 8 && b[0] === 0x89 && b[1] === 0x50 && b[2] === 0x4e && b[3] === 0x47 && b[4] === 0x0d && b[5] === 0x0a && b[6] === 0x1a && b[7] === 0x0a) return "image/png";
    if (b.length > 12 && b[0] === 0x52 && b[1] === 0x49 && b[2] === 0x46 && b[3] === 0x46 && b[8] === 0x57 && b[9] === 0x45 && b[10] === 0x42 && b[11] === 0x50) return "image/webp";
    return null;
  }

  // ---- keeping the unlocked key between page loads ------------------------
  // The data key is stored as a non-extractable CryptoKey in IndexedDB: scripts on this site
  // can use it but nothing can read its bytes. Unless the user chose to keep this device unlocked
  // (the default, 90 days), it is deleted on logout. Lock always deletes it. Without IndexedDB the key
  // lives in memory only.

  const memory = { rec: null };

  function idb() {
    return new Promise((resolve, reject) => {
      if (!g.indexedDB) return reject(new Error("IndexedDB unavailable"));
      const req = g.indexedDB.open("man-switch-vault", 1);
      req.onupgradeneeded = () => req.result.createObjectStore("keys");
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function withStore(mode, fn) {
    const db = await idb();
    try {
      return await new Promise((resolve, reject) => {
        const tx = db.transaction("keys", mode);
        let result;
        const req = fn(tx.objectStore("keys"));
        req.onsuccess = () => { result = req.result; };
        tx.oncomplete = () => resolve(result);
        tx.onerror = tx.onabort = () => reject(tx.error);
      });
    } finally {
      db.close();
    }
  }

  const keystore = {
    async save(userId, key, opts) {
      const remember = !!(opts && opts.remember);
      const ttl = (opts && opts.ttlMs) || (remember ? REMEMBER_TTL_MS : SESSION_TTL_MS);
      const rec = { userId, key, remember, expires: Date.now() + ttl };
      memory.rec = rec;
      try { await withStore("readwrite", (s) => s.put(rec, "dek")); } catch (e) { /* memory only */ }
    },
    async load(userId) {
      let rec = memory.rec;
      if (!rec) {
        try { rec = await withStore("readonly", (s) => s.get("dek")); } catch (e) { rec = null; }
      }
      if (rec && rec.userId === userId && rec.expires > Date.now() && rec.key) {
        memory.rec = rec;
        return rec.key;
      }
      if (rec) await keystore.clear();
      return null;
    },
    /** Logout or an expired login: forget the key unless this device was set to stay unlocked. */
    async endSession() {
      let rec = memory.rec;
      if (!rec) {
        try { rec = await withStore("readonly", (s) => s.get("dek")); } catch (e) { rec = null; }
      }
      if (rec && rec.remember) return;
      await keystore.clear();
    },
    async clear() {
      memory.rec = null;
      try { await withStore("readwrite", (s) => s.delete("dek")); } catch (e) { /* nothing stored */ }
    },
  };

  return {
    VaultError,
    KDF_ITERATIONS,
    MIN_PASSPHRASE_LENGTH,
    checkPassphrase,
    createVault,
    unlockWithPassphrase,
    unlockWithRecoveryKey,
    openForRewrap,
    rewrapPassphrase,
    rewrapRecovery,
    encryptText,
    decryptText,
    encryptBytes,
    decryptBytes,
    sniffImageType,
    formatRecoveryKey,
    parseRecoveryKey,
    b64uEncode,
    b64uDecode,
    keystore,
  };
});
