(function (root, factory) {
  "use strict";
  const M = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = M;
  if (root) root.MHSeal = M;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";
  // Seals bank keys to the sync helper's public key (ECDH P-256, HKDF-SHA256, AES-256-GCM), so the web
  // server only relays them. The helper opens them in rust/crates/platform/src/setup.rs.
  const INFO = new TextEncoder().encode("plainbook setup v1");
  const b64 = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const unb64 = (text) => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const available = () => globalThis.isSecureContext !== false && !!(globalThis.crypto && globalThis.crypto.subtle);

  async function seal(publicKey, value) {
    const subtle = globalThis.crypto.subtle, curve = { name: "ECDH", namedCurve: "P-256" };
    const them = unb64(publicKey);
    const peer = await subtle.importKey("raw", them, curve, false, []);
    const mine = await subtle.generateKey(curve, false, ["deriveBits"]);
    const epk = new Uint8Array(await subtle.exportKey("raw", mine.publicKey));
    const shared = await subtle.deriveBits({ name: "ECDH", public: peer }, mine.privateKey, 256);
    const salt = new Uint8Array(epk.length + them.length);
    salt.set(epk); salt.set(them, epk.length);
    const ikm = await subtle.importKey("raw", shared, "HKDF", false, ["deriveKey"]);
    const key = await subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt, info: INFO }, ikm, { name: "AES-GCM", length: 256 }, false, ["encrypt"]);
    const iv = globalThis.crypto.getRandomValues(new Uint8Array(12));
    const ct = await subtle.encrypt({ name: "AES-GCM", iv }, key, new TextEncoder().encode(JSON.stringify(value)));
    return { v: 1, epk: b64(epk), iv: b64(iv), ct: b64(ct) };
  }

  return { seal, available, b64, unb64, version: 1 };
});
