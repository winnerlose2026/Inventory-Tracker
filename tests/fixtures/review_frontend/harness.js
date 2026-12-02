// Loads static/app.js into a node vm with a permissive fake DOM, runs one
// scenario (a JS file that defines `async function scenario(ctx, h)`), and
// prints its JSON result. Used by tests/test_review_frontend_ui.py.
//
//   TZ=America/New_York node harness.js <app.js> <scenario.js> [fixedNowISO]
const fs = require('fs');
const vm = require('vm');

function deep(name) {
  const fn = function () { return deep(name + '()'); };
  return new Proxy(fn, {
    get(t, k) {
      if (k === Symbol.toPrimitive) return () => '';
      if (k === 'then') return undefined;
      if (k === Symbol.iterator) return function* () {};
      if (k === 'length') return 0;
      return deep(name + '.' + String(k));
    },
    set() { return true; },
    apply() { return deep(name + '()'); },
    construct() { return deep('new ' + name); },
  });
}

function makeDate(fixedNow) {
  if (!fixedNow) return Date;
  const fixed = new Date(fixedNow).getTime();
  class FixedDate extends Date {
    constructor(...a) { if (a.length === 0) super(fixed); else super(...a); }
    static now() { return fixed; }
  }
  return FixedDate;
}

function load(appPath, fixedNow) {
  const timers = [];
  const ctx = {
    console, Promise, Math, JSON, Number, String, Array, Object, Set, Map, RegExp, Error,
    URLSearchParams, Date: makeDate(fixedNow),
    setTimeout: (f) => { timers.push(f); return timers.length; }, clearTimeout: () => {},
    setInterval: () => 0, clearInterval: () => {},
    requestAnimationFrame: (f) => { timers.push(f); return timers.length; },
    fetch: () => new Promise(() => {}),
    document: deep('document'), localStorage: deep('localStorage'), location: deep('location'),
    navigator: deep('navigator'), CSS: { escape: s => s }, confirm: () => true,
    prompt: () => null, alert: () => {}, DOMParser: deep('DOMParser'),
    matchMedia: deep('matchMedia'), MutationObserver: deep('MutationObserver'),
    ResizeObserver: deep('ResizeObserver'),
    addEventListener: () => {}, removeEventListener: () => {},
  };
  ctx.window = ctx; ctx.globalThis = ctx; ctx.self = ctx;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(appPath, 'utf8'), ctx, { filename: 'app.js' });
  timers.length = 0;          // drop boot-time timers
  ctx.__timers = timers;
  return ctx;
}

// A promise you resolve from outside: api() stubs answer out of order.
function deferred() {
  let resolve, reject;
  const p = new Promise((a, b) => { resolve = a; reject = b; });
  return { p, resolve, reject };
}
const tick = () => new Promise(r => setImmediate(r));

(async () => {
  const [appPath, scenarioPath, fixedNow] = process.argv.slice(2);
  const ctx = load(appPath, fixedNow);
  const run = s => vm.runInContext(s, ctx);
  const src = fs.readFileSync(scenarioPath, 'utf8');
  const scenario = new Function('return (' + src + ')')();
  let out;
  try {
    out = await scenario(ctx, { run, deferred, tick, deep });
  } catch (e) {
    out = { error: String(e && e.stack || e) };
  }
  process.stdout.write(JSON.stringify(out));
})();
