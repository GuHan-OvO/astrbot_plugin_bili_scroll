// B10 / U1–U3 回归：设置保存按每键快照结算；画像草稿可恢复；保存失败不清候选与勾选。
// Run with: node --test tests/test_b10_save_draft.cjs
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function makeStorage() {
  const map = new Map();
  return {
    getItem(key) { return map.has(key) ? map.get(key) : null; },
    setItem(key, value) { map.set(key, String(value)); },
    removeItem(key) { map.delete(key); },
    dump() { return Object.fromEntries(map); },
  };
}

function makeNode() {
  return {
    innerHTML: "", textContent: "", value: "", dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, removeEventListener() {},
    setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
    querySelectorAll() { return []; }, querySelector() { return null; },
    focus() {}, append() {}, remove() {}, closest() { return null; },
  };
}

function loadApp(options = {}) {
  const sessionStorage = options.sessionStorage || makeStorage();
  const localStorage = options.localStorage || makeStorage();
  const nodes = new Map();
  const document = {
    documentElement: makeNode(),
    body: makeNode(),
    title: "",
    activeElement: null,
    querySelector(selector) {
      if (!nodes.has(selector)) nodes.set(selector, makeNode());
      return nodes.get(selector);
    },
    querySelectorAll() { return []; },
    addEventListener() {}, removeEventListener() {},
    createElement() { return makeNode(); },
  };
  const window = {
    AstrBotPluginPage: {},
    localStorage, sessionStorage,
    matchMedia: () => ({ matches: false }),
    scrollX: 0, scrollY: 0,
    scrollTo() {},
    requestAnimationFrame(callback) { callback(); return 1; },
    addEventListener() {}, removeEventListener() {},
    setTimeout, clearTimeout,
  };
  const toasts = [];
  const confirmCalls = [];
  const context = vm.createContext({
    document, window,
    location: { search: "", hash: "", href: "http://localhost/" },
    history: { replaceState() {}, pushState() {} },
    URL, URLSearchParams, structuredClone, console, setTimeout, clearTimeout, setImmediate,
    requestAnimationFrame: window.requestAnimationFrame,
    Event: class { constructor(type, init) { this.type = type; this.bubbles = Boolean(init && init.bubbles); } },
    HTMLButtonElement: class {},
    __toasts: toasts,
    __confirmCalls: confirmCalls,
    __confirmResult: true,
    __onConfirm: null,
    __apiGet: async () => ({}),
    __apiPost: async () => ({}),
  });
  const file = path.join(__dirname, "../pages/bilibot/app.js");
  const source = fs.readFileSync(file, "utf8")
    .replace(/^import .*;$/m, 'const icon = () => "";')
    .replaceAll("import.meta.url", '"http://localhost/app.js"')
    .replace(/\ninit\(\);\s*$/, "\n");
  vm.runInContext(source, context, { filename: file });
  vm.runInContext(`
    renderSidebar = () => {};
    renderCurrentPage = () => {};
    toast = (title, message = "", type = "success") => { __toasts.push({ title, message, type }); };
    confirmModal = async (title, message, confirmLabel, danger) => {
      __confirmCalls.push({ title, message, confirmLabel, danger });
      if (typeof __onConfirm === "function") return __onConfirm();
      return __confirmResult;
    };
    apiGet = (...args) => __apiGet(...args);
    apiPost = (...args) => __apiPost(...args);
  `, context);
  const api = vm.runInContext(`({
    state, saveDraft, setDraft, currentValue,
    refreshPageData, renderTasteProfile,
    tasteDraftRef, tasteAdd, tasteRemove, tasteSave, tasteToggle,
    tasteMerge, tasteMergeAndSave, tasteAddAll, tasteAddSelected,
    handleAction
  })`, context);
  return { context, api, nodes, document, window, toasts, confirmCalls, sessionStorage };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function waitFor(predicate, label = "condition") {
  for (let i = 0; i < 100; i += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setImmediate(resolve));
  }
  throw new Error(`timeout waiting for ${label}`);
}

function setApi(app, handlers) {
  app.context.__apiGet = handlers.get || (async () => ({}));
  app.context.__apiPost = handlers.post || (async () => ({}));
}

function baseState(app, config, draftValues = {}) {
  const { api } = app;
  api.state.config = { ...config };
  api.state.draft = {};
  api.state.dirtyKeys.clear();
  for (const [key, value] of Object.entries(draftValues)) api.setDraft(key, value);
}

function lastToast(app) {
  return app.toasts[app.toasts.length - 1];
}

// ── B10：一般配置保存 ────────────────────────────────────────────────────

test("B10 保存 A 期间改 B：A 确认后清脏，B 保持脏且草稿不被重建", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0, B: 0, LIST: ["x"] }, { A: 1, LIST: ["x", "y"] });
  let pendingPost;
  const posted = [];
  setApi(app, {
    get: async (path) => ({ ...api.state.config }),
    post: (path, body) => {
      assert.equal(path, "config");
      posted.push(structuredClone(body));
      pendingPost = deferred();
      return pendingPost.promise;
    },
  });

  const saving = api.saveDraft();
  await waitFor(() => pendingPost, "config POST");
  // 提交快照：只含点击保存那一刻的键与值，数组也已经是独立副本
  assert.deepEqual(posted[0], { A: 1, LIST: ["x", "y"] });
  assert.equal(api.state.isSaving, true);

  // 保存请求还没回来，用户把 B 从 0 改到 2，并继续改提交过的 LIST
  api.setDraft("B", 2);
  api.setDraft("LIST", ["x", "y", "z"]);
  assert.equal(api.state.dirtyKeys.has("B"), true);
  assert.equal(api.state.dirtyKeys.has("LIST"), true);

  pendingPost.resolve({ saved: ["A", "LIST"], skipped: [] });
  await saving;

  assert.equal(api.state.isSaving, false);
  // A 已确认且当前值仍等于提交值：基线前移，草稿/脏标记清理
  assert.equal(api.state.config.A, 1);
  assert.equal(api.currentValue("A"), 1);
  assert.equal(api.state.dirtyKeys.has("A"), false);
  assert.equal(Object.prototype.hasOwnProperty.call(api.state.draft, "A"), false);
  // LIST 保存期间又改过：服务端写入的是旧快照，本地保留最新草稿并继续待保存
  assert.deepEqual(api.state.config.LIST, ["x", "y"]);
  assert.deepEqual(api.currentValue("LIST"), ["x", "y", "z"]);
  assert.equal(api.state.dirtyKeys.has("LIST"), true);
  // B 从未提交过：仍保留在草稿里且仍脏，基线没动
  assert.equal(api.state.config.B, 0);
  assert.equal(api.state.draft.B, 2);
  assert.equal(api.currentValue("B"), 2);
  assert.equal(api.state.dirtyKeys.has("B"), true);
  // 提交对象本身没有被后续编辑改到
  assert.deepEqual(posted[0], { A: 1, LIST: ["x", "y"] });

  const t = lastToast(app);
  assert.equal(t.title, "配置已保存");
  assert.equal(t.type, "success");
  assert.match(t.message, /已写入 2 项/);
  assert.match(t.message, /2 项仍待保存/);
});

test("B10 全部保存成功且无新改动：恢复原来的成功提示与干净状态", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0, B: 0 }, { A: 7 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => ({ saved: ["A"], skipped: [] }),
  });
  await api.saveDraft();
  assert.equal(api.state.config.A, 7);
  assert.equal(api.currentValue("A"), 7);
  assert.equal(api.state.dirtyKeys.size, 0);
  assert.deepEqual(api.state.draft, {});
  const t = lastToast(app);
  assert.equal(t.title, "配置已保存");
  assert.equal(t.message, "已写入 1 项设置");
});

test("B10 成功后继续改 A 保持脏；保存期间再改 A 保留最新值并推进基线", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0 }, { A: 1 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => ({ saved: ["A"], skipped: [] }),
  });
  await api.saveDraft();
  assert.equal(api.state.config.A, 1);
  assert.equal(api.state.dirtyKeys.size, 0);

  // 成功后继续改 A：必须重新变脏
  api.setDraft("A", 5);
  assert.equal(api.state.dirtyKeys.has("A"), true);
  let pendingPost;
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: () => { pendingPost = deferred(); return pendingPost.promise; },
  });
  const saving = api.saveDraft();
  await waitFor(() => pendingPost, "second config POST");
  // 第二次保存请求未返回时又把 A 从 5 改到 6
  api.setDraft("A", 6);
  pendingPost.resolve({ saved: ["A"], skipped: [] });
  await saving;
  assert.equal(api.state.config.A, 5, "服务端确认写入的是提交快照 5");
  assert.equal(api.state.draft.A, 6, "最新草稿 6 必须保留");
  assert.equal(api.currentValue("A"), 6);
  assert.equal(api.state.dirtyKeys.has("A"), true, "当前值不等于提交值，A 保持脏");
  let t = lastToast(app);
  assert.equal(t.title, "配置已保存");
  assert.match(t.message, /已写入 1 项/);
  assert.match(t.message, /1 项仍待保存/);

  // 再保存最新值 6，期间改回旧基线 5（setDraft 会先清脏），响应后仍要恢复为脏
  pendingPost = null;
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: () => { pendingPost = deferred(); return pendingPost.promise; },
  });
  const third = api.saveDraft();
  await waitFor(() => pendingPost, "third config POST");
  api.setDraft("A", 5);
  pendingPost.resolve({ saved: ["A"], skipped: [] });
  await third;
  assert.equal(api.state.config.A, 6);
  assert.equal(api.state.draft.A, 5);
  assert.equal(api.state.dirtyKeys.has("A"), true, "保存期间改回旧值不能被当成已保存");
});

test("B10 保存期间改回与提交值相同：服务端确认后清脏", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0 }, { A: 1 });
  let pendingPost;
  setApi(app, {
    get: async () => ({ A: 0 }),
    post: () => { pendingPost = deferred(); return pendingPost.promise; },
  });
  const saving = api.saveDraft();
  await waitFor(() => pendingPost, "config POST");
  // 请求在飞时先改走再改回 1（提交值）；setDraft 当时相对旧基线 0 仍保持脏
  api.setDraft("A", 4);
  api.setDraft("A", 1);
  assert.equal(api.state.dirtyKeys.has("A"), true);
  pendingPost.resolve({ saved: ["A"], skipped: [] });
  await saving;
  assert.equal(api.state.config.A, 1);
  assert.equal(api.state.dirtyKeys.has("A"), false);
  assert.equal(api.currentValue("A"), 1);
});

test("B10 skipped 项保留脏与草稿，部分成功单独提示且不冒充已保存", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0, UNKNOWN: 0 }, { A: 1, UNKNOWN: 1 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => ({ saved: ["A"], skipped: ["UNKNOWN"] }),
  });
  await api.saveDraft();
  assert.equal(api.state.config.A, 1);
  assert.equal(api.state.dirtyKeys.has("A"), false);
  assert.equal(api.state.config.UNKNOWN, 0, "跳过的键不能前移基线");
  assert.equal(api.currentValue("UNKNOWN"), 1);
  assert.equal(api.state.draft.UNKNOWN, 1);
  assert.equal(api.state.dirtyKeys.has("UNKNOWN"), true);
  const t = lastToast(app);
  assert.equal(t.type, "error", "部分未保存必须是错误/常驻提示");
  assert.equal(t.title, "部分设置未保存");
  assert.match(t.message, /已保存 1 项/);
  assert.match(t.message, /1 项未被服务端识别/);
  assert.match(t.message, /已保留在草稿/);
});

test("B10 全部 skipped 或响应里缺少已提交键：不报已保存，草稿保留", async () => {
  const app = loadApp();
  const { api } = app;

  baseState(app, { A: 0 }, { A: 1 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => ({ saved: [], skipped: ["A"] }),
  });
  await api.saveDraft();
  assert.equal(api.state.config.A, 0);
  assert.equal(api.state.dirtyKeys.has("A"), true);
  assert.equal(api.state.draft.A, 1);
  let t = lastToast(app);
  assert.equal(t.type, "error");
  assert.equal(t.title, "设置未保存");
  assert.match(t.message, /1 项未被服务端识别/);
  assert.match(t.message, /已保留在草稿/);

  baseState(app, { A: 0 }, { A: 1 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => ({ saved: [], skipped: [] }),
  });
  await api.saveDraft();
  assert.equal(api.state.config.A, 0);
  assert.equal(api.state.dirtyKeys.has("A"), true);
  t = lastToast(app);
  assert.equal(t.type, "error");
  assert.match(t.message, /1 项未收到写入确认/);

  // 老响应形态（没有 saved 数组）仍按整批确认处理，不至于永远清不掉脏标记
  baseState(app, { A: 0 }, { A: 1 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => undefined,
  });
  await api.saveDraft();
  assert.equal(api.state.config.A, 1);
  assert.equal(api.state.dirtyKeys.size, 0);
});

test("B10 保存请求失败：草稿、脏标记与基线全部保留", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0, B: 0 }, { A: 1, B: 2 });
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => { throw new Error("boom"); },
  });
  await api.saveDraft();
  assert.equal(api.state.isSaving, false);
  assert.equal(api.state.config.A, 0);
  assert.equal(api.state.config.B, 0);
  assert.deepEqual([...api.state.dirtyKeys].sort(), ["A", "B"]);
  assert.equal(api.state.draft.A, 1);
  assert.equal(api.state.draft.B, 2);
  const t = lastToast(app);
  assert.equal(t.title, "保存失败");
  assert.equal(t.type, "error");
  assert.equal(t.message, "boom");
});

test("B10 配置写入成功但排程重排失败：分开提示，配置不重新变脏", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { ENABLE_PROACTIVE: false }, { ENABLE_PROACTIVE: true });
  const paths = [];
  setApi(app, {
    get: async (path) => {
      if (path === "config") return { ...api.state.config };
      return {};
    },
    post: async (path) => {
      paths.push(path);
      if (path === "config") return { saved: ["ENABLE_PROACTIVE"], skipped: [] };
      if (path === "schedule/regenerate") throw new Error("模型超时");
      throw new Error(`unexpected ${path}`);
    },
  });
  await api.saveDraft();
  assert.deepEqual(paths, ["config", "schedule/regenerate"]);
  assert.equal(api.state.config.ENABLE_PROACTIVE, true);
  assert.equal(api.state.dirtyKeys.size, 0);
  assert.equal(app.toasts.length, 1, "只应有排程失败这一条提示，不能再报配置未保存");
  const t = lastToast(app);
  assert.equal(t.type, "error");
  assert.equal(t.title, "设置已保存，今日计划未更新");
  assert.match(t.message, /模型超时/);
});

test("B10 排程键被 skipped 时不重排计划", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { ENABLE_PROACTIVE: false }, { ENABLE_PROACTIVE: true });
  const paths = [];
  setApi(app, {
    get: async (path) => (path === "config" ? { ...api.state.config } : {}),
    post: async (path) => {
      paths.push(path);
      if (path === "config") return { saved: [], skipped: ["ENABLE_PROACTIVE"] };
      return {};
    },
  });
  await api.saveDraft();
  assert.deepEqual(paths, ["config"]);
  assert.equal(api.state.dirtyKeys.has("ENABLE_PROACTIVE"), true);
  const t = lastToast(app);
  assert.equal(t.type, "error");
  assert.equal(t.title, "设置未保存");
});

test("B10 沿用已有远端冲突确认：取消不清草稿；确认覆盖期间的新编辑不被旧快照盖掉", async () => {
  const app = loadApp();
  const { api } = app;

  // 1) 取消：不写配置，草稿保留
  baseState(app, { A: 0 }, { A: 1 });
  let posted = 0;
  setApi(app, {
    get: async () => ({ A: 9 }),
    post: async () => { posted += 1; return {}; },
  });
  app.context.__confirmResult = false;
  await api.saveDraft();
  assert.equal(app.confirmCalls.length, 1);
  assert.equal(app.confirmCalls[0].title, "这些配置已在他处修改");
  assert.equal(posted, 0);
  assert.equal(api.state.dirtyKeys.has("A"), true);
  assert.equal(api.state.draft.A, 1);
  assert.equal(api.state.isSaving, false);
  assert.equal(lastToast(app).title, "已取消保存");

  // 2) 确认覆盖：弹框期间用户又把 A 改成 3、并新改 B=2，旧快照不能覆盖它们
  app.confirmCalls.length = 0;
  app.toasts.length = 0;
  baseState(app, { A: 0, B: 0 }, { A: 1 });
  let getCount = 0;
  let pendingPost;
  const bodies = [];
  setApi(app, {
    get: async () => {
      getCount += 1;
      return { A: 9, B: 0 };
    },
    post: (path, body) => {
      bodies.push(structuredClone(body));
      pendingPost = deferred();
      return pendingPost.promise;
    },
  });
  app.context.__onConfirm = () => {
    api.setDraft("A", 3);
    api.setDraft("B", 2);
    return true;
  };
  const saving = api.saveDraft();
  await waitFor(() => pendingPost, "override POST");
  assert.equal(getCount, 2, "原有流程：冲突后重读远端基线一次");
  assert.deepEqual(bodies[0], { A: 1 }, "提交的仍是点保存时冻结的快照");
  assert.equal(api.state.dirtyKeys.has("B"), true, "冲突处理不能清掉弹框期间的编辑");
  pendingPost.resolve({ saved: ["A"], skipped: [] });
  await saving;
  app.context.__onConfirm = null;
  assert.equal(api.state.config.A, 1);
  assert.equal(api.state.config.B, 0);
  assert.equal(api.currentValue("A"), 3);
  assert.equal(api.currentValue("B"), 2);
  assert.deepEqual([...api.state.dirtyKeys].sort(), ["A", "B"]);
  const t = lastToast(app);
  assert.equal(t.title, "配置已保存");
  assert.match(t.message, /2 项仍待保存/);
});

// ── U1：画像草稿持久化/恢复 ───────────────────────────────────────────────

const PROFILE_ONE = {
  version: 1, source: "manual", generated_at: "2026-12-30 10:00:00",
  interests: [{ topic: "独立游戏", type: "theme", weight: 0.8, evidence: "旧" }],
  dislikes: [], explore_seeds: [],
};
const PROFILE_TWO = {
  version: 1, source: "manual", generated_at: "2026-12-30 11:00:00",
  interests: [
    { topic: "独立游戏", type: "theme", weight: 0.8, evidence: "旧" },
    { topic: "摄影", type: "theme", weight: 0.7, evidence: "远端新增" },
  ],
  dislikes: [], explore_seeds: [],
};

function tasteServer(profile) {
  return { profile: structuredClone(profile), prompt_block: "兴趣：" + profile.interests.map((item) => item.topic).join("、") };
}

function stubTasteInput(app, value) {
  const content = app.nodes.get("#content");
  content.querySelector = (selector) => (selector === '[data-taste-input="interests"]' ? { value } : null);
}

test("U1 刷新页面后画像草稿从 sessionStorage 恢复；保存成功才清草稿与存储", async () => {
  const storage = makeStorage();
  let app = loadApp({ sessionStorage: storage });
  setApi(app, { get: async () => tasteServer(PROFILE_ONE), post: async () => { throw new Error("unexpected"); } });
  await app.api.refreshPageData("taste");
  stubTasteInput(app, "摄影");
  app.api.tasteAdd({ dataset: { kind: "interests" } });
  assert.ok(app.api.state.tasteDraft.interests.some((item) => item.topic === "摄影"));
  assert.ok(JSON.stringify(storage.dump()).includes("摄影"), "新增后草稿应写入会话存储");

  // 切页再回来（同一页面实例重新取数）不丢草稿
  await app.api.refreshPageData("taste");
  assert.ok(app.api.state.tasteDraft.interests.some((item) => item.topic === "摄影"), "切页回来草稿不能丢");

  // 模拟浏览器刷新：新上下文、同一份 sessionStorage
  app = loadApp({ sessionStorage: storage });
  setApi(app, { get: async () => tasteServer(PROFILE_ONE), post: async () => { throw new Error("unexpected"); } });
  await app.api.refreshPageData("taste");
  const restored = app.api.state.tasteDraft;
  assert.ok(restored, "刷新后必须恢复草稿");
  assert.deepEqual(restored.interests.map((item) => item.topic), ["独立游戏", "摄影"]);
  assert.equal(app.api.state.taste.profile.interests.length, 1, "服务端基线仍是上次保存的一份");
  const html = app.api.renderTasteProfile();
  assert.match(html, /摄影/);
  assert.match(html, /有未保存的画像草稿/);
  assert.match(html, /data-action="taste-reset"/);

  // 保存：服务端回读的规范化画像成为新基线，草稿与持久化一起清掉
  const savedProfile = structuredClone(PROFILE_ONE);
  savedProfile.interests.push({ topic: "摄影", type: "theme", weight: 0.6, evidence: "手动添加" });
  setApi(app, { get: async () => tasteServer(PROFILE_ONE), post: async () => ({ profile: savedProfile }) });
  const ok = await app.api.tasteSave();
  assert.equal(ok, true);
  assert.equal(app.api.state.taste.profile, savedProfile);
  assert.equal(app.api.state.tasteDraft, null);
  assert.deepEqual(storage.dump(), {}, "保存成功后清掉会话存储里的草稿");
  assert.match(app.api.renderTasteProfile(), /摄影/);
  assert.doesNotMatch(app.api.renderTasteProfile(), /有未保存的画像草稿/);
  assert.equal(lastToast(app).title, "兴趣画像已保存");
});

test("U1/U2 刷新只更新没改过的部分：未编辑草稿跟随远端，已编辑草稿保留并提示比较", async () => {
  const app = loadApp();
  const { api } = app;
  let server = PROFILE_ONE;
  setApi(app, { get: async () => tasteServer(server), post: async () => { throw new Error("unexpected"); } });

  // 未改过：远端新增"摄影"后刷新直接跟随最新，不产生假脏草稿
  await api.refreshPageData("taste");
  api.renderTasteProfile(); // 懒初始化草稿，但没编辑
  server = PROFILE_TWO;
  await api.refreshPageData("taste");
  assert.equal(api.state.tasteNotice, "");
  assert.equal(api.state.tasteDraft, null);
  assert.deepEqual(api.state.taste.profile.interests.map((item) => item.topic), ["独立游戏", "摄影"]);
  assert.match(api.renderTasteProfile(), /摄影/);

  // 编辑中远端又变了：保留本地草稿，提示比较，不直接覆盖
  stubTasteInput(app, "旅行");
  api.tasteAdd({ dataset: { kind: "interests" } });
  const third = structuredClone(PROFILE_TWO);
  third.interests.push({ topic: "徒步", type: "theme", weight: 0.7, evidence: "另一端保存" });
  server = third;
  await api.refreshPageData("taste");
  assert.deepEqual(api.state.tasteDraft.interests.map((item) => item.topic), ["独立游戏", "摄影", "旅行"]);
  assert.match(api.state.tasteNotice, /服务端画像/);
  const html = api.renderTasteProfile();
  assert.match(html, /服务端画像在编辑期间有更新/);
  assert.match(html, /放弃草稿/);
  assert.match(html, /旅行/);

  // 放弃草稿：恢复为最新服务端画像，提示与存储一起清掉
  await api.handleAction("taste-reset");
  assert.equal(api.state.tasteDraft, null);
  assert.equal(api.state.tasteNotice, "");
  assert.equal(api.state.taste.profile.interests.some((item) => item.topic === "徒步"), true);
  assert.deepEqual(api.state.tasteDraft === null ? [] : api.state.tasteDraft.interests.map((item) => item.topic), []);
  assert.equal(lastToast(app).title, "已放弃画像草稿");
});

// ── U3：画像保存失败保留候选/勾选/草稿；保存期间继续编辑不丢 ──────────────

function setupCandidate(app) {
  app.api.state.taste = { profile: structuredClone(PROFILE_ONE), promptBlock: "兴趣：独立游戏" };
  app.api.state.tasteDraft = null;
  app.api.state.tasteDraftBase = null;
  app.api.state.tasteCandidate = {
    profile: {
      interests: [{ topic: "摄影", type: "theme", weight: 0.8, evidence: "人设" }],
      dislikes: [{ topic: "标题党", type: "other", weight: 0.7, evidence: "人设" }],
      explore_seeds: ["冷门语言学"],
    },
    promptBlock: "",
  };
  vm.runInContext('state.tasteSelection = new Set(["interests:0", "dislikes:0"]);', app.context);
}

test("U3 保存失败不清候选与勾选，合并的条目留在草稿；重试成功后才清理", async () => {
  const storage = makeStorage();
  const app = loadApp({ sessionStorage: storage });
  const { api } = app;
  setupCandidate(app);
  setApi(app, { post: async () => { throw new Error("网络错误"); } });

  await api.tasteAddSelected();

  // 候选与勾选原样保留（页面仍能显示候选卡与已勾选项）
  assert.ok(api.state.tasteCandidate, "候选不能被清掉");
  assert.equal(api.state.tasteCandidate.profile.interests[0].topic, "摄影");
  assert.equal(typeof api.state.tasteSelection.has, "function");
  assert.equal(api.state.tasteSelection.size, 2, "勾选不能被清掉");
  assert.equal(api.state.tasteSelection.has("interests:0"), true);
  assert.equal(api.state.tasteSelection.has("dislikes:0"), true);
  // 已勾的条目已合入草稿并持久化，等待重试或手动保存
  assert.deepEqual(api.state.tasteDraft.interests.map((item) => item.topic), ["独立游戏", "摄影"]);
  assert.deepEqual(api.state.tasteDraft.dislikes.map((item) => item.topic), ["标题党"]);
  assert.deepEqual(api.state.tasteDraft.explore_seeds, [], "没勾的探索种子不应被合并");
  assert.ok(JSON.stringify(storage.dump()).includes("摄影"));
  // 保存基线未被失败污染
  assert.deepEqual(api.state.taste.profile.interests.map((item) => item.topic), ["独立游戏"]);
  assert.equal(api.state.tasteSaving, false);
  let t = lastToast(app);
  assert.equal(t.title, "保存失败");
  assert.equal(t.type, "error");
  const html = api.renderTasteProfile();
  assert.match(html, /模型建议的这一版/);
  assert.match(html, /aria-pressed="true"/);
  assert.match(html, /摄影/);

  // 网络恢复后重试：这次服务端确认写入，成功后才清候选、勾选与草稿
  const savedProfile = {
    version: 1, source: "manual", generated_at: "2026-12-30 12:00:00",
    interests: [
      { topic: "独立游戏", type: "theme", weight: 0.8, evidence: "旧" },
      { topic: "摄影", type: "theme", weight: 0.8, evidence: "人设" },
    ],
    dislikes: [{ topic: "标题党", type: "other", weight: 0.7, evidence: "人设" }],
    explore_seeds: [],
  };
  let sent = null;
  setApi(app, { post: async (path, body) => { sent = structuredClone(body); return { profile: savedProfile }; } });
  await api.tasteAddSelected();
  assert.equal(sent.profile.interests.length, 2);
  assert.equal(api.state.tasteCandidate, null);
  assert.equal(api.state.tasteSelection.size, 0);
  assert.equal(api.state.tasteDraft, null);
  assert.equal(api.state.taste.profile, savedProfile);
  assert.deepEqual(storage.dump(), {});
  t = lastToast(app);
  assert.equal(t.type, "success");
});

test("U3 选择增加成功：候选与勾选只在保存成功后清理，未勾选的不并入", async () => {
  const app = loadApp();
  const { api } = app;
  setupCandidate(app);
  const savedProfile = {
    version: 1, source: "manual", generated_at: "2026-12-30 12:30:00",
    interests: [
      { topic: "独立游戏", type: "theme", weight: 0.8, evidence: "旧" },
      { topic: "摄影", type: "theme", weight: 0.8, evidence: "人设" },
    ],
    dislikes: [{ topic: "标题党", type: "other", weight: 0.7, evidence: "人设" }],
    explore_seeds: [],
  };
  let pending;
  let sent = null;
  setApi(app, {
    post: (path, body) => { sent = structuredClone(body); pending = deferred(); return pending.promise; },
  });
  const saving = api.tasteAddSelected();
  await waitFor(() => pending, "taste POST");
  // 请求还没回来：候选与勾选仍在，草稿已合并并立刻可见
  assert.ok(api.state.tasteCandidate);
  assert.equal(api.state.tasteSelection.size, 2);
  assert.equal(api.state.tasteSaving, true);
  assert.deepEqual(sent.profile.interests.map((item) => item.topic), ["独立游戏", "摄影"]);
  pending.resolve({ profile: savedProfile });
  await saving;
  assert.equal(api.state.tasteCandidate, null);
  assert.equal(api.state.tasteSelection.size, 0);
  assert.equal(api.state.tasteDraft, null);
  assert.equal(api.state.taste.profile, savedProfile);
  const t = lastToast(app);
  assert.equal(t.title, "已加入画像");
  assert.match(t.message, /新增 2 条/);
});

test("U3 画像保存期间继续增删：成功后只按提交快照清理，新草稿保留并持久化", async () => {
  const storage = makeStorage();
  const app = loadApp({ sessionStorage: storage });
  const { api } = app;
  api.state.taste = { profile: structuredClone(PROFILE_ONE), promptBlock: "" };
  stubTasteInput(app, "摄影");
  api.tasteAdd({ dataset: { kind: "interests" } });

  let pending = null;
  setApi(app, {
    post: (path, body) => { pending = deferred(); return pending.promise; },
  });
  const saving = api.tasteSave();
  await waitFor(() => pending, "taste POST");
  // 保存请求在飞时又加了一条
  stubTasteInput(app, "旅行");
  api.tasteAdd({ dataset: { kind: "interests" } });
  const savedProfile = structuredClone(PROFILE_ONE);
  savedProfile.interests.push({ topic: "摄影", type: "theme", weight: 0.6, evidence: "手动添加" });
  pending.resolve({ profile: savedProfile });
  const ok = await saving;
  assert.equal(ok, true);
  assert.equal(api.state.taste.profile, savedProfile, "服务端基线是刚保存的一版");
  assert.deepEqual(api.state.tasteDraft.interests.map((item) => item.topic), ["独立游戏", "摄影", "旅行"], "保存期间新增的条目不能丢");
  assert.ok(JSON.stringify(storage.dump()).includes("旅行"), "保存后剩余草稿仍需持久化");
  assert.equal(lastToast(app).title, "兴趣画像已保存");
  const html = api.renderTasteProfile();
  assert.match(html, /有未保存的画像草稿/);
  assert.match(html, /旅行/);

  // 下一次保存把最新草稿（含旅行）写上去，成功后才清空
  const finalProfile = structuredClone(savedProfile);
  finalProfile.interests.push({ topic: "旅行", type: "theme", weight: 0.6, evidence: "手动添加" });
  let latestSent = null;
  setApi(app, { post: async (path, body) => { latestSent = structuredClone(body); return { profile: finalProfile }; } });
  assert.equal(await api.tasteSave(), true);
  assert.deepEqual(latestSent.profile.interests.map((item) => item.topic), ["独立游戏", "摄影", "旅行"]);
  assert.equal(api.state.tasteDraft, null);
  assert.deepEqual(storage.dump(), {});
});

test("U3 画像保存失败后仍可手动保存草稿；勾选可继续切换", async () => {
  const app = loadApp();
  const { api } = app;
  setupCandidate(app);
  setApi(app, { post: async () => { throw new Error("断网"); } });
  await api.tasteAddSelected();
  api.tasteToggle({ dataset: { kind: "explore_seeds", index: "0" } });
  assert.equal(api.state.tasteSelection.has("explore_seeds:0"), true);
  assert.equal(api.state.tasteSelection.has("interests:0"), true);
  const savedProfile = {
    version: 1, source: "manual", generated_at: "2026-12-30 13:00:00",
    interests: [
      { topic: "独立游戏", type: "theme", weight: 0.8, evidence: "旧" },
      { topic: "摄影", type: "theme", weight: 0.8, evidence: "人设" },
    ],
    dislikes: [{ topic: "标题党", type: "other", weight: 0.7, evidence: "人设" }],
    explore_seeds: [],
  };
  setApi(app, { post: async () => ({ profile: savedProfile }) });
  assert.equal(await api.tasteSave(), true);
  assert.equal(api.state.tasteDraft, null);
  assert.equal(api.state.taste.profile, savedProfile);
  // 手动保存不负责清理候选；候选仍在，用户可继续选择或放弃
  assert.ok(api.state.tasteCandidate);
  await api.handleAction("taste-discard");
  assert.equal(api.state.tasteCandidate, null);
  assert.equal(api.state.tasteSelection.size, 0);
});

test("B10 保存完成后的重绘保留焦点、光标与滚动位置", async () => {
  const app = loadApp();
  const { api } = app;
  baseState(app, { A: 0, B: "old" }, { A: 1 });
  let dispatched = null;
  let restoredFocus = null;
  let restoredSelection = null;
  let scrolled = null;
  const content = app.nodes.get("#content");
  const active = {
    tagName: "INPUT", type: "text", value: "typed-in-flight",
    dataset: { configKey: "B" }, id: "",
    selectionStart: 3, selectionEnd: 7,
    classList: { contains: () => false },
    matches: (selector) => selector === "[data-config-key]",
    dispatchEvent: (event) => {
      dispatched = event.type;
      // 模拟 bindConfigControls 的 change 处理器把输入写进草稿
      api.setDraft("B", "typed-in-flight");
    },
  };
  content.contains = (node) => node === active;
  content.querySelector = (selector) => {
    if (selector !== '[data-config-key="B"]') return null;
    return {
      value: "",
      focus(options) { restoredFocus = options; },
      setSelectionRange(start, end) { restoredSelection = [start, end]; },
    };
  };
  app.document.activeElement = active;
  app.window.scrollY = 640;
  app.window.scrollTo = (options) => { scrolled = options; };
  vm.runInContext("renderCurrentPage = () => { window.scrollY = 0; };", app.context);
  setApi(app, {
    get: async () => ({ ...api.state.config }),
    post: async () => ({ saved: ["A"], skipped: [] }),
  });
  await api.saveDraft();
  assert.equal(dispatched, "change", "重绘前先让正在输入的控件提交草稿");
  assert.equal(api.state.draft.B, "typed-in-flight", "保存期间输入的 B 不能因重绘丢失");
  assert.equal(api.state.dirtyKeys.has("B"), true);
  assert.equal(restoredFocus.preventScroll, true);
  assert.deepEqual(restoredSelection, [3, 7]);
  assert.equal(scrolled.top, 640);
  assert.equal(scrolled.left, 0);
  assert.equal(scrolled.behavior, "instant");
  assert.equal(api.state.config.A, 1);
  assert.equal(api.state.dirtyKeys.has("A"), false);
});
