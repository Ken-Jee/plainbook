(() => {
"use strict";
const publicPosts = new Set(["/api/login", "/api/setup", "/api/passkeys/login/start", "/api/passkeys/login/finish"]);
const invalidSession = () => {
  const error = new Error("That action wasn't completed. Reload this page and try again.");
  error.name = "SessionRequestError";
  return error;
};

globalThis.mhSessionFetch = async (path, options = {}) => {
  const target = new URL(path, location.href);
  if (target.origin !== location.origin) throw invalidSession();
  const method = (options.method || "GET").toUpperCase();
  let request = options;
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && target.pathname.startsWith("/api/") && !publicPosts.has(target.pathname)) {
    const response = await fetch("/api/session", { credentials: "same-origin", cache: "no-store" });
    if (response.status !== 404) {
      if (!response.ok) return response;
      const session = await response.json();
      if (session.csrf_required === true) {
        if (typeof session.csrf_token !== "string" || !session.csrf_token) throw invalidSession();
        const headers = new Headers(options.headers || {});
        headers.set("X-CSRF-Token", session.csrf_token);
        request = { ...options, headers };
      } else if (session.csrf_required !== false) {
        throw invalidSession();
      }
    }
  }
  return fetch(path, request);
};
})();
