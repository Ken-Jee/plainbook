(() => {
  const P256DH = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4";
  const AUTH = "BTBZMqHH6r4Tts7J_aSIgg";
  let sub = null;
  let perm = "default";
  const make = (endpoint, key) => ({
    endpoint, expirationTime: null, options: { userVisibleOnly: true, applicationServerKey: key },
    toJSON() { return { endpoint, expirationTime: null, keys: { p256dh: P256DH, auth: AUTH } }; },
    async unsubscribe() { sub = null; return true; },
  });
  const pm = {
    async getSubscription() { return sub; },
    async subscribe(opts) {
      window.__pushOpts = { userVisibleOnly: opts.userVisibleOnly, key: Array.from(new Uint8Array(opts.applicationServerKey)) };
      sub = make("https://web.push.apple.com/QGsynthetic-" + Math.random().toString(36).slice(2, 10), opts.applicationServerKey.buffer || opts.applicationServerKey);
      return sub;
    },
    async permissionState() { return perm; },
  };
  if (!("PushManager" in window)) window.PushManager = function PushManager() {};
  if (!("Notification" in window)) window.Notification = function Notification() {};
  Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", { get() { return pm; }, configurable: true });
  Object.defineProperty(Notification, "permission", { get() { return perm; }, configurable: true });
  Notification.requestPermission = async () => { window.__askedPermission = (window.__askedPermission || 0) + 1; perm = "granted"; return perm; };
})();
