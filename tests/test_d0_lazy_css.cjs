// D0② 回归：首屏不再同步加载 studio.css / motion-pro.css，改为按需插入 <link>。
// Run with: node --test tests/test_d0_lazy_css.cjs
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..");
const PAGE_DIR = path.join(ROOT, "pages", "bilibot");
const APP_FILE = path.join(PAGE_DIR, "app.js");
const HTML_FILE = path.join(PAGE_DIR, "index.html");

function makeStorage() {
  const map = new Map();
  return {
    getItem(key) { return map.has(key) ? map.get(key) : null; },
    setItem(key, value) { map.set(key, String(value)); },
    removeItem(key) { map.delete(key); },
  };
}

function makeClassList() {
  const names = new Set();
  return {
    add(...items) { items.forEach((item) => names.add(item)); },
    remove(...items) { items.forEach((item) => names.delete(item)); },
    toggle(item, force) {
      const next = force === undefined ? !names.has(item) : Boolean(force);
      if (next) names.add(item); else names.delete(item);
      return next;
    },
    contains(item) { return names.has(item); },
  };
}

function makeNode(tagName = "div") {
  const listeners = new Map();
  const node = {
    tagName: String(tagName).toUpperCase(),
    innerHTML: "",
    textContent: "",
    value: "",
    hidden: false,
    className: "",
    dataset: {},
    attributes: new Map(),
    children: [],
    sheet: null,
    style: { setProperty() {}, removeProperty() {} },
    classList: makeClassList(),
    setAttribute(key, value) {
      this.attributes.set(key, String(value));
      if (key.startsWith("data-")) {
        const prop = key.slice(5).replace(/-([a-z])/g, (_, char) => char.toUpperCase());
        this.dataset[prop] = String(value);
      }
    },
    getAttribute(key) { return this.attributes.has(key) ? this.attributes.get(key) : null; },
    removeAttribute(key) { this.attributes.delete(key); },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
    },
    removeEventListener(type, handler) {
      const list = listeners.get(type) || [];
      const index = list.indexOf(handler);
      if (index >= 0) list.splice(index, 1);
    },
    dispatch(type) {
      const event = { type, target: this };
      for (const handler of [...(listeners.get(type) || [])]) handler(event);
      if (typeof this[`on${type}`] === "function") this[`on${type}`](event);
    },
    appendChild(child) { this.children.push(child); child.parentNode = this; return child; },
    focus() {},
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 100, height: 100 }; },
    get offsetWidth() { return 100; },
    get offsetHeight() { return 100; },
  };
  return node;
}

function loadApp(options = {}) {
  const rafQueue = [];
  const warnings = [];
  const nodes = new Map();
  const documentElement = makeNode("html");
  documentElement.dataset.mode = options.preMode || "host";
  const body = makeNode("body");
  const head = makeNode("head");
  const document = {
    documentElement,
    body,
    head,
    title: "",
    activeElement: null,
    readyState: "complete",
    querySelector(selector) {
      const marker = /^link\[data-lazy-stylesheet="([^"]+)"\]$/.exec(selector);
      if (marker) {
        return head.children.find((node) => node.tagName === "LINK" && node.dataset.lazyStylesheet === marker[1]) || null;
      }
      if (!nodes.has(selector)) nodes.set(selector, makeNode("div"));
      return nodes.get(selector);
    },
    querySelectorAll() { return []; },
    addEventListener() {},
    removeEventListener() {},
    createElement(tag) { return makeNode(tag); },
  };
  const reducedMotion = options.reducedMotion === true;
  const window = {
    AstrBotPluginPage: {},
    localStorage: makeStorage(),
    sessionStorage: makeStorage(),
    innerWidth: 1280,
    innerHeight: 800,
    matchMedia: (query) => ({ matches: reducedMotion && query.includes("prefers-reduced-motion"), addEventListener() {} }),
    scrollX: 0,
    scrollY: 0,
    scrollTo() {},
    requestAnimationFrame(callback) { rafQueue.push(callback); return rafQueue.length; },
    cancelAnimationFrame() {},
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
  };
  const context = vm.createContext({
    document, window,
    location: { search: options.search || "", hash: options.hash || "", href: "http://localhost/" },
    history: { replaceState() {}, pushState() {} },
    URL, URLSearchParams, structuredClone,
    console: { ...console, warn: (...args) => { warnings.push(args.join(" ")); } },
    setTimeout, clearTimeout, setImmediate,
    requestAnimationFrame: window.requestAnimationFrame,
  });
  const moduleUrl = options.moduleUrl || "http://localhost/app.js";
  const source = fs.readFileSync(APP_FILE, "utf8")
    .replace(/^import .*;$/m, 'const icon = () => "";')
    .replaceAll("import.meta.url", JSON.stringify(moduleUrl))
    .replace(/\ninit\(\);\s*$/, "\n");
  vm.runInContext(source, context, { filename: APP_FILE });
  const api = vm.runInContext(`({
    state, ensureLazyStylesheet, scheduleMotionProStyles, preloadInitialLazyStyles,
    enterExtension, saveDraft
  })`, context);
  const flushFrame = () => {
    const frame = rafQueue.splice(0);
    for (const callback of frame) callback(Date.now());
    return frame.length;
  };
  return { context, api, document, window, head, nodes, warnings, rafQueue, flushFrame };
}

function stylesheetLinks(app) {
  return app.head.children.filter((node) => node.tagName === "LINK");
}

function stubExtensionShell(app) {
  vm.runInContext(`
    __loadCalls = [];
    renderSidebar = () => {};
    updateSaveDock = () => {};
    closeMobileNav = () => {};
    writeHash = () => {};
    loadExtensionPage = async (id, page, entering) => { __loadCalls.push({ id, page, entering }); };
  `, app.context);
  app.api.state.extensions = [{
    id: "creator",
    name: "Creator 工作区",
    short_name: "Creator",
    navigation: [{ page: "dashboard", title: "工作台" }],
  }];
}

// ── 静态契约：首屏只剩 6 张同步样式表 ──────────────────────────────────

test("D0 首屏同步 stylesheet 只有 6 张，不再包含 studio.css 与 motion-pro.css", () => {
  const html = fs.readFileSync(HTML_FILE, "utf8");
  const head = html.slice(0, html.indexOf("</head>"));
  const syncLinks = [...head.matchAll(/<link\b[^>]*\brel="stylesheet"[^>]*>/g)].map((match) => match[0]);
  const hrefs = syncLinks.map((tag) => /href="([^"]+)"/.exec(tag)[1]);
  assert.deepEqual(hrefs, [
    "./design/tokens.css",
    "./design/base.css",
    "./design/shell.css",
    "./design/components.css",
    "./design/pages.css",
    "./design/motion.css",
  ]);
  assert.equal(hrefs.length, 6);
  assert.ok(!syncLinks.some((tag) => tag.includes("studio.css")));
  assert.ok(!syncLinks.some((tag) => tag.includes("motion-pro.css")));
  assert.ok(!/<link\b[^>]*\brel="preload"[^>]*(studio|motion-pro)\.css/.test(head), "不应通过 preload 把首屏请求偷偷加回来");
  for (const name of ["studio.css", "motion-pro.css", "motion.css", "tokens.css"]) {
    assert.ok(fs.statSync(path.join(PAGE_DIR, "design", name)).size > 0, `${name} 仍应存在`);
  }
});

test("D0 内联 head 守卫：普通宿主页不插 studio link，预写 extension 时同步补回", () => {
  const html = fs.readFileSync(HTML_FILE, "utf8");
  const head = html.slice(0, html.indexOf("</head>"));
  const scripts = [...head.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((match) => match[1]);
  assert.equal(scripts.length, 1, "head 里应只有这一小段同步模式守卫");
  const runGuard = (mode) => {
    const root = makeNode("html");
    root.setAttribute("data-mode", mode);
    const headNode = makeNode("head");
    const guardDocument = {
      documentElement: root,
      head: headNode,
      createElement(tag) { return makeNode(tag); },
    };
    vm.runInNewContext(scripts[0], { document: guardDocument });
    return headNode;
  };
  assert.equal(runGuard("host").children.length, 0);
  const headNode = runGuard("extension");
  assert.equal(headNode.children.length, 1);
  const link = headNode.children[0];
  assert.equal(link.rel, "stylesheet");
  assert.equal(link.href, "./design/studio.css");
  assert.equal(link.getAttribute("data-lazy-stylesheet"), "studio");
  link.dispatch("load");
  assert.equal(link.dataset.lazyState, "loaded");
});

// ── studio.css：仅扩展态按需加载，等 load 再切模式 ─────────────────────

test("D0 普通宿主页启动不请求 studio.css", () => {
  const app = loadApp();
  assert.equal(stylesheetLinks(app).length, 0);
  app.api.preloadInitialLazyStyles();
  assert.equal(stylesheetLinks(app).length, 0);
  vm.runInContext('ensureLazyStylesheet("motion-pro")', app.context);
  assert.equal(stylesheetLinks(app).length, 1);
  assert.ok(stylesheetLinks(app).every((link) => !String(link.href).includes("studio.css")));
});

test("D0 ?ext= 独立扩展标签页启动即预取 studio.css", () => {
  const app = loadApp({ search: "?ext=creator" });
  app.api.preloadInitialLazyStyles();
  const links = stylesheetLinks(app);
  assert.equal(links.length, 1);
  assert.equal(links[0].dataset.lazyStylesheet, "studio");
  assert.match(String(links[0].href), /\/design\/studio\.css$/);
});

test("D0 宿主预写 data-mode=extension 时最早期补回 studio.css", () => {
  const app = loadApp({ preMode: "extension" });
  app.api.preloadInitialLazyStyles();
  const links = stylesheetLinks(app);
  assert.equal(links.length, 1);
  assert.equal(links[0].dataset.lazyStylesheet, "studio");
});

test("D0 enterExtension 先等 studio.css load 完成再切扩展态与渲染", async () => {
  const app = loadApp();
  stubExtensionShell(app);
  const pending = app.api.enterExtension("creator");

  const links = stylesheetLinks(app);
  assert.equal(links.length, 1);
  const link = links[0];
  assert.equal(link.rel, "stylesheet");
  assert.equal(link.href, "http://localhost/design/studio.css");
  assert.equal(link.dataset.lazyStylesheet, "studio");
  assert.equal(link.dataset.lazyState, "loading");
  // 样式还没 load：不得提前切 data-mode、加 creator-mode 或请求/渲染扩展页
  assert.equal(app.document.documentElement.dataset.mode, "host");
  assert.equal(app.context.__loadCalls.length, 0);
  assert.equal(app.api.state.mode, "host");
  assert.equal(app.nodes.get("#app").classList.contains("creator-mode"), false);

  link.dispatch("load");
  await pending;

  assert.equal(link.dataset.lazyState, "loaded");
  assert.equal(app.document.documentElement.dataset.mode, "extension");
  assert.equal(app.api.state.mode, "extension");
  assert.equal(app.api.state.activeExtensionId, "creator");
  assert.equal(app.api.state.extensionPage, "dashboard");
  assert.equal(app.nodes.get("#app").classList.contains("creator-mode"), true);
  assert.deepEqual(JSON.parse(JSON.stringify(app.context.__loadCalls)), [{ id: "creator", page: "dashboard", entering: true }]);
  assert.equal(stylesheetLinks(app).length, 1, "进入扩展态不能再插第二张 studio link");
});

test("D0 studio.css 去重：并发/重复调用复用同一 Promise 与同一 link", async () => {
  const app = loadApp();
  const first = app.api.ensureLazyStylesheet("studio");
  const second = app.api.ensureLazyStylesheet("studio");
  assert.equal(first, second);
  assert.equal(stylesheetLinks(app).length, 1);
  stylesheetLinks(app)[0].dispatch("load");
  assert.equal(await first, true);
  assert.equal(await app.api.ensureLazyStylesheet("studio"), true);
  assert.equal(stylesheetLinks(app).length, 1);
});

test("D0 studio.css 加载失败不卡死入口：照常进入扩展态并记录告警", async () => {
  const app = loadApp();
  stubExtensionShell(app);
  const pending = app.api.enterExtension("creator");
  const link = stylesheetLinks(app)[0];
  link.dispatch("error");
  await pending;
  assert.equal(link.dataset.lazyState, "error");
  assert.equal(app.document.documentElement.dataset.mode, "extension");
  assert.equal(app.context.__loadCalls.length, 1);
  assert.ok(app.warnings.some((line) => line.includes("studio.css")), "失败应有告警");
  assert.equal(await app.api.ensureLazyStylesheet("studio"), false, "失败结果被缓存，不反复请求");
  assert.equal(stylesheetLinks(app).length, 1);
});

// ── motion-pro.css：首帧后加载、失败不伤页面、减少动效仍保留布局规则 ──

test("D0 motion-pro.css 在首帧之后才插入 link，不阻塞首屏", async () => {
  const app = loadApp();
  app.api.scheduleMotionProStyles();
  assert.equal(stylesheetLinks(app).length, 0, "调用调度时还不能插 link");
  assert.equal(app.flushFrame(), 1);
  assert.equal(stylesheetLinks(app).length, 0, "首帧 rAF 只排下一帧，仍不插 link");
  assert.equal(app.flushFrame(), 1);
  const links = stylesheetLinks(app);
  assert.equal(links.length, 1);
  const link = links[0];
  assert.equal(link.rel, "stylesheet");
  assert.equal(link.href, "http://localhost/design/motion-pro.css");
  assert.equal(link.dataset.lazyStylesheet, "motion-pro");
  assert.ok(!links.some((item) => String(item.href).includes("studio.css")));
  link.dispatch("load");
  assert.equal(link.dataset.lazyState, "loaded");
  assert.equal(await app.api.ensureLazyStylesheet("motion-pro"), true);
  assert.equal(stylesheetLinks(app).length, 1);
  // 调度重复执行也只会有这一张
  app.api.scheduleMotionProStyles();
  app.flushFrame();
  app.flushFrame();
  assert.equal(stylesheetLinks(app).length, 1);
});

test("D0 motion-pro.css 加载失败只告警：不改页面状态，不影响保存函数", async () => {
  const app = loadApp();
  app.api.scheduleMotionProStyles();
  app.flushFrame();
  app.flushFrame();
  const link = stylesheetLinks(app)[0];
  link.dispatch("error");
  const result = await app.api.ensureLazyStylesheet("motion-pro");
  assert.equal(result, false);
  assert.equal(link.dataset.lazyState, "error");
  assert.ok(app.warnings.some((line) => line.includes("motion-pro.css")));
  assert.equal(app.document.documentElement.dataset.mode, "host");
  assert.equal(typeof app.api.saveDraft, "function");
  assert.equal(app.api.state.mode, "host");
  assert.equal(stylesheetLinks(app).length, 1);
});

test("D0 prefers-reduced-motion: reduce 下仍在首帧后加载 motion-pro.css（布局/命中区规则不能丢）", async () => {
  const app = loadApp({ reducedMotion: true });
  app.api.scheduleMotionProStyles();
  assert.equal(stylesheetLinks(app).length, 0);
  app.flushFrame();
  assert.equal(stylesheetLinks(app).length, 0);
  app.flushFrame();
  const links = stylesheetLinks(app);
  assert.equal(links.length, 1);
  assert.equal(links[0].dataset.lazyStylesheet, "motion-pro");
  links[0].dispatch("load");
  assert.equal(await app.api.ensureLazyStylesheet("motion-pro"), true);

  const normalize = (text) => text.replace(/\r\n/g, "\n");
  const motionPro = normalize(fs.readFileSync(path.join(PAGE_DIR, "design", "motion-pro.css"), "utf8"));
  const base = normalize(fs.readFileSync(path.join(PAGE_DIR, "design", "base.css"), "utf8"));
  // 之所以 reduce 下不跳过：motion-pro.css 里还有滑杆几何与命中区下限等非动效规则
  assert.ok(motionPro.includes("input.activity-slider {"), "滑杆几何规则在 motion-pro.css 内");
  assert.ok(motionPro.includes(".time-remove {"), "命中区下限规则在 motion-pro.css 内");
  // 减少动效由两层既有 CSS 压掉：base.css 全局降级 + motion-pro.css 自带 reduce 段
  assert.ok(base.includes("@media (prefers-reduced-motion: reduce)"));
  assert.ok(base.includes("animation-duration: 0.001ms !important;"));
  assert.ok(base.includes("transition-duration: 0.001ms !important;"));
  assert.ok(motionPro.includes("@media (prefers-reduced-motion: reduce)"));
  assert.ok(motionPro.includes("animation: none !important;"));
  assert.ok(motionPro.includes("[data-tilt] {\n    transform: none !important;\n  }"));
  assert.ok(motionPro.includes("#content.is-entering > *,"));
});

test("D0 按需 link 继承 app.js 的路径令牌与 asset_token 查询参数", () => {
  const pathToken = "http://localhost/api/v1/plugins/astrbot_plugin_bili_scroll/views/bilibot/_t/TOKEN/app.js";
  const app = loadApp({ moduleUrl: pathToken });
  app.api.ensureLazyStylesheet("studio");
  assert.equal(
    stylesheetLinks(app)[0].href,
    "http://localhost/api/v1/plugins/astrbot_plugin_bili_scroll/views/bilibot/_t/TOKEN/design/studio.css",
  );

  const queryToken = "http://localhost/api/plugin/page/bilibot/app.js?asset_token=TOKEN";
  const legacy = loadApp({ moduleUrl: queryToken });
  legacy.api.ensureLazyStylesheet("motion-pro");
  assert.equal(
    stylesheetLinks(legacy)[0].href,
    "http://localhost/api/plugin/page/bilibot/design/motion-pro.css?asset_token=TOKEN",
  );
});
