import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";

const require = createRequire(import.meta.url);
const S = require("../../moneyhub_oss/static/seal.js");
const V = JSON.parse(readFileSync(new URL("../data/sealed-vectors.json", import.meta.url)));
const subtle = globalThis.crypto.subtle;
const curve = { name: "ECDH", namedCurve: "P-256" };

async function helperKey() {
  const der = Buffer.from(V.private_pem.replace(/-----[A-Z ]+-----|\s/g, ""), "base64");
  return subtle.importKey("pkcs8", der, curve, false, ["deriveBits"]);
}

// The helper's side, written from the format alone: ECDH, HKDF-SHA256 salted with both keys, AES-256-GCM.
async function open(sealed) {
  const epk = S.unb64(sealed.epk), mine = S.unb64(V.public_key);
  const peer = await subtle.importKey("raw", epk, curve, false, []);
  const shared = await subtle.deriveBits({ name: "ECDH", public: peer }, await helperKey(), 256);
  const ikm = await subtle.importKey("raw", shared, "HKDF", false, ["deriveKey"]);
  const salt = new Uint8Array([...epk, ...mine]);
  const key = await subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt, info: new TextEncoder().encode("plainbook setup v1") },
    ikm, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
  const plain = await subtle.decrypt({ name: "AES-GCM", iv: S.unb64(sealed.iv) }, key, S.unb64(sealed.ct));
  return JSON.parse(new TextDecoder().decode(plain));
}

test("a sealed blob has the shape the server checks", async () => {
  const sealed = await S.seal(V.public_key, { source: "simplefin", setup_token: "synthetic" });
  assert.deepEqual(Object.keys(sealed), ["v", "epk", "iv", "ct"]);
  assert.equal(sealed.v, 1);
  assert.equal(S.unb64(sealed.epk).length, 65);
  assert.equal(S.unb64(sealed.iv).length, 12);
  assert.match(sealed.ct, /^[A-Za-z0-9_-]+$/);
  assert.deepEqual(await open(sealed), { source: "simplefin", setup_token: "synthetic" });
});

test("each seal uses a fresh key and nonce", async () => {
  const [a, b] = await Promise.all([1, 2].map(() => S.seal(V.public_key, { source: "plaid", secret: "same" })));
  assert.notEqual(a.epk, b.epk);
  assert.notEqual(a.iv, b.iv);
  assert.notEqual(a.ct, b.ct);
});

test("blobs sealed by the browser code and by Python open with the helper key", async () => {
  assert.deepEqual(V.cases.map((c) => c.by).sort(), ["browser", "browser", "python"]);
  for (const c of V.cases) assert.deepEqual(await open(c.sealed), c.plain, c.by);
});

test("a changed byte is refused", async () => {
  const sealed = await S.seal(V.public_key, { source: "plaid", secret: "s" });
  const ct = S.unb64(sealed.ct);
  ct[0] ^= 1;
  await assert.rejects(open({ ...sealed, ct: S.b64(ct) }));
});

test("sealing needs a secure context", () => {
  const was = globalThis.isSecureContext;
  try {
    globalThis.isSecureContext = false;
    assert.equal(S.available(), false);
    globalThis.isSecureContext = true;
    assert.equal(S.available(), true);
  } finally {
    globalThis.isSecureContext = was;
  }
});
