const $ = (id) => document.getElementById(id);
const store = localStorage;

let items = [];
let book = null;
let page = 1;
let limit = 60;
let timer = null;
let epoch = 0;
let progress = {};
let me = null;
let filter = -1;
let activeProto = "smb";
let shelves = [];
let catalog = {};
let parsedMeta = {};
let bookVariants = {};
let activeVariant = "";
let peekOriginalPages = new Set();
const variantBust = new Map();
let detailPollTimer = null;
let selectedDetailLang = "";
let lastLamaReady = false;
let availableFonts = [];
let activeShelf = null;
let detail = null;
let detailHydrated = false;
let detailOffset = 0;
let listOffset = 0;
let folder = "";
let scanning = false;
let skipped = 0;
let currentProtocol = "smb";
let translateEnabled = false;
let pageTranslations = new Map();
let showTranslation = true;
let autoTranslate = false;
let transStatusTimer = null;
let autoTransTimer = null;
let autoTransGen = 0;
let autoTransBusy = false;
let autoTransNeedsRestart = false;
const translatingKeys = new Map();
const preloadPool = new Map();

function thumbCoverUrl(key) {
  return "/thumb/" + key + "/0";
}

function bindCoverImg(img, key) {
  img.decoding = "async";
  img.onerror = () => {
    img.onerror = null;
    img.src = "/image/" + key + "/0";
  };
  img.src = thumbCoverUrl(key);
}

function pageImgUrl(key, pageNum) {
  if (activeVariant && !peekOriginalPages.has(pageNum)) {
    const bust = variantBust.get(transKey(key, pageNum));
    return (
      "/image/" +
      key +
      "/" +
      pageNum +
      "?variant=" +
      encodeURIComponent(activeVariant) +
      (bust ? "&_v=" + bust : "")
    );
  }
  const safePage = book && book[0] === key ? Math.min(pageNum, book[2]) : pageNum;
  return "/image/" + key + "/" + safePage + (opts.imgQuality === "orig" ? "" : "?opt=1");
}

function getBookVariants(key) {
  return Array.isArray(bookVariants[key]) ? bookVariants[key] : [];
}

function getReadyBakedVariants(key) {
  return getBookVariants(key).filter((v) => v.render_mode !== "bubble" && v.done_pages > 0);
}

function getActiveVariantObj() {
  if (!book || !activeVariant) return null;
  return getBookVariants(book[0]).find((v) => v.lang === activeVariant) || null;
}

function currentBookTotal() {
  if (!book) return 0;
  const v = getActiveVariantObj();
  if (v && v.render_mode === "uploaded" && v.total_pages > 0) return v.total_pages;
  return book[2];
}

function getStoredBookLang(key) {
  try {
    return store["bookLang:" + key] || "";
  } catch {
    return "";
  }
}

function setStoredBookLang(key, lang) {
  try {
    if (lang) store["bookLang:" + key] = lang;
    else delete store["bookLang:" + key];
  } catch {
    // ignore storage errors
  }
}

function cancelAutoTranslateQueue() {
  if (autoTransTimer) {
    clearTimeout(autoTransTimer);
    autoTransTimer = null;
  }
  autoTransGen++;
  autoTransNeedsRestart = false;
}
let privateItems = new Set();
let privateProgressKeys = new Set();
let sharedItems = new Set();
let itemSources = {};
let sourceErrors = [];
let activeSettingsTab = "";
let comicView = store.comicView === "list" ? "list" : "grid";
let statusFilter = "all";
let spaceScope = "all";
let progressTimers = new Map();
const progressPending = new Map();
let batchMode = false;
let selectedKeys = new Set();
let currentBookmarks = [];
let webtoonObserver = null;
let epubChapter = 0;
let autoTurnTimer = null;
let mdRendered = true;
let manualOpen = false;

const FAV_SHELF = "__fav__";
const opts = JSON.parse(store.opts || "{}");
const sectionLabels = ["漫画", "PDF", "Word", "文本", "EPUB"];
const protoLabels = {
  smb: {
    hint: "输入局域网 SMB 共享路径与访问凭据。",
    pathLabel: "共享路径",
    placeholder: "\\\\192.168.1.100\\共享目录\\漫画",
    userPlaceholder: "输入 SMB 账号",
  },
  local: {
    hint: "选择已授权的服务器或容器挂载目录。",
    pathLabel: "本地目录路径",
    placeholder: "/library/admin/default",
    userPlaceholder: "",
  },
  webdav: {
    hint: "输入 NAS / Alist / Nextcloud 的 WebDAV 地址。",
    pathLabel: "WebDAV 地址",
    placeholder: "https://192.168.1.100:5006/comics",
    userPlaceholder: "账号（匿名可留空）",
  },
};

store.removeItem("path");
store.removeItem("user");

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

const make = (tag, css, text) => {
  const el = document.createElement(tag);
  if (css) el.className = css;
  if (text != null) el.textContent = text;
  return el;
};

async function request(url, data) {
  const resp = await fetch(
    url,
    data !== undefined
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Moyu": "1" },
          body: JSON.stringify(data),
        }
      : {}
  );
  if (resp.status === 401) {
    if (me && !dirty) location.reload();
    throw Error("请先登录站点。");
  }
  if (resp.status === 428) {
    offline();
    throw Error("连接已过期，请重新连接书库。");
  }
  if (!resp.headers.get("content-type")?.includes("json")) {
    throw Error("请检查服务器连接。");
  }
  const json = await resp.json();
  if (!resp.ok) throw Error(json.error || "请求失败");
  return json;
}

function detectProtoFromPath(raw) {
  const lower = (raw || "").trim().toLowerCase();
  if (
    lower.startsWith("http://") ||
    lower.startsWith("https://") ||
    lower.startsWith("dav://") ||
    lower.startsWith("davs://")
  ) {
    return "webdav";
  }
  if (lower.startsWith("local://") || lower.startsWith("/")) {
    return "local";
  }
  return "smb";
}

function setProtocol(proto, clearFields = false) {
  activeProto = protoLabels[proto] ? proto : "smb";
  const info = protoLabels[activeProto];
  $("protoHint").textContent = info.hint;
  $("pathLabel").firstChild.data = info.pathLabel;
  $("path").placeholder = info.placeholder;
  $("user").placeholder = info.userPlaceholder;

  const isLocal = activeProto === "local";
  const isSMB = activeProto === "smb";
  $("userLabel").hidden = isLocal;
  $("pwLabel").hidden = isLocal;
  $("savepwLabel").hidden = isLocal;
  $("user").required = isSMB;
  if (isLocal && !me?.local_roots?.length) {
    $("protoHint").textContent = "当前账号未分配本地目录权限，请联系管理员在「管理 → 目录权限」中分配，或切换 SMB / WebDAV。";
  }
  $("localRoots").hidden = !isLocal || (me?.local_roots?.length || 0) <= 1;
  $("localTools").hidden = !isLocal || !me?.local_roots?.length;
  $("mkdirLocalBtn").hidden = !(isLocal && me?.editor && me?.local_roots?.length);
  if (!isLocal) $("localBrowser").hidden = true;

  for (const btn of $("protoTabs").querySelectorAll("button")) {
    btn.classList.toggle("selected", btn.dataset.proto === activeProto);
  }
  if (clearFields) {
    const firstLocalLib = (me?.libraries || []).find(
      (x) => x.protocol === "local" && x.exists !== false
    );
    $("path").value = isLocal
      ? firstLocalLib?.path || (me?.local_roots?.length === 1 ? me.local_roots[0] : "")
      : "";
    $("user").value = "";
    $("pw").value = "";
    $("pw").placeholder = isSMB ? "输入账号密码" : "留空则匿名或使用已存密码";
    $("savepw").checked = false;
  }
  syncSavedForProto();
}

for (const btn of $("protoTabs").querySelectorAll("button")) {
  btn.onclick = () => setProtocol(btn.dataset.proto, true);
}

function renderLocalRootChips() {
  const box = $("localRoots");
  box.replaceChildren();
  const rootItems = me?.local_root_items?.length
    ? me.local_root_items
    : (me?.local_roots || []).map((p) => ({ label: p, path: p }));
  for (const item of rootItems) {
    const chip = make("button", "", item.label);
    chip.type = "button";
    chip.title = item.path;
    chip.onclick = () => {
      $("path").value = item.path;
    };
    box.append(chip);
  }
  box.hidden = activeProto !== "local" || rootItems.length <= 1;
  $("localTools").hidden = activeProto !== "local" || !rootItems.length;
  $("mkdirLocalBtn").hidden = !(activeProto === "local" && me?.editor && rootItems.length);
}

async function browseLocal(targetPath) {
  const box = $("localBrowser");
  box.hidden = false;
  box.replaceChildren(make("small", "", "读取目录中…"));
  try {
    const q = targetPath ? `?path=${encodeURIComponent(targetPath)}` : "";
    const res = await request("/local/browse" + q);
    $("path").value = res.current;
    box.replaceChildren();
    const bar = make("div", "bar");
    bar.append(make("span", "", res.current));
    if (res.parent) {
      const up = make("button", "", "‹ 上一级");
      up.type = "button";
      up.onclick = () => browseLocal(res.parent);
      bar.append(up);
    }
    const close = make("button", "", "收起");
    close.type = "button";
    close.onclick = () => {
      box.hidden = true;
    };
    bar.append(close);
    box.append(bar);
    if (!res.dirs?.length) {
      box.append(make("small", "", "当前目录下没有子文件夹"));
      return;
    }
    for (const d of res.dirs) {
      const btn = make("button", "", "📁 " + d.name);
      btn.type = "button";
      btn.onclick = () => browseLocal(d.path);
      box.append(btn);
    }
  } catch (err) {
    box.replaceChildren(make("small", "", err.message));
  }
}

$("browseLocalBtn").onclick = () => browseLocal($("path").value.trim());
$("mkdirLocalBtn").onclick = async () => {
  const parent = $("path").value.trim() || me?.local_roots?.[0] || "";
  if (!parent) return alert("请先选择或填写上级本地目录。");
  const name = prompt(`在 ${parent} 下新建子目录名称：`, "");
  if (!name || !name.trim()) return;
  try {
    const res = await request("/local/mkdir", { parent, name: name.trim() });
    $("path").value = res.path;
    $("msg").textContent = "";
    browseLocal(res.path);
  } catch (err) {
    $("msg").textContent = err.message;
  }
};

$("eye").onclick = () => {
  const p = $("pw");
  p.type = p.type === "text" ? "password" : "text";
  $("eye").textContent = p.type === "text" ? "隐藏" : "显示";
};

function offline() {
  flushProgress(false);
  clearTimeout(timer);
  closeDetail();
  resetLibrary();
  epoch++;
  items = [];
  book = null;
  batchMode = false;
  selectedKeys.clear();
  pageTranslations.clear();
  privateItems.clear();
  privateProgressKeys.clear();
  sharedItems.clear();
  itemSources = {};
  sourceErrors = [];
  renderSourceFaultBanner();
  autoTranslate = false;
  cancelAutoTranslateQueue();
  translatingKeys.clear();
  peekOriginalPages.clear();
  activeVariant = "";
  preloadPool.clear();
  setTransStatus("");
  $("transPanel").hidden = true;
  if (me) {
    me.lib_private = false;
    me.library_id = null;
    progress = JSON.parse(store["progress:" + me.name] || "{}");
  }
  $("spaceBanner").hidden = !me?.private_mode;
  $("whoSpaceBadge").hidden = !me?.private_mode;
  spaceScope = "all";
  manualOpen = false;
  syncSpaceSwitch();
  renderQuickLibraries();
  $("grid").replaceChildren();
  $("pages").replaceChildren();
  $("welcome").hidden = false;
  $("library").hidden = $("reader").hidden = true;
  document.body.style.overflow = "";
}

$("login").onsubmit = async (e) => {
  e.preventDefault();
  $("msg").textContent = "";
  $("submit").disabled = true;
  $("submit").firstChild.data = "正在连接…";
  const path = $("path").value.trim();
  const user = activeProto === "local" ? "" : $("user").value.trim();
  const pw = activeProto === "local" ? "" : $("pw").value;
  try {
    const saveLib = $("saveLib").checked;
    const saveScope = saveLib ? $("saveLibScope").value : "personal";
    me = await request("/connect", {
      protocol: activeProto,
      path,
      user,
      pw,
      history: $("remember").checked,
      save: activeProto !== "local" && $("savepw").checked,
      save_library: saveLib,
      library_name: $("saveLibName").value.trim(),
      is_public: saveLib && saveScope === "public",
      private: saveLib
        ? !!(me?.private_mode && saveScope === "personal" && $("saveLibPrivate").checked)
        : !!me?.private_mode,
    });
    $("pw").value = "";
    $("saveLib").checked = false;
    $("saveLibName").value = "";
    $("saveLibName").hidden = true;
    $("saveLibScope").value = "personal";
    $("saveLibScope").hidden = true;
    $("saveLibPrivate").checked = false;
    $("saveLibPrivateWrap").hidden = true;
    progress = me.lib_private ? {} : JSON.parse(store["progress:" + me.name] || "{}");
    syncPrivateControls();
    renderQuickLibraries();
    renderLibrarySwitcher();
    items = [];
    await poll(++epoch);
  } catch (err) {
    $("msg").textContent = err.message;
  } finally {
    $("submit").disabled = false;
    $("submit").firstChild.data = "进入此书库 ";
  }
};

function isPrivateProgressKey(k) {
  return !!(me?.lib_private || privateItems.has(k) || privateProgressKeys.has(k));
}

function persistSafeProgress() {
  if (!me || me.lib_private) return;
  const safeCopy = {};
  for (const [k, v] of Object.entries(progress)) {
    if (!isPrivateProgressKey(k)) safeCopy[k] = v;
  }
  store["progress:" + me.name] = JSON.stringify(safeCopy);
}

function flushProgress(useKeepalive = false) {
  for (const [itemKey, timerId] of progressTimers.entries()) {
    clearTimeout(timerId);
    const pending = progressPending.get(itemKey);
    progressPending.delete(itemKey);
    if (!pending) continue;
    fetch("/progress", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Moyu": "1" },
      body: JSON.stringify({ key: itemKey, page: pending.page, time: pending.time }),
      keepalive: useKeepalive,
    }).catch(() => {});
  }
  progressTimers.clear();
}

window.addEventListener("pagehide", () => flushProgress(true));

function mergeServerProgress(serverProgress) {
  if (!serverProgress) return;
  for (const [k, v] of Object.entries(serverProgress)) {
    if (!progress[k] || (v.time || 0) >= (progress[k].time || 0)) {
      progress[k] = v;
    }
  }
  persistSafeProgress();
}

function saveProgress(itemKey, pageNum) {
  const stamp = Date.now();
  progress[itemKey] = { page: pageNum, time: stamp };
  if (isPrivateProgressKey(itemKey)) {
    privateProgressKeys.add(itemKey);
  } else {
    persistSafeProgress();
  }
  const existing = progressTimers.get(itemKey);
  if (existing) clearTimeout(existing);
  progressPending.set(itemKey, { page: pageNum, time: stamp });
  const id = setTimeout(() => {
    progressTimers.delete(itemKey);
    const pending = progressPending.get(itemKey);
    progressPending.delete(itemKey);
    if (!pending) return;
    request("/progress", { key: itemKey, page: pending.page, time: pending.time }).catch(() => {});
  }, 600);
  progressTimers.set(itemKey, id);
}

function getActiveLibraryLabel() {
  if (!me) return "未登录";
  if (me.library_id === "virtual:all") return "全部书库";
  let activeLib = (me.libraries || []).find(
    (x) => me.library_id != null && String(x.id) === String(me.library_id)
  );
  if (!activeLib && folder) {
    activeLib = (me.libraries || []).find(
      (x) =>
        x.exists !== false &&
        x.path &&
        (x.path.endsWith("/" + folder) || x.path.endsWith("\\" + folder))
    );
  }
  return activeLib?.name || folder || "已连接";
}

function updateHeaderState() {
  $("headSpaceBadge").hidden = !me?.private_mode;
}

async function poll(id) {
  clearTimeout(timer);
  const j = await request("/books?start=" + items.length);
  if (id !== epoch) return;
  if (me) {
    me.connected = true;
    me.lib_private = !!j.lib_private;
    me.lib_shared = !!j.lib_shared;
    me.library_id = j.library_id ?? me.library_id;
  }
  privateItems = new Set(me?.private_mode ? j.private_items || [] : []);
  $("welcome").hidden = true;
  $("library").hidden = false;
  if (!items.length) {
    catalog = {};
    parsedMeta = {};
    bookVariants = {};
    itemSources = {};
    sharedItems = new Set();
    privateProgressKeys = new Set(me?.private_mode ? j.private_progress || [] : []);
    progress = j.lib_private ? {} : JSON.parse(store["progress:" + me.name] || "{}");
  }
  for (const sk of j.shared_items || []) sharedItems.add(sk);
  shelves = j.shelves || [];
  Object.assign(catalog, j.meta || {});
  Object.assign(parsedMeta, j.parsed || {});
  Object.assign(bookVariants, j.variants || {});
  Object.assign(itemSources, j.item_sources || {});
  sourceErrors = Array.isArray(j.source_errors) ? j.source_errors : [];
  renderSourceFaultBanner();
  if (j.progress) mergeServerProgress(j.progress);
  for (const b of j.items) items.push(b);
  folder = j.folder;
  currentProtocol = j.protocol || "smb";
  translateEnabled = !!j.translate_enabled;
  scanning = j.busy;
  skipped = j.errors;
  $("refresh").disabled = j.busy;
  updateHeaderState();
  renderLibrarySwitcher();
  if (!book) draw();
  if (j.busy) {
    timer = setTimeout(
      () => poll(id).catch((e) => ($("count").textContent = e.message)),
      1700
    );
  }
}

$("refresh").onclick = async () => {
  try {
    await request("/refresh", {});
    items = [];
    $("grid").replaceChildren();
    await poll(++epoch);
  } catch (e) {
    alert(e.message);
  }
};

function info(b) {
  const meta = catalog[b[0]] || {};
  if (b[3]) {
    return {
      title: meta.title || b[1],
      author: meta.author || "",
      lang: meta.lang || "",
      intro: meta.intro || "",
      tags: meta.tags || [],
      shelf: meta.shelf || "",
      favorite: !!meta.favorite,
      parsed: {},
    };
  }
  const raw = b[1].replace(/\.(?:zip|cbz)$/i, "").replace(/^\d{4,}\s*-\s*/, "");
  const found = raw.match(/^(?:\([^)]*\)\s*)?[\[【]([^\]】]+)[\]】]\s*(.+)$/);
  const parsed = parsedMeta[b[0]] || {};
  const origLang = meta.lang || parsed.lang || "";
  const readyLangs = getReadyBakedVariants(b[0]).map((v) => v.lang);
  const langs = readyLangs.length
    ? [...new Set([origLang || "原版", ...readyLangs])]
    : origLang
      ? [origLang]
      : [];
  return {
    title: meta.title || parsed.title || found?.[2] || raw,
    author: meta.author || parsed.author || found?.[1] || "",
    lang: origLang || readyLangs[0] || "",
    origLang,
    langs,
    availableLangs: langs,
    intro: meta.intro || parsed.intro || "",
    tags: meta.tags?.length ? meta.tags : parsed.tags || [],
    shelf: meta.shelf || "",
    favorite: !!meta.favorite,
    parsed,
  };
}

function badgeList(box, m, itemKey = "") {
  box.replaceChildren();
  if (me?.private_mode && itemKey && privateItems.has(itemKey)) {
    box.append(make("span", "privItemBadge", "独立空间"));
  }
  if (me?.library_id?.startsWith("virtual:") && itemKey && itemSources[itemKey]) {
    box.append(make("span", "sourceBadge", itemSources[itemKey]));
  }
  if (m.shelf) box.append(make("span", "shelfBadge", m.shelf));
  const langList = m.langs?.length ? m.langs : m.lang ? [m.lang] : [];
  for (const lg of langList) box.append(make("span", "langBadge", lg));
  for (const tag of m.tags) box.append(make("span", "tag", "# " + tag));
}

async function toggleItemsPrivate(keys, makePrivate) {
  if (!makePrivate && !me?.private_mode) return false;
  const list = [...new Set(keys)].filter(Boolean);
  if (!list.length) return false;
  try {
    const res = await request("/private-items", { keys: list, private: !!makePrivate });
    if (me?.private_mode) {
      privateItems = new Set(res.private_items || []);
      for (const k of list) {
        if (makePrivate) privateProgressKeys.add(k);
        else privateProgressKeys.delete(k);
      }
    } else if (makePrivate) {
      const movedSet = new Set(list);
      items = items.filter((b) => !movedSet.has(b[0]));
      for (const k of list) {
        selectedKeys.delete(k);
        privateProgressKeys.add(k);
      }
      const safeCopy = JSON.parse(store["progress:" + me.name] || "{}");
      for (const k of list) delete safeCopy[k];
      store["progress:" + me.name] = JSON.stringify(safeCopy);
      if (detail && movedSet.has(detail[0])) closeDetail();
      if (entry && movedSet.has(entry[0])) {
        entry = null;
        if (popup.open) popup.close();
      }
      $("count").textContent = `已将 ${list.length} 项移入独立空间（普通登录已隐藏）`;
      $("count").hidden = false;
    }
    if (makePrivate && me?.private_mode && !me.lib_private) {
      const safeCopy = JSON.parse(store["progress:" + me.name] || "{}");
      for (const k of list) delete safeCopy[k];
      store["progress:" + me.name] = JSON.stringify(safeCopy);
    }
    if (detail) paintDetail();
    if (entry) updateDocPrivateButton();
    draw();
    return true;
  } catch (err) {
    alert(err.message);
    return false;
  }
}

function isSharedItem(key) {
  return !!(me?.lib_shared || sharedItems.has(key));
}

function resetLibrary() {
  activeShelf = null;
  filter = -1;
  statusFilter = "all";
  limit = 60;
  batchMode = false;
  selectedKeys.clear();
  $("search").value = "";
  $("tagFilter").value = "";
  $("langFilter").value = "";
  catalog = {};
  parsedMeta = {};
  bookVariants = {};
  itemSources = {};
  sharedItems.clear();
  sourceErrors = [];
  shelves = [];
  renderSourceFaultBanner();
}

function renderSourceFaultBanner() {
  const banner = $("sourceFaultBanner");
  if (!banner) return;
  if (!sourceErrors.length) {
    banner.hidden = true;
    banner.replaceChildren();
    return;
  }
  banner.hidden = false;
  const copy = make("div", "faultBannerCopy");
  copy.append(
    make("strong", "", `${sourceErrors.length} 个存储源读取异常（其余正常源可继续阅读）`)
  );
  for (const err of sourceErrors.slice(0, 4)) {
    const label = `${formatProtoLabel(err.protocol)} · ${err.path} — ${err.error || "连接失败"}`;
    copy.append(make("small", "", label));
  }
  const btn = make("button", "", "去排查");
  btn.type = "button";
  btn.onclick = () => openSettingsModal("libs");
  banner.replaceChildren(copy, btn);
}

function selectSection(i, shelf = activeShelf) {
  filter = i;
  activeShelf = shelf;
  statusFilter = "all";
  limit = 60;
  batchMode = false;
  selectedKeys.clear();
  $("search").value = "";
  $("tagFilter").value = "";
  $("langFilter").value = "";
  draw();
}

const navBtns = Array.from($("sections").children);
navBtns.forEach((b) => {
  b.onclick = () => selectSection(Number(b.dataset.section), activeShelf);
});

async function toggleFavorite(key, e) {
  e?.stopPropagation();
  try {
    const res = await request("/shelves", { action: "favorite", key });
    Object.assign(catalog, res.meta || {});
    if (detail && detail[0] === key) paintDetail();
    if (entry && entry[0] === key) updateDocOrgControls();
    draw();
  } catch (err) {
    alert(err.message);
  }
}

/* Batch organize controls */
$("batchToggle").onclick = () => {
  batchMode = !batchMode;
  selectedKeys.clear();
  draw();
};

function updateBatchBar() {
  const canMoveIn = !me?.lib_private && !me?.lib_shared;
  const canMoveOut = !!(me?.private_mode && !me?.lib_private && !me?.lib_shared);
  $("batchToggle").hidden = false;
  $("batchToggle").textContent = batchMode ? "完成整理" : "批量整理";
  $("batchBar").hidden = !batchMode;
  $("batchCount").textContent = `已选 ${selectedKeys.size} 项`;
  $("batchTags").hidden = filter > 0;
  $("batchAutoMeta").hidden = filter > 0;
  $("batchPrivate").hidden = !canMoveIn;
  $("batchUnprivate").hidden = !canMoveOut;
}

let lastVisibleComicKeys = [];
$("batchAll").onclick = () => {
  for (const k of lastVisibleComicKeys) selectedKeys.add(k);
  draw();
};
$("batchClear").onclick = () => {
  selectedKeys.clear();
  draw();
};

async function runBatch(op, extra = {}) {
  let keys = [...selectedKeys];
  if (op === "add_tags" || op === "auto_meta") {
    const comicSet = new Set(items.filter((b) => !b[3]).map((b) => b[0]));
    keys = keys.filter((k) => comicSet.has(k));
    if (!keys.length) return alert("请先勾选至少一本漫画。");
  } else if (!keys.length) {
    return alert("请先勾选至少一项内容。");
  }
  try {
    const res = await request("/shelves", { action: "batch", op, keys, ...extra });
    shelves = res.shelves || shelves;
    Object.assign(catalog, res.meta || {});
    draw();
  } catch (err) {
    alert(err.message);
  }
}

$("batchShelf").onclick = () => {
  const options = ["未归架", ...shelves].join(" / ");
  const name = prompt(`请输入目标书架名（留空转为未归架；现有：${options}）`, "");
  if (name === null) return;
  runBatch("shelf", { name: name.trim() });
};
$("batchTags").onclick = () => {
  const raw = prompt("请输入要追加的标签（用逗号分隔）", "");
  if (!raw) return;
  const tags = raw
    .split(/[,，、\n]/)
    .map((t) => t.trim())
    .filter(Boolean);
  if (tags.length) runBatch("add_tags", { tags });
};
$("batchFav").onclick = () => runBatch("favorite", { favorite: true });
$("batchAutoMeta").onclick = () => {
  if (confirm("用自动识别的名称、作者和语言填充选中漫画的空白资料？")) {
    runBatch("auto_meta", { overwrite: false });
  }
};
$("batchPrivate").onclick = () => {
  const movable = [...selectedKeys].filter((k) => !isSharedItem(k));
  if (!movable.length) {
    return alert("共享书库中的内容不能移入独立空间，请勾选个人书库中的作品。");
  }
  toggleItemsPrivate(movable, true);
};
$("batchUnprivate").onclick = () => toggleItemsPrivate([...selectedKeys], false);

function updateViewToggle() {
  $("viewToggle").hidden = false;
  $("viewGridBtn").classList.toggle("selected", comicView === "grid");
  $("viewListBtn").classList.toggle("selected", comicView === "list");
}

$("viewGridBtn").onclick = () => {
  comicView = "grid";
  store.comicView = "grid";
  draw();
};
$("viewListBtn").onclick = () => {
  comicView = "list";
  store.comicView = "list";
  draw();
};

function draw() {
  $("shelfArea").hidden = false;
  updateBatchBar();
  updateViewToggle();

  const counts = [0, 0, 0, 0, 0];
  const perShelf = new Map();
  let totalInSpace = 0;
  let favCount = 0;
  let allScopeCount = 0;
  let unreadCount = 0;
  let readingCount = 0;
  let doneCount = 0;
  let favStatusCount = 0;
  const tags = new Set();
  const langs = new Set();
  const list = [];
  const q = $("search").value.trim().toLowerCase();
  const kind = (b) =>
    !b[3]
      ? 0
      : b[3] === "pdf"
      ? 1
      : b[3] === "txt" || b[3] === "md"
      ? 3
      : b[3] === "epub"
      ? 4
      : 2;
  if (activeShelf && activeShelf !== FAV_SHELF && !shelves.includes(activeShelf)) {
    activeShelf = null;
  }

  const isPrivItem = (b) =>
    !!(me?.private_mode && (me.lib_private || privateItems.has(b[0])));

  for (const b of items) {
    if (me?.private_mode && spaceScope === "private" && !isPrivItem(b)) continue;
    const i = kind(b);
    const m = info(b);
    totalInSpace++;
    perShelf.set(m.shelf, 1 + (perShelf.get(m.shelf) || 0));
    if (m.favorite) favCount++;

    if (activeShelf === FAV_SHELF) {
      if (!m.favorite) continue;
    } else if (activeShelf !== null && m.shelf !== activeShelf) {
      continue;
    }
    counts[i]++;

    if (filter >= 0 && i !== filter) continue;

    if (filter <= 0) {
      allScopeCount++;
      const p = progress[b[0]]?.page || 0;
      if (!i) {
        if (p >= b[2]) doneCount++;
        else if (p > 0) readingCount++;
        else unreadCount++;
      } else {
        if (p > 0) readingCount++;
        else unreadCount++;
      }
      if (m.favorite) favStatusCount++;
    }
    if (!i) {
      for (const t of m.tags) tags.add(t);
      for (const al of m.langs?.length ? m.langs : m.lang ? [m.lang] : []) langs.add(al);
    }
    const haystack = [b[1], b[4], m.title, m.author, m.lang, ...(m.langs || []), m.intro, ...m.tags]
      .join(" ")
      .toLowerCase();
    if (!q || haystack.includes(q)) list.push(b);
  }

  // Clickable reading-status filter pills
  const heroStats = $("heroStats");
  if (filter > 0) {
    heroStats.hidden = true;
    heroStats.replaceChildren();
  } else {
    heroStats.hidden = false;
    const pills = [
      ["all", "全部", allScopeCount],
      ["unread", "未读", unreadCount],
      ["reading", "在读", readingCount],
      ["done", "已读完", doneCount],
    ];
    if (activeShelf !== FAV_SHELF) {
      pills.push(["fav", "★ 收藏", favStatusCount]);
    }
    heroStats.replaceChildren(
      ...pills.map(([key, label, num]) => {
        const btn = make(
          "button",
          "statChip" + (statusFilter === key ? " selected" : "")
        );
        btn.type = "button";
        btn.setAttribute("aria-pressed", String(statusFilter === key));
        btn.append(document.createTextNode(label + " "), make("strong", "", String(num)));
        btn.onclick = () => {
          statusFilter = statusFilter === key && key !== "all" ? "all" : key;
          limit = 60;
          draw();
        };
        return btn;
      })
    );
  }

  const visibleTotal = counts.reduce((a, b) => a + b, 0);
  navBtns.forEach((el) => {
    const secId = Number(el.dataset.section);
    el.classList.toggle("selected", filter === secId);
    el.replaceChildren(
      document.createTextNode(secId === -1 ? "全部" : sectionLabels[secId]),
      make("span", "number", secId === -1 ? visibleTotal : counts[secId])
    );
  });

  const rail = $("shelfList");
  rail.replaceChildren();
  const allBtn = make("button", activeShelf === null ? "selected" : "");
  allBtn.append(make("span", "shelfLabel", "全部内容"), make("span", "number", totalInSpace));
  allBtn.onclick = () => selectSection(filter, null);
  rail.append(allBtn);

  const favBtn = make("button", activeShelf === FAV_SHELF ? "selected" : "");
  favBtn.append(make("span", "shelfLabel", "★ 已收藏"), make("span", "number", favCount));
  favBtn.onclick = () => selectSection(filter, FAV_SHELF);
  rail.append(favBtn);

  for (const n of ["", ...shelves]) {
    const btn = make("button", activeShelf === n ? "selected" : "");
    btn.append(
      make("span", "shelfLabel", n || "未归架"),
      make("span", "number", perShelf.get(n) || 0)
    );
    btn.onclick = () => selectSection(filter, n);
    rail.append(btn);
  }

  $("manageShelf").hidden = !activeShelf || activeShelf === FAV_SHELF;
  $("uploadBtn").hidden = !me?.editor || !!me?.library_id?.startsWith("virtual:");
  $("sectionName").textContent =
    activeShelf === null
      ? getActiveLibraryLabel()
      : activeShelf === FAV_SHELF
      ? "已收藏"
      : activeShelf || "未归架";

  // Continue reading strip (top 6 recently read comics)
  const contBar = $("continueBar");
  const contList = $("continueList");
  if (filter <= 0 && !activeShelf && !q && !batchMode) {
    const recent = items
      .filter(
        (b) =>
          !b[3] &&
          progress[b[0]]?.page &&
          (!me?.private_mode || spaceScope !== "private" || isPrivItem(b))
      )
      .sort((a, b) => (progress[b[0]]?.time || 0) - (progress[a[0]]?.time || 0))
      .slice(0, 6);
    contList.replaceChildren();
    for (const rb of recent) {
      const rm = info(rb);
      const posNum = progress[rb[0]].page;
      const pct = Math.max(2, Math.min(100, Math.round((posNum / Math.max(1, rb[2])) * 100)));
      const btn = make("button");
      const wrap = make("div", "contCover");
      const rimg = new Image();
      rimg.loading = "lazy";
      bindCoverImg(rimg, rb[0]);
      rimg.alt = rm.title;
      const track = make("div", "progressTrack");
      const fill = make("div", "progressFill" + (posNum >= rb[2] ? " done" : ""));
      fill.style.width = pct + "%";
      track.append(fill);
      wrap.append(rimg, track);
      btn.append(
        wrap,
        make("span", "", rm.title),
        make("small", "", `第 ${posNum} / ${rb[2]} 页`)
      );
      btn.onclick = () => openFromContinue(rb);
      contList.append(btn);
    }
    contBar.hidden = !recent.length;
  } else {
    contBar.hidden = true;
  }
  $("search").placeholder = filter > 0 ? "搜索文件名或路径" : "搜索标题、作者、语言、文件名或标签";
  const sortSel = $("sort");
  const prevSort = sortSel.value;
  const sortChoices = filter > 0 ? ["按名称", "最近阅读"] : ["按名称", "最近阅读", "按页数"];
  if (sortSel.options.length !== sortChoices.length) {
    sortSel.replaceChildren(...sortChoices.map((s) => new Option(s, s)));
    sortSel.value = sortChoices.includes(prevSort) ? prevSort : "按名称";
  }

  const langSel = $("langFilter");
  const prevLang = langSel.value;
  langSel.hidden = filter > 0;
  langSel.replaceChildren(new Option("全部语言", ""));
  for (const l of [...langs].sort()) langSel.add(new Option(l, l));
  if (langs.has(prevLang)) langSel.value = prevLang;

  const sel = $("tagFilter");
  const prevTag = sel.value;
  sel.hidden = filter > 0;
  sel.replaceChildren(new Option("筛选标签", ""));
  for (const t of [...tags].sort()) sel.add(new Option("# " + t, t));
  if (tags.has(prevTag)) sel.value = prevTag;

  let result = sel.value
    ? list.filter((b) => !b[3] && info(b).tags.includes(sel.value))
    : list;
  if (filter <= 0 && langSel.value) {
    result = result.filter((b) => {
      if (b[3]) return false;
      const m = info(b);
      return m.lang === langSel.value || (m.availableLangs || []).includes(langSel.value);
    });
  }
  if (filter <= 0 && statusFilter !== "all") {
    result = result.filter((b) => {
      const p = progress[b[0]]?.page || 0;
      if (statusFilter === "unread") return !p;
      if (statusFilter === "reading") return b[3] ? p > 0 : p > 0 && p < b[2];
      if (statusFilter === "done") return !b[3] && p >= b[2];
      if (statusFilter === "fav") return info(b).favorite;
      return true;
    });
  }

  if ($("sort").selectedIndex === 1) {
    result.sort((a, b) => (progress[b[0]]?.time || 0) - (progress[a[0]]?.time || 0));
  } else if ($("sort").selectedIndex === 2) {
    result.sort((a, b) => (b[2] || 0) - (a[2] || 0));
  } else {
    result.sort((a, b) => a[1].localeCompare(b[1], "zh-CN", { numeric: true }));
  }

  $("quantity").textContent = result.length + (filter === -1 ? " 项" : filter ? " 份" : " 本");
  const statusParts = [];
  if (scanning) statusParts.push("正在扫描书库…");
  if (skipped) statusParts.push(`跳过 ${skipped} 个无法读取的目录或压缩包`);
  if (q || sel.value || langSel.value || (filter <= 0 && statusFilter !== "all")) {
    statusParts.push(`已筛选出 ${result.length} 项`);
  }
  $("count").textContent = statusParts.join(" · ");
  $("count").hidden = !statusParts.length;

  const grid = $("grid");
  const frag = document.createDocumentFragment();
  const isPosterGrid = comicView === "grid";
  grid.classList.toggle("comicList", !isPosterGrid);
  grid.classList.toggle("comicGrid", isPosterGrid);
  const sliced = result.slice(0, limit);
  lastVisibleComicKeys = sliced.map((b) => b[0]);

  for (const b of sliced) {
    const [key, name, total] = b;
    const pos = progress[key]?.page;
    const isDoc = !!b[3];
    if (isDoc) {
      const dm = info(b);
      const docTypeMap = {
        pdf: "PDF 文档",
        epub: "EPUB 电子书",
        md: "Markdown 文档",
        txt: "纯文本",
        doc: "Word 文档",
        docx: "Word 文档",
      };
      const typeLabel = docTypeMap[b[3]] || "文档";
      const subText = b[3] === "pdf" ? "仅查看" : b[3] === "epub" ? (pos ? `第 ${pos} 章` : "电子书") : pos ? "最近查看" : "文档";
      const extLabel = b[3].toUpperCase();
      if (isPosterGrid) {
        const card = make("article", "comicCard docCard");
        card.dataset.key = key;
        const coverWrap = make("div", "cardCoverWrap");
        const coverBtn = make("button", "jacket");
        coverBtn.title = "打开文档";
        coverBtn.append(make("div", "cover " + b[3], extLabel));
        coverBtn.onclick = () => (batchMode ? card.querySelector(".batchCheck")?.click() : openDoc(b));
        coverWrap.append(coverBtn);
        const overlayTop = make("div", "cardOverlayTop");
        const overlayBadges = make("div", "cardOverlayBadges");
        if (batchMode) {
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.className = "batchCheck";
          cb.checked = selectedKeys.has(key);
          cb.onchange = () => {
            if (cb.checked) selectedKeys.add(key);
            else selectedKeys.delete(key);
            updateBatchBar();
          };
          overlayBadges.append(cb);
        }
        if (me?.private_mode && privateItems.has(key)) {
          overlayBadges.append(make("span", "privPill", "独立"));
        }
        if (me?.library_id?.startsWith("virtual:") && itemSources[key]) {
          overlayBadges.append(make("span", "", itemSources[key]));
        }
        const favBtn = make("button", "cardFav" + (dm.favorite ? " isFav" : ""), dm.favorite ? "★" : "☆");
        favBtn.type = "button";
        favBtn.title = dm.favorite ? "取消收藏" : "收藏";
        favBtn.onclick = (e) => toggleFavorite(key, e);
        overlayTop.append(overlayBadges, favBtn);
        coverWrap.append(overlayTop, make("span", "cardPagePill", extLabel));
        const body = make("button", "cardBody");
        body.onclick = () => (batchMode ? card.querySelector(".batchCheck")?.click() : openDoc(b));
        body.append(
          make("span", "comicName", dm.title || name),
          make("span", "authorLine", typeLabel)
        );
        if (dm.shelf) {
          const badges = make("span", "badges");
          badges.append(make("span", "shelfBadge", dm.shelf));
          body.append(badges);
        }
        const foot = make("span", "cardFoot");
        foot.append(make("span", pos ? "reading" : "", subText), make("span", "", "打开 ›"));
        body.append(foot);
        card.append(coverWrap, body);
        frag.append(card);
        continue;
      }
      const row = make("article", "comic docRow" + (batchMode ? " selectable" : ""));
      row.dataset.key = key;
      if (batchMode) {
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.className = "batchCheck";
        cb.checked = selectedKeys.has(key);
        cb.onchange = () => {
          if (cb.checked) selectedKeys.add(key);
          else selectedKeys.delete(key);
          updateBatchBar();
        };
        row.append(cb);
      }
      const coverBtn = make("button", "jacket");
      coverBtn.title = "打开文档";
      coverBtn.append(make("div", "cover " + b[3], extLabel));
      coverBtn.onclick = () => (batchMode ? row.querySelector(".batchCheck")?.click() : openDoc(b));
      const desc = make("button", "description");
      desc.onclick = () => (batchMode ? row.querySelector(".batchCheck")?.click() : openDoc(b));
      desc.append(
        make("span", "comicName", dm.title || name),
        make("span", "authorLine", typeLabel)
      );
      const badges = make("span", "badges");
      if (me?.private_mode && privateItems.has(key)) {
        badges.append(make("span", "privItemBadge", "独立空间"));
      }
      if (me?.library_id?.startsWith("virtual:") && itemSources[key]) {
        badges.append(make("span", "sourceBadge", itemSources[key]));
      }
      if (dm.shelf) badges.append(make("span", "shelfBadge", dm.shelf));
      if (badges.childElementCount) desc.append(badges);
      const foot = make("span", "rowEnd");
      const actions = make("span", "rowActions");
      const fav = make("span", "favBtn" + (dm.favorite ? " isFav" : ""), dm.favorite ? "★" : "☆");
      fav.setAttribute("role", "button");
      fav.title = dm.favorite ? "取消收藏" : "收藏";
      fav.onclick = (e) => toggleFavorite(key, e);
      actions.append(fav, make("span", "", "打开文档  ›"));
      foot.append(make("span", pos ? "reading" : "", subText), actions);
      desc.append(foot);
      row.append(coverBtn, desc);
      frag.append(row);
      continue;
    }

    const m = info(b);
    const pct = pos ? Math.max(2, Math.min(100, Math.round((pos / Math.max(1, total)) * 100))) : 0;
    const isDone = !!pos && pos >= total;

    if (isPosterGrid) {
      const card = make("article", "comicCard");
      card.dataset.key = key;
      const coverWrap = make("div", "cardCoverWrap");
      const cover = make("button", "jacket");
      cover.title = "阅读漫画";
      cover.setAttribute("aria-label", "阅读 " + m.title);
      const img = new Image();
      img.loading = "lazy";
      img.alt = "封面";
      bindCoverImg(img, key);
      cover.append(img);
      cover.onclick = () => (batchMode ? card.querySelector(".batchCheck")?.click() : openBook(b));
      coverWrap.append(cover);

      const overlayTop = make("div", "cardOverlayTop");
      const overlayBadges = make("div", "cardOverlayBadges");
      if (batchMode) {
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.className = "batchCheck";
        cb.checked = selectedKeys.has(key);
        cb.onchange = () => {
          if (cb.checked) selectedKeys.add(key);
          else selectedKeys.delete(key);
          updateBatchBar();
        };
        overlayBadges.append(cb);
      }
      if (me?.private_mode && privateItems.has(key)) {
        overlayBadges.append(make("span", "privPill", "独立"));
      }
      if (me?.library_id?.startsWith("virtual:") && itemSources[key]) {
        overlayBadges.append(make("span", "", itemSources[key]));
      }
      const favBtn = make("button", "cardFav" + (m.favorite ? " isFav" : ""), m.favorite ? "★" : "☆");
      favBtn.type = "button";
      favBtn.title = m.favorite ? "取消收藏" : "收藏";
      favBtn.onclick = (e) => toggleFavorite(key, e);
      overlayTop.append(overlayBadges, favBtn);
      coverWrap.append(overlayTop, make("span", "cardPagePill", total + " 页"));

      if (pos) {
        const track = make("div", "progressTrack");
        const fill = make("div", "progressFill" + (isDone ? " done" : ""));
        fill.style.width = pct + "%";
        track.append(fill);
        coverWrap.append(track);
      }

      const body = make("button", "cardBody");
      body.onclick = () => (batchMode ? card.querySelector(".batchCheck")?.click() : showDetail(b));
      body.append(
        make("span", "comicName", m.title),
        make("span", "authorLine", m.author || "作者未标注")
      );
      const badges = make("span", "badges");
      if (m.shelf) badges.append(make("span", "shelfBadge", m.shelf));
      if (m.lang) badges.append(make("span", "langBadge", m.lang));
      if (badges.childElementCount) body.append(badges);

      const foot = make("span", "cardFoot");
      foot.append(
        make("span", isDone ? "doneText" : pos ? "reading" : "", pos ? (isDone ? "已读完" : `第 ${pos} 页`) : "未读"),
        make("span", "", "详情 ›")
      );
      body.append(foot);

      card.append(coverWrap, body);
      frag.append(card);
      continue;
    }

    const card = make("article", "comic" + (batchMode ? " selectable" : ""));
    card.dataset.key = key;

    if (batchMode) {
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "batchCheck";
      cb.checked = selectedKeys.has(key);
      cb.onchange = () => {
        if (cb.checked) selectedKeys.add(key);
        else selectedKeys.delete(key);
        updateBatchBar();
      };
      card.append(cb);
    }

    const cover = make("button", "jacket");
    cover.title = "阅读漫画";
    cover.setAttribute("aria-label", "阅读 " + m.title);
    const img = new Image();
    img.loading = "lazy";
    img.alt = "封面";
    bindCoverImg(img, key);
    cover.append(img);
    cover.onclick = () => (batchMode ? card.querySelector(".batchCheck")?.click() : openBook(b));

    const desc = make("button", "description");
    desc.onclick = () => (batchMode ? card.querySelector(".batchCheck")?.click() : showDetail(b));
    const badges = make("span", "badges");
    badgeList(badges, m, key);
    const by = make("span", "authorLine", (m.author || "作者未标注") + "　·　" + total + " 页");
    const foot = make("span", "rowEnd");
    const actions = make("span", "rowActions");
    const fav = make("span", "favBtn" + (m.favorite ? " isFav" : ""), m.favorite ? "★" : "☆");
    fav.setAttribute("role", "button");
    fav.title = m.favorite ? "取消收藏" : "收藏";
    fav.onclick = (e) => toggleFavorite(key, e);
    actions.append(fav, make("span", "", "查看详情  ›"));

    foot.append(
      make("span", pos ? "reading" : "", pos ? (isDone ? "已读完" : "读至第 " + pos + " 页") : "未读"),
      actions
    );
    desc.replaceChildren(make("span", "comicName", m.title), by);
    if (m.intro) desc.append(make("span", "blurb", m.intro));
    if (badges.childElementCount) desc.append(badges);
    if (pos) {
      const ltrack = make("span", "listProgressTrack");
      const lfill = make("span", "progressFill" + (isDone ? " done" : ""));
      lfill.style.display = "block";
      lfill.style.width = pct + "%";
      ltrack.append(lfill);
      desc.append(ltrack);
    }
    desc.append(foot);

    card.append(cover, desc);
    frag.append(card);
  }

  grid.replaceChildren(frag);
  if (!result.length) {
    const isPrivEmptySingle =
      !scanning &&
      !q &&
      !sel.value &&
      !langSel.value &&
      !activeShelf &&
      me?.private_mode &&
      spaceScope === "private" &&
      me?.library_id !== "virtual:all" &&
      getDisplayLibraries().some((x) => x.id === "virtual:all");
    if (isPrivEmptySingle) {
      const box = make("p", "empty", "当前书库没有移入独立空间的内容");
      const jumpBtn = make("button", "emptyActionBtn", "查看全部书库的独立内容");
      jumpBtn.type = "button";
      jumpBtn.onclick = () => {
        const allLib = getDisplayLibraries().find((x) => x.id === "virtual:all");
        if (allLib) switchLibrary(allLib);
      };
      box.append(jumpBtn);
      grid.append(box);
    } else {
      grid.append(
        make(
          "p",
          "empty",
          scanning
            ? "正在读取书库…"
            : q || sel.value || langSel.value
            ? "没有匹配的结果"
            : activeShelf === FAV_SHELF
            ? "还没有收藏的内容，点击 ☆ 即可收藏。"
            : activeShelf
            ? "书架是空的。可在漫画详情、文档顶部或批量整理中放入书架。"
            : me?.private_mode && spaceScope === "private"
            ? "暂无移入独立空间的内容"
            : filter === -1
            ? "此书库暂无内容"
            : "此目录没有" + sectionLabels[filter]
        )
      );
    }
  }
  $("more").hidden = result.length <= limit;
}

$("tagFilter").onchange = () => {
  limit = 60;
  draw();
};
$("langFilter").onchange = () => {
  limit = 60;
  draw();
};

function thumbnails(container, b) {
  const grid = document.createDocumentFragment();
  for (let i = 1; i <= b[2]; i++) {
    const button = make("button", "mini");
    const img = new Image();
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = "第 " + i + " 页";
    img.onerror = () => {
      img.onerror = null;
      img.src = "/image/" + b[0] + "/" + i;
    };
    img.src = "/thumb/" + b[0] + "/" + i;
    button.append(img, make("span", "", i));
    button.onclick = () => {
      if ($("gallery").open) $("gallery").close();
      readDetail(i);
    };
    grid.append(button);
  }
  container.replaceChildren(grid);
}

function stopDetailPoll() {
  if (detailPollTimer) {
    clearTimeout(detailPollTimer);
    detailPollTimer = null;
  }
}

function variantStatusLabel(v) {
  if (v.status === "done") return "已精译";
  if (v.status === "running") return `精译中 ${v.done_pages}/${v.total_pages}`;
  if (v.status === "queued") return "排队中";
  if (v.status === "paused") return `已暂停 ${v.done_pages}/${v.total_pages}`;
  if (v.status === "failed") return `失败 ${v.done_pages}/${v.total_pages}`;
  return `${v.done_pages}/${v.total_pages}`;
}

function renderDetailVariants() {
  const card = $("detailVariants");
  const pills = $("variantPills");
  const actions = $("variantActions");
  if (!card || !pills || !detail || detail[3]) {
    if (card) card.hidden = true;
    return;
  }
  card.hidden = false;
  const key = detail[0];
  const m = info(detail);
  const vars = getBookVariants(key);
  const bakedVars = vars.filter((v) => v.render_mode !== "bubble");
  const pretransVars = vars.filter((v) => v.render_mode === "bubble");
  const readyBakedLangs = new Set(
    bakedVars.filter((v) => v.done_pages > 0).map((v) => v.lang)
  );
  if (selectedDetailLang && !bakedVars.some((v) => v.lang === selectedDetailLang)) {
    selectedDetailLang = "";
  }

  if ($("openUploadVarBtn")) {
    $("openUploadVarBtn").hidden = !(me?.admin || me?.editor || !isSharedItem(key));
  }

  pills.replaceChildren();
  const origBtn = make(
    "button",
    "variantPill" + (!selectedDetailLang ? " active" : ""),
    `原版${m.origLang ? ` (${m.origLang})` : ""}`
  );
  origBtn.type = "button";
  origBtn.onclick = () => {
    selectedDetailLang = "";
    setStoredBookLang(key, "");
    renderDetailVariants();
  };
  pills.append(origBtn);

  for (const v of bakedVars) {
    const label =
      v.render_mode === "uploaded"
        ? `${v.lang} · 已上传 (${v.total_pages}页)`
        : `${v.lang} · ${variantStatusLabel(v)}`;
    const btn = make(
      "button",
      "variantPill" + (selectedDetailLang === v.lang ? " active" : ""),
      label
    );
    btn.type = "button";
    btn.onclick = () => {
      selectedDetailLang = v.lang;
      if (readyBakedLangs.has(v.lang)) setStoredBookLang(key, v.lang);
      renderDetailVariants();
    };
    pills.append(btn);
  }

  const selVar = bakedVars.find((v) => v.lang === selectedDetailLang);
  if (!selVar) {
    actions.hidden = true;
  } else {
    actions.hidden = false;
    const isUploaded = selVar.render_mode === "uploaded";
    const statusText = isUploaded
      ? `${selVar.lang} · 用户上传版本（${selVar.total_pages} 页）`
      : `${selVar.lang} · ${variantStatusLabel(selVar)} · ${
          selVar.use_lama ? "LaMa 整页擦字 + 嵌字" : "底色填充 + 嵌字"
        }${selVar.error ? ` · ${selVar.error}` : ""}`;
    $("variantStatusText").textContent = statusText;
    $("variantPauseBtn").hidden =
      isUploaded || !(selVar.status === "running" || selVar.status === "queued");
    $("variantResumeBtn").hidden =
      isUploaded || !(selVar.status === "paused" || selVar.status === "failed");
    if ($("variantRebakeAllBtn")) {
      $("variantRebakeAllBtn").hidden =
        isUploaded ||
        selVar.done_pages <= 0 ||
        selVar.status === "running" ||
        selVar.status === "queued";
    }
    $("variantExportBtn").hidden = selVar.done_pages <= 0;
    $("variantDeleteBtn").hidden = false;
  }

  const preList = $("pretransList");
  if (preList) {
    preList.replaceChildren();
    if (!pretransVars.length) {
      preList.hidden = true;
    } else {
      preList.hidden = false;
      for (const v of pretransVars) {
        const row = make("div", "pretransRow");
        const statusMsg =
          v.status === "done"
            ? `已预翻译（${v.lang} · ${v.done_pages}/${v.total_pages} 页）— 进入漫画点击「翻译」即可直接使用`
            : `后台预翻译（${v.lang} · ${variantStatusLabel(v)}）${v.error ? " · " + v.error : ""}`;
        row.append(make("small", "", statusMsg));
        if (v.status === "running" || v.status === "queued") {
          const pauseBtn = make("button", "", "暂停");
          pauseBtn.type = "button";
          pauseBtn.onclick = async () => {
            await request("/variants/" + key + "/pause", { lang: v.lang });
            await refreshDetailVariants();
          };
          row.append(pauseBtn);
        }
        if (v.status === "paused" || v.status === "failed") {
          const resumeBtn = make("button", "", "继续");
          resumeBtn.type = "button";
          resumeBtn.onclick = async () => {
            await request("/variants/" + key + "/start", {
              lang: v.lang,
              render_mode: "bubble",
              use_lama: false,
            });
            await refreshDetailVariants();
          };
          row.append(resumeBtn);
        }
        if (v.done_pages > 0) {
          const upgradeBtn = make("button", "", "生成 LaMa 嵌字版");
          upgradeBtn.type = "button";
          upgradeBtn.onclick = async () => {
            await request("/variants/" + key + "/start", {
              lang: v.lang,
              render_mode: "lama",
              use_lama: lastLamaReady,
            });
            selectedDetailLang = v.lang;
            await refreshDetailVariants();
          };
          row.append(upgradeBtn);
        }
        const clearBtn = make("button", "dangerBtn", "清除记录");
        clearBtn.type = "button";
        clearBtn.onclick = async () => {
          if (!confirm(`确认清除「${v.lang}」预翻译任务记录？已写入的翻译缓存会保留。`)) return;
          await request("/variants/" + key + "/delete", { lang: v.lang });
          await refreshDetailVariants();
        };
        row.append(clearBtn);
        preList.append(row);
      }
    }
  }

  const hasReady = readyBakedLangs.size > 0;
  if (selectedDetailLang && readyBakedLangs.has(selectedDetailLang)) {
    $("resumeBook").textContent = `用 ${selectedDetailLang} 阅读`;
  } else {
    $("resumeBook").textContent = progress[key] ? "继续阅读" : "开始阅读";
  }
  if (hasReady) {
    const langText = m.langs?.length ? m.langs.join(" / ") : m.lang;
    $("byline").textContent =
      "作者　" + (m.author || "未标注") + (langText ? "　·　语言 " + langText : "") + "　·　" + detail[2] + " 页";
  }
}

async function refreshDetailVariants() {
  if (!detail || detail[3]) return;
  const key = detail[0];
  try {
    const res = await request("/variants/" + key);
    if (!detail || detail[0] !== key) return;
    bookVariants[key] = res.variants || [];
    lastLamaReady = !!res.lama_ready;
    paintDetail();
    const active = (res.variants || []).some((v) => v.status === "running" || v.status === "queued");
    if (active) {
      stopDetailPoll();
      detailPollTimer = setTimeout(refreshDetailVariants, 2500);
    }
  } catch {
    // ignore transient poll failure
  }
}

function paintDetail() {
  const m = info(detail);
  $("detailTitle").textContent = m.title;
  const langText = m.langs?.length ? m.langs.join(" / ") : m.lang;
  $("byline").textContent =
    "作者　" + (m.author || "未标注") + (langText ? "　·　语言 " + langText : "") + "　·　" + detail[2] + " 页";
  $("intro").textContent = m.intro || "暂无简介";
  $("resumeBook").textContent = progress[detail[0]] ? "继续阅读" : "开始阅读";
  $("favDetailBtn").textContent = m.favorite ? "★ 已收藏" : "☆ 收藏";
  $("favDetailBtn").classList.toggle("isFav", m.favorite);
  const isPriv = privateItems.has(detail[0]);
  $("privDetailBtn").hidden = !!me?.lib_private || isSharedItem(detail[0]);
  $("privDetailBtn").textContent = isPriv ? "移回普通空间" : "移入独立空间";
  $("privDetailBtn").classList.toggle("isFav", isPriv);
  badgeList($("detailTags"), m, detail[0]);
  renderDetailVariants();
}

$("favDetailBtn").onclick = () => detail && toggleFavorite(detail[0]);
$("privDetailBtn").onclick = () =>
  detail && toggleItemsPrivate([detail[0]], !privateItems.has(detail[0]));

function syncBakeModeFields() {
  const mode = $("bakeMode")?.value || "bubble";
  const isLama = mode === "lama";
  if ($("bakeUseLamaWrap")) $("bakeUseLamaWrap").hidden = !isLama;
  if ($("bakeSubmitBtn")) {
    $("bakeSubmitBtn").textContent = isLama ? "开始后台精译" : "开始整本预翻译";
  }
  if ($("bakeLamaHint")) {
    if (!isLama) {
      $("bakeLamaHint").textContent =
        "整本预翻译会直接写入翻译缓存，不生成新语言版本；进漫画后点「翻译」或开启「自动译」即可直接使用。";
    } else {
      $("bakeLamaHint").textContent = lastLamaReady
        ? "已检测到 LaMa 模型，会自动复用已有翻译缓存执行整页擦字与嵌字，生成独立语言版本。"
        : "尚未下载 LaMa 模型（206 MB），可取消勾选先用底色填充模式，或前往「管理中心 → 翻译与日志」下载。";
    }
  }
}
if ($("bakeMode")) $("bakeMode").onchange = syncBakeModeFields;

$("openBakeBtn").onclick = async () => {
  if (!detail) return;
  $("bakeError").textContent = "";
  try {
    const cfg = await request("/translate/config");
    $("bakeLang").value = cfg.target_lang || "简体中文";
    if (cfg.onnx_status) lastLamaReady = !!cfg.onnx_status.lama_ready;
  } catch {
    $("bakeLang").value = "简体中文";
  }
  if ($("bakeMode")) $("bakeMode").value = lastLamaReady ? "lama" : "bubble";
  $("bakeUseLama").checked = lastLamaReady;
  syncBakeModeFields();
  $("bakeDialog").showModal();
};
$("cancelBake").onclick = () => $("bakeDialog").close();
$("bakeForm").onsubmit = async (e) => {
  e.preventDefault();
  if (!detail) return;
  const lang = $("bakeLang").value.trim();
  if (!lang) return;
  const renderMode = $("bakeMode")?.value || "lama";
  try {
    await request("/variants/" + detail[0] + "/start", {
      lang,
      render_mode: renderMode,
      use_lama: renderMode === "lama" && $("bakeUseLama").checked,
    });
    if (renderMode === "lama") selectedDetailLang = lang;
    $("bakeDialog").close();
    await refreshDetailVariants();
  } catch (err) {
    $("bakeError").textContent = err.message;
  }
};
$("variantPauseBtn").onclick = async () => {
  if (!detail || !selectedDetailLang) return;
  await request("/variants/" + detail[0] + "/pause", { lang: selectedDetailLang });
  await refreshDetailVariants();
};
$("variantResumeBtn").onclick = async () => {
  if (!detail || !selectedDetailLang) return;
  const sel = getBookVariants(detail[0]).find((v) => v.lang === selectedDetailLang);
  await request("/variants/" + detail[0] + "/start", {
    lang: selectedDetailLang,
    render_mode: sel?.render_mode || "lama",
    use_lama: sel ? sel.use_lama : lastLamaReady,
  });
  await refreshDetailVariants();
};
function syncRebuildVarFields() {
  const mode = $("rebuildVarMode")?.value || "changed";
  const skipTypeset = mode === "retranslate";
  if ($("rebuildUseLamaWrap")) $("rebuildUseLamaWrap").hidden = skipTypeset;
  const hints = {
    changed: "仅比对最新译文缓存与已嵌字页面，只重新生成有修改或缺失的页，不重复调用 OCR 或翻译 API。",
    retypeset: "复用现有译文缓存（含手动校对），清理旧嵌字图并在后台整本重新擦字嵌字，不重复调用 API。",
    retranslate: "忽略旧缓存重新调用 OCR + 翻译并更新共享缓存，不覆盖现有嵌字图；后续可再选「仅重嵌修改页」。",
    retranslate_bake: "忽略旧缓存重新翻译全本并立即重新擦字嵌字，会覆盖现有译文缓存和嵌字图。",
  };
  if ($("rebuildVarHint")) $("rebuildVarHint").textContent = hints[mode] || "";
}
if ($("rebuildVarMode")) $("rebuildVarMode").onchange = syncRebuildVarFields;

if ($("variantRebakeAllBtn")) {
  $("variantRebakeAllBtn").onclick = () => {
    if (!detail || !selectedDetailLang) return;
    const sel = getBookVariants(detail[0]).find((v) => v.lang === selectedDetailLang);
    if (!sel || sel.render_mode !== "lama") return;
    $("rebuildVarError").textContent = "";
    $("rebuildVarTarget").textContent = `目标版本：${selectedDetailLang}`;
    $("rebuildVarMode").value = "changed";
    $("rebuildUseLama").checked = !!sel.use_lama;
    syncRebuildVarFields();
    $("rebuildVariantDialog").showModal();
  };
}
if ($("cancelRebuildVar")) {
  $("cancelRebuildVar").onclick = () => $("rebuildVariantDialog").close();
}
if ($("rebuildVariantForm")) {
  $("rebuildVariantForm").onsubmit = async (e) => {
    e.preventDefault();
    if (!detail || !selectedDetailLang) return;
    const mode = $("rebuildVarMode").value || "changed";
    const btn = $("confirmRebuildVarBtn");
    btn.disabled = true;
    $("rebuildVarError").textContent = "";
    try {
      const res = await request("/variants/" + detail[0] + "/start", {
        lang: selectedDetailLang,
        render_mode: "lama",
        use_lama: $("rebuildUseLama").checked,
        rebuild_mode: mode,
      });
      $("rebuildVariantDialog").close();
      await refreshDetailVariants();
      if (mode === "changed" && res.changed_pages === 0) {
        alert("未检测到已修改的译文页，无需重新嵌字。");
      }
    } catch (err) {
      $("rebuildVarError").textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  };
}
if ($("openUploadVarBtn")) {
  $("openUploadVarBtn").onclick = () => {
    if (!detail) return;
    $("uploadVarError").textContent = "";
    $("uploadVarLang").value = "";
    $("uploadVarFile").value = "";
    $("uploadVariantDialog").showModal();
  };
}
if ($("cancelUploadVar")) {
  $("cancelUploadVar").onclick = () => $("uploadVariantDialog").close();
}
if ($("uploadVariantForm")) {
  $("uploadVariantForm").onsubmit = async (e) => {
    e.preventDefault();
    if (!detail) return;
    const lang = $("uploadVarLang").value.trim();
    const file = $("uploadVarFile").files?.[0];
    if (!lang || !file) return;
    const btn = $("uploadVarSubmitBtn");
    btn.disabled = true;
    $("uploadVarError").textContent = "";
    try {
      const fd = new FormData();
      fd.append("lang", lang);
      fd.append("file", file);
      const resp = await fetch("/variants/" + detail[0] + "/upload", {
        method: "POST",
        headers: { "X-Moyu": "1" },
        body: fd,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.error || "上传失败，请重试。");
      }
      selectedDetailLang = lang;
      setStoredBookLang(detail[0], lang);
      $("uploadVariantDialog").close();
      await refreshDetailVariants();
    } catch (err) {
      $("uploadVarError").textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  };
}
$("variantExportBtn").onclick = () => {
  if (!detail || !selectedDetailLang) return;
  location.href = `/variants/${detail[0]}/export?lang=${encodeURIComponent(selectedDetailLang)}`;
};
$("variantDeleteBtn").onclick = async () => {
  if (!detail || !selectedDetailLang) return;
  if (!confirm(`确认删除「${selectedDetailLang}」精译版本？原书文件不会受影响。`)) return;
  await request("/variants/" + detail[0] + "/delete", { lang: selectedDetailLang });
  if (getStoredBookLang(detail[0]) === selectedDetailLang) setStoredBookLang(detail[0], "");
  selectedDetailLang = "";
  await refreshDetailVariants();
};

function hydrateDetailView(b) {
  detailHydrated = true;
  bindCoverImg($("detailCover"), b[0]);
  paintDetail();
  refreshDetailVariants();
  thumbnails($("strip"), b);
}

function showDetail(b) {
  detail = b;
  const savedLang = getStoredBookLang(b[0]);
  const bakedVars = getBookVariants(b[0]).filter((v) => v.render_mode !== "bubble");
  selectedDetailLang = bakedVars.some((v) => v.lang === savedLang) ? savedLang : "";
  listOffset = scrollY;
  history.pushState({ detail: true }, "", "#details");
  $("browse").hidden = true;
  $("details").hidden = false;
  hydrateDetailView(b);
  window.scrollTo(0, 0);
}

function openFromContinue(b) {
  listOffset = scrollY;
  detailOffset = 0;
  detail = b;
  detailHydrated = false;
  const savedLang = getStoredBookLang(b[0]);
  const bakedVars = getBookVariants(b[0]).filter((v) => v.render_mode !== "bubble");
  selectedDetailLang = bakedVars.some((v) => v.lang === savedLang) ? savedLang : "";
  history.pushState({ detail: true }, "", "#details");
  $("browse").hidden = true;
  $("details").hidden = true;
  openBook(b);
}

function closeDetail() {
  if (!detail) return;
  stopDetailPoll();
  detail = null;
  detailHydrated = false;
  selectedDetailLang = "";
  $("browse").hidden = false;
  $("details").hidden = true;
  $("strip").replaceChildren();
  $("detailCover").removeAttribute("src");
  if ($("gallery").open) $("gallery").close();
  if ($("editMeta").open) $("editMeta").close();
  if ($("bakeDialog").open) $("bakeDialog").close();
  if ($("uploadVariantDialog")?.open) $("uploadVariantDialog").close();
  if ($("rebuildVariantDialog")?.open) $("rebuildVariantDialog").close();
  draw();
  window.scrollTo(0, listOffset);
}

function readDetail(n) {
  detailOffset = scrollY;
  $("details").hidden = true;
  const readyBaked = getReadyBakedVariants(detail[0]);
  const useLang =
    selectedDetailLang && readyBaked.some((v) => v.lang === selectedDetailLang)
      ? selectedDetailLang
      : "";
  openBook(detail, n, useLang);
}

$("resumeBook").onclick = $("bigCover").onclick = () => readDetail();
if ($("downloadBookBtn")) {
  $("downloadBookBtn").onclick = () => {
    if (detail) location.href = "/download/book/" + detail[0] + "?format=cbz";
  };
}
$("toList").onclick = () => history.back();
$("expand").onclick = () => {
  $("galleryTitle").textContent = info(detail).title + " · " + detail[2] + " 页";
  $("gallery").showModal();
  $("galleryGrid").scrollTop = 0;
  thumbnails($("galleryGrid"), detail);
};
$("shrink").onclick = () => $("gallery").close();
$("gallery").onclose = () => $("galleryGrid").replaceChildren();

async function shelfUpdate(data) {
  const res = await request("/shelves", data);
  shelves = res.shelves;
  Object.assign(catalog, res.meta);
}

function shelfDialog(edit) {
  $("shelfForm").dataset.mode = edit ? "rename" : "create";
  $("shelfName").value = edit ? activeShelf : "";
  $("shelfHeading").textContent = edit ? "管理书架" : "新建书架";
  $("deleteShelf").hidden = !edit;
  $("shelfError").textContent = "";
  $("shelfDialog").showModal();
}

$("newShelf").onclick = () => shelfDialog(false);
$("manageShelf").onclick = () => shelfDialog(true);
$("cancelShelf").onclick = () => $("shelfDialog").close();

async function changeShelf(action) {
  const name = action === "remove" ? "" : $("shelfName").value.trim();
  const old = activeShelf || "";
  try {
    await shelfUpdate({ action, name, old });
    if (action !== "create") {
      for (const m of Object.values(catalog)) {
        if (m.shelf === old) m.shelf = name;
      }
    }
    $("shelfDialog").close();
    selectSection(filter, name || null);
  } catch (e) {
    $("shelfError").textContent = e.message;
  }
}

$("shelfForm").onsubmit = (e) => {
  e.preventDefault();
  changeShelf(e.target.dataset.mode);
};

$("deleteShelf").onclick = () => {
  if (confirm("删除这个书架？其中的漫画会转为未归架，原文件保留。")) changeShelf("remove");
};

$("organize").onclick = () => {
  const m = info(detail);
  const saved = catalog[detail[0]] || {};
  $("comicTitle").value = saved.title || m.title || "";
  $("author").value = m.author;
  $("comicLang").value = m.origLang ?? m.lang;
  $("summary").value = m.intro;
  $("labels").value = m.tags.join("，");
  const sel = $("destination");
  sel.replaceChildren(new Option("未归架", ""));
  for (const n of shelves) sel.add(new Option(n, n));
  sel.value = m.shelf;
  sel.add(new Option("＋ 新建书架", ""));
  $("inlineShelf").hidden = true;
  $("inlineShelf").value = "";
  $("metaPrivateWrap").hidden = !!me?.lib_private || isSharedItem(detail[0]);
  $("metaPrivateFixed").hidden = !(me?.private_mode && me?.lib_private);
  $("metaPrivate").checked = privateItems.has(detail[0]);
  $("metaError").textContent = "";
  $("editMeta").showModal();
};

$("autoDetectMeta").onclick = () => {
  const p = parsedMeta[detail[0]] || {};
  if (p.title) $("comicTitle").value = p.title;
  if (p.author) $("author").value = p.author;
  if (p.lang) $("comicLang").value = p.lang;
  if (p.intro) $("summary").value = p.intro;
  if (p.tags?.length) $("labels").value = p.tags.join("，");
};

$("destination").onchange = () => {
  $("inlineShelf").hidden = $("destination").selectedIndex !== shelves.length + 1;
};

$("cancelMeta").onclick = () => $("editMeta").close();

$("metadata").onsubmit = async (e) => {
  e.preventDefault();
  let name = $("destination").value;
  const key = detail[0];
  try {
    if (!$("inlineShelf").hidden) {
      name = $("inlineShelf").value.trim();
      await shelfUpdate({ action: "create", name });
      $("destination").add(new Option(name, name), $("destination").options.length - 1);
      $("destination").value = name;
      $("inlineShelf").hidden = true;
    }
    await shelfUpdate({
      action: "save",
      key,
      name,
      title: $("comicTitle").value,
      author: $("author").value,
      lang: $("comicLang").value,
      intro: $("summary").value,
      tags: $("labels").value
        .split(/[,，、\n]/)
        .map((t) => t.trim())
        .filter(Boolean),
    });
    if (me?.private_mode) {
      const wantPriv = $("metaPrivate").checked;
      if (wantPriv !== privateItems.has(key)) {
        await toggleItemsPrivate([key], wantPriv);
      }
    }
    $("editMeta").close();
    paintDetail();
    draw();
  } catch (err) {
    $("metaError").textContent = err.message;
  }
};

$("more").onclick = () => {
  limit += 60;
  draw();
};
$("search").oninput = $("sort").onchange = () => {
  limit = 60;
  draw();
};

/* Comic Reader: Webtoon, Double-page offset, Preload, Bookmarks, Multi-engine Translation */
function transKey(bookKey, pageNum) {
  return activeVariant ? `${bookKey}:v:${activeVariant}:${pageNum}` : `${bookKey}:${pageNum}`;
}

function getVisiblePages() {
  if (!book) return [];
  if (opts.webtoon) return [page];
  const total = currentBookTotal();
  if (!opts.spread) return [page];
  if (opts.offset && page === 1) return [1];
  const end = Math.min(total, page + 1);
  return end > page ? [page, end] : [page];
}

function getTransMode() {
  return opts.transMode === "panel" ? "panel" : "bubble";
}

function getTransOpacity() {
  const val = Number(opts.transOpacity ?? 88);
  return Math.max(50, Math.min(100, Number.isFinite(val) ? val : 88));
}

function setTransStatus(msg, autoClearMs = 0) {
  if (transStatusTimer) {
    clearTimeout(transStatusTimer);
    transStatusTimer = null;
  }
  const el = $("transStatus");
  if (!el) return;
  el.textContent = msg || "";
  el.hidden = !msg;
  if (msg && autoClearMs > 0) {
    transStatusTimer = setTimeout(() => {
      transStatusTimer = null;
      if (el.textContent === msg) {
        el.textContent = "";
        el.hidden = true;
      }
    }, autoClearMs);
  }
}

function updateTransButtons() {
  if (!book) return;
  const pages = getVisiblePages();
  const isVariant = !!activeVariant;
  const hasAny = !isVariant && pages.some((i) => pageTranslations.has(transKey(book[0], i)));
  const mode = getTransMode();

  const readyVars = getReadyBakedVariants(book[0]);
  const langSel = $("readerLangSelect");
  if (langSel) {
    langSel.hidden = !readyVars.length;
    if (readyVars.length) {
      const m = info(book);
      const wantOpts = ["", ...readyVars.map((v) => v.lang)];
      const curOpts = [...langSel.options].map((o) => o.value);
      if (wantOpts.join("\0") !== curOpts.join("\0")) {
        langSel.replaceChildren(new Option(`原版${m.origLang ? ` (${m.origLang})` : ""}`, ""));
        for (const v of readyVars) langSel.add(new Option(v.lang, v.lang));
      }
      langSel.value = activeVariant;
    }
  }

  const isUploaded = isVariant && getActiveVariantObj()?.render_mode === "uploaded";
  const canPeek = isVariant && pages.some((p) => p <= book[2]);
  const peeking = canPeek && pages.some((p) => peekOriginalPages.has(p));
  $("peekOrigBtn").hidden = !canPeek;
  $("peekOrigBtn").textContent = peeking ? "回译页" : "看原页";
  $("peekOrigBtn").classList.toggle("active", peeking);
  if ($("editVariantPageBtn")) $("editVariantPageBtn").hidden = !isVariant || isUploaded;
  $("rebakePageBtn").hidden = !isVariant || isUploaded;

  $("translatePageBtn").hidden = isVariant;
  $("autoTranslateBtn").hidden = isVariant;
  $("translatePageBtn").classList.toggle("active", hasAny && showTranslation && !autoTranslate);
  $("autoTranslateBtn").classList.toggle("active", autoTranslate);
  $("autoTranslateBtn").textContent = autoTranslate ? "自动译:开" : "自动译";
  $("toggleTrans").hidden = !hasAny;
  $("retranslateBtn").hidden = !hasAny;
  $("transModeBtn").hidden = !hasAny;
  $("toggleTrans").textContent = showTranslation ? "隐藏译文" : "显示译文";
  $("transModeBtn").textContent = mode === "panel" ? "气泡" : "对照栏";
  $("transModeSelect").value = mode;
  renderTransPanel();
}

$("readerLangSelect").onchange = () => {
  if (!book) return;
  activeVariant = $("readerLangSelect").value || "";
  setStoredBookLang(book[0], activeVariant);
  peekOriginalPages.clear();
  preloadPool.clear();
  autoTranslate = false;
  cancelAutoTranslateQueue();
  const total = currentBookTotal();
  $("range").max = total;
  page = Math.max(1, Math.min(page, total));
  show(page);
};

function togglePeekOriginal() {
  if (!book || !activeVariant) return;
  const pages = getVisiblePages();
  const anyPeeking = pages.some((p) => peekOriginalPages.has(p));
  for (const p of pages) {
    if (anyPeeking) peekOriginalPages.delete(p);
    else peekOriginalPages.add(p);
    const wrap = $("pages").querySelector(`.pageWrap[data-page="${p}"]`);
    const img = wrap?.querySelector("img");
    if (img) img.src = pageImgUrl(book[0], p);
  }
  updateTransButtons();
}
$("peekOrigBtn").onclick = togglePeekOriginal;

let editingVariantPage = 0;
let editingVariantLang = "";
let editingVariantBlocks = [];

if ($("editVariantPageBtn")) {
  $("editVariantPageBtn").onclick = async () => {
    if (!book || !activeVariant) return;
    if (getActiveVariantObj()?.render_mode === "uploaded") return;
    const p = page;
    const lang = activeVariant;
    editingVariantPage = p;
    editingVariantLang = lang;
    editingVariantBlocks = [];
    $("variantEditError").textContent = "";
    const list = $("variantEditList");
    list.replaceChildren();
    try {
      const res = await request(
        `/variants/${book[0]}/${p}/blocks?lang=${encodeURIComponent(lang)}`
      );
      const blocks = Array.isArray(res.blocks) ? res.blocks : [];
      editingVariantBlocks = blocks;
      if (!blocks.length) {
        list.append(make("small", "metaHint", "当前页暂无可校对的文字气泡，可先点「重译此页」。"));
      } else {
        for (const [idx, blk] of blocks.entries()) {
          const item = make("div", "variantEditItem");
          const lbl = make("label", "", blk.orig ? `原文：${blk.orig}` : `气泡 ${idx + 1}`);
          const inp = make("input");
          inp.type = "text";
          inp.value = blk.trans || "";
          inp.dataset.idx = String(idx);
          inp.placeholder = "留空可删除此气泡";
          item.append(lbl, inp);
          list.append(item);
        }
      }
      $("variantEditDialog").showModal();
    } catch (err) {
      setTransStatus("读取气泡失败：" + err.message, 4500);
    }
  };
}
if ($("cancelVariantEdit")) {
  $("cancelVariantEdit").onclick = () => $("variantEditDialog").close();
}
if ($("variantEditForm")) {
  $("variantEditForm").onsubmit = async (e) => {
    e.preventDefault();
    if (!book || !editingVariantLang || !editingVariantPage) return;
    const btn = $("saveVariantEditBtn");
    btn.disabled = true;
    $("variantEditError").textContent = "";
    const inputs = $("variantEditList").querySelectorAll("input[data-idx]");
    const updated = [];
    for (const inp of inputs) {
      const idx = Number(inp.dataset.idx);
      const base = editingVariantBlocks[idx];
      if (!base) continue;
      const trans = inp.value.trim();
      if (!trans) continue;
      updated.push({ ...base, trans });
    }
    try {
      await request(`/variants/${book[0]}/${editingVariantPage}/rebake`, {
        lang: editingVariantLang,
        blocks: updated,
      });
      peekOriginalPages.delete(editingVariantPage);
      variantBust.set(transKey(book[0], editingVariantPage), String(Date.now()));
      const wrap = $("pages").querySelector(`.pageWrap[data-page="${editingVariantPage}"]`);
      const img = wrap?.querySelector("img");
      if (img) img.src = pageImgUrl(book[0], editingVariantPage);
      preloadPool.clear();
      $("variantEditDialog").close();
      setTransStatus("已保存校对并重嵌此页", 2500);
    } catch (err) {
      $("variantEditError").textContent = err.message;
    } finally {
      btn.disabled = false;
      updateTransButtons();
    }
  };
}

$("rebakePageBtn").onclick = async () => {
  if (!book || !activeVariant) return;
  const btn = $("rebakePageBtn");
  const pages = getVisiblePages();
  btn.disabled = true;
  setTransStatus("重译此页中…");
  try {
    for (const p of pages) {
      await request(`/variants/${book[0]}/${p}/rebake`, { lang: activeVariant });
      peekOriginalPages.delete(p);
      variantBust.set(transKey(book[0], p), String(Date.now()));
      const wrap = $("pages").querySelector(`.pageWrap[data-page="${p}"]`);
      const img = wrap?.querySelector("img");
      if (img) img.src = pageImgUrl(book[0], p);
    }
    preloadPool.clear();
    setTransStatus("已完成重译", 2200);
  } catch (err) {
    setTransStatus("重译失败：" + err.message, 4500);
  } finally {
    btn.disabled = false;
    updateTransButtons();
  }
};

async function editTranslationBlock(key, pageNum, idx) {
  const entryData = pageTranslations.get(transKey(key, pageNum));
  if (!entryData || !entryData.blocks?.[idx]) return;
  const blocks = entryData.blocks;
  const blk = blocks[idx];
  const edited = prompt("校对译文（留空可删除此气泡）：", blk.trans);
  if (edited === null) return;
  const updated = blocks
    .map((b, j) => (j === idx ? { ...b, trans: edited.trim() } : b))
    .filter((b) => b.trans);
  try {
    const res = await request("/translate/" + key + "/" + pageNum + "/save", {
      blocks: updated,
    });
    const savedBlocks = res.blocks || [];
    pageTranslations.set(transKey(key, pageNum), {
      mode: "blocks",
      blocks: savedBlocks,
      image: "",
    });
    const wrap = $("pages").querySelector(`.pageWrap[data-page="${pageNum}"]`);
    if (wrap) applyTranslationToWrap(wrap, key, pageNum);
    renderTransPanel();
  } catch (err) {
    setTransStatus(err.message, 4000);
  }
}

function renderTransPanel(highlight = null) {
  const panel = $("transPanel");
  const list = $("transPanelList");
  if (!panel || !list) return;
  if (!book || !showTranslation || getTransMode() !== "panel") {
    panel.hidden = true;
    return;
  }
  const pages = getVisiblePages();
  const hasBlocks = pages.some((p) => {
    const d = pageTranslations.get(transKey(book[0], p));
    return d && d.mode !== "image" && d.blocks?.length;
  });
  if (!hasBlocks) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  list.replaceChildren();
  for (const p of pages) {
    const d = pageTranslations.get(transKey(book[0], p));
    if (!d || d.mode === "image" || !d.blocks?.length) continue;
    d.blocks.forEach((blk, idx) => {
      const btn = make("button", "transItem");
      btn.type = "button";
      btn.dataset.page = String(p);
      btn.dataset.idx = String(idx);
      if (highlight && highlight.page === p && highlight.idx === idx) {
        btn.classList.add("focused");
      }
      const head = make("div", "transItemHead", `${pages.length > 1 ? `P${p} · ` : ""}#${idx + 1}`);
      const text = make("div", "transItemText", blk.trans);
      btn.append(head, text);
      if (blk.orig) btn.append(make("div", "transItemOrig", blk.orig));
      btn.onclick = () => editTranslationBlock(book[0], p, idx);
      list.append(btn);
    });
  }
  if (highlight) {
    const focused = list.querySelector(".transItem.focused");
    if (focused) focused.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

function applyTranslationToWrap(wrap, key, pageNum) {
  const entryData = pageTranslations.get(transKey(key, pageNum));
  const img = wrap.querySelector("img");
  const layer = wrap.querySelector(".transLayer");
  if (!img || !layer) return;

  if (!entryData) {
    layer.hidden = true;
    layer.replaceChildren();
    img.classList.remove("translatedImg");
    return;
  }

  if (entryData.mode === "image" && entryData.image) {
    layer.hidden = true;
    layer.replaceChildren();
    const targetSrc = showTranslation ? entryData.image : pageImgUrl(key, pageNum);
    if (img.src !== targetSrc) img.src = targetSrc;
    img.classList.toggle("translatedImg", showTranslation);
    return;
  }

  const origSrc = pageImgUrl(key, pageNum);
  const baseSrc = "/image/" + key + "/" + pageNum;
  if (!img.getAttribute("src")?.startsWith(baseSrc)) img.src = origSrc;
  img.classList.remove("translatedImg");
  layer.replaceChildren();
  const blocks = entryData.blocks || [];
  layer.hidden = !showTranslation || !blocks.length;
  const mode = getTransMode();
  layer.style.setProperty("--trans-opacity", String(getTransOpacity() / 100));

  for (const [idx, blk] of blocks.entries()) {
    if (mode === "panel") {
      const pin = make("button", "transPin", String(idx + 1));
      pin.type = "button";
      pin.style.left = blk.x + "%";
      pin.style.top = blk.y + "%";
      pin.title = blk.trans + (blk.orig ? "\n原文：" + blk.orig : "");
      pin.onclick = (e) => {
        e.stopPropagation();
        renderTransPanel({ page: pageNum, idx });
      };
      layer.append(pin);
      continue;
    }

    const div = make("div", "transBubble", blk.trans);
    div.style.left = blk.x + "%";
    div.style.top = blk.y + "%";
    div.style.width = blk.w + "%";
    div.style.height = blk.h + "%";
    if (blk.in_bubble) {
      div.classList.add("inBubble");
      if (blk.bg) div.style.setProperty("--bubble-bg", blk.bg);
      if (blk.fg) div.style.setProperty("--bubble-fg", blk.fg);
      if (
        blk.vertical &&
        blk.h > blk.w * 1.25 &&
        /[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]/.test(blk.trans || "")
      ) {
        div.classList.add("verticalText");
      }
      requestAnimationFrame(() => fitBubbleFont(div));
    } else {
      const textLen = Math.max(1, (blk.trans || "").length);
      const areaFactor = Math.sqrt(Math.max(12, blk.w * blk.h) / textLen);
      const computedPx = Math.max(9.5, Math.min(15, 7 + areaFactor * 1.15));
      div.style.fontSize = computedPx.toFixed(1) + "px";
    }
    div.title = (blk.orig ? "原文：" + blk.orig + "\n" : "") + "点击手动校对译文";
    div.onclick = (e) => {
      e.stopPropagation();
      editTranslationBlock(key, pageNum, idx);
    };
    layer.append(div);
  }
}

function fitBubbleFont(el) {
  if (!el || !el.isConnected || el.clientWidth < 8 || el.clientHeight < 8) return;
  let lo = 9;
  let hi = 22;
  let best = lo;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    el.style.fontSize = mid + "px";
    if (el.scrollHeight <= el.clientHeight + 1 && el.scrollWidth <= el.clientWidth + 1) {
      best = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  el.style.fontSize = best + "px";
}

async function translatePageSilent(targetBook, pageNum, force = false) {
  if (!targetBook || pageNum < 1 || pageNum > targetBook[2]) return false;
  const k = transKey(targetBook[0], pageNum);
  if (!force && pageTranslations.has(k)) return true;
  if (!force && translatingKeys.has(k)) return await translatingKeys.get(k);
  const task = (async () => {
    try {
      const res = await request("/translate/" + targetBook[0] + "/" + pageNum, { force });
      if (book !== targetBook) return false;
      pageTranslations.set(k, {
        mode: res.mode || "blocks",
        blocks: res.blocks || [],
        image: res.image || "",
      });
      const wrap = $("pages").querySelector(`.pageWrap[data-page="${pageNum}"]`);
      if (wrap) applyTranslationToWrap(wrap, targetBook[0], pageNum);
      updateTransButtons();
      return true;
    } finally {
      if (translatingKeys.get(k) === task) translatingKeys.delete(k);
    }
  })();
  translatingKeys.set(k, task);
  return await task;
}

function scheduleIdlePrefetch(gen, targetBook, nextPg, delayMs) {
  if (!autoTranslate || activeVariant || book !== targetBook || gen !== autoTransGen) return;
  while (nextPg <= targetBook[2] && pageTranslations.has(transKey(targetBook[0], nextPg))) {
    nextPg++;
  }
  if (nextPg > targetBook[2]) return;
  autoTransTimer = setTimeout(async () => {
    autoTransTimer = null;
    if (!autoTranslate || activeVariant || book !== targetBook || gen !== autoTransGen) return;
    if (autoTransBusy) {
      autoTransNeedsRestart = true;
      return;
    }
    autoTransBusy = true;
    let failed = false;
    try {
      await translatePageSilent(targetBook, nextPg, false);
    } catch {
      failed = true;
    } finally {
      autoTransBusy = false;
    }
    if (autoTransNeedsRestart && autoTranslate && !activeVariant && book) {
      autoTransNeedsRestart = false;
      pumpAutoTranslate(autoTransGen, book);
      return;
    }
    if (!failed && autoTranslate && !activeVariant && book === targetBook && gen === autoTransGen) {
      scheduleIdlePrefetch(gen, targetBook, nextPg + 1, 350);
    }
  }, delayMs);
}

async function pumpAutoTranslate(gen, targetBook) {
  if (!autoTranslate || activeVariant || book !== targetBook || gen !== autoTransGen) return;
  if (autoTransBusy) {
    autoTransNeedsRestart = true;
    const pages = getVisiblePages();
    if (pages.some((p) => !pageTranslations.has(transKey(targetBook[0], p)))) {
      setTransStatus("自动翻译中…");
    }
    return;
  }

  const pages = getVisiblePages();
  const pending = pages.filter((p) => !pageTranslations.has(transKey(targetBook[0], p)));
  let hadError = false;
  if (pending.length) {
    autoTransBusy = true;
    setTransStatus("自动翻译中…");
    try {
      for (const p of pending) {
        if (!autoTranslate || activeVariant || book !== targetBook || gen !== autoTransGen) return;
        await translatePageSilent(targetBook, p, false);
      }
      if (gen === autoTransGen && !autoTransNeedsRestart) {
        setTransStatus("已翻译", 2200);
      }
    } catch (err) {
      hadError = true;
      if (gen === autoTransGen && !autoTransNeedsRestart) {
        setTransStatus("翻译失败：" + err.message, 4500);
      }
    } finally {
      autoTransBusy = false;
    }
  }

  if (autoTransNeedsRestart && autoTranslate && !activeVariant && book) {
    autoTransNeedsRestart = false;
    pumpAutoTranslate(autoTransGen, book);
    return;
  }
  if (!hadError && autoTranslate && !activeVariant && book === targetBook && gen === autoTransGen) {
    scheduleIdlePrefetch(gen, targetBook, pages[pages.length - 1] + 1, 800);
  }
}

function ensureAutoTranslateForVisible(immediate = false) {
  cancelAutoTranslateQueue();
  if (!autoTranslate || activeVariant || !book) return;
  const gen = autoTransGen;
  const targetBook = book;
  if (immediate) {
    pumpAutoTranslate(gen, targetBook);
  } else {
    autoTransTimer = setTimeout(() => {
      autoTransTimer = null;
      pumpAutoTranslate(gen, targetBook);
    }, 450);
  }
}

async function runTranslate(force = false) {
  if (!book) return;
  const targetBook = book;
  const pages = getVisiblePages();
  $("translatePageBtn").disabled = true;
  $("retranslateBtn").disabled = true;
  setTransStatus(force ? "重译中…" : "翻译中…");
  try {
    for (const i of pages) {
      await translatePageSilent(targetBook, i, force);
      if (book !== targetBook) return;
    }
    showTranslation = true;
    for (const wrap of $("pages").querySelectorAll(".pageWrap")) {
      applyTranslationToWrap(wrap, targetBook[0], Number(wrap.dataset.page));
    }
    updateTransButtons();
    setTransStatus("已翻译", 2200);
  } catch (e) {
    setTransStatus("翻译失败：" + e.message, 4500);
  } finally {
    $("translatePageBtn").disabled = false;
    $("retranslateBtn").disabled = false;
  }
}

function setTransMode(mode) {
  opts.transMode = mode === "panel" ? "panel" : "bubble";
  store.opts = JSON.stringify(opts);
  if (book) {
    for (const wrap of $("pages").querySelectorAll(".pageWrap")) {
      applyTranslationToWrap(wrap, book[0], Number(wrap.dataset.page));
    }
  }
  updateTransButtons();
}

$("translatePageBtn").onclick = () => runTranslate(false);
$("autoTranslateBtn").onclick = () => {
  if (!book) return;
  autoTranslate = !autoTranslate;
  if (autoTranslate) {
    showTranslation = true;
    updateTransButtons();
    ensureAutoTranslateForVisible(true);
  } else {
    cancelAutoTranslateQueue();
    setTransStatus("已关闭自动翻译", 2000);
    updateTransButtons();
  }
};
$("retranslateBtn").onclick = () => runTranslate(true);
$("toggleTrans").onclick = () => {
  showTranslation = !showTranslation;
  if (book) {
    for (const wrap of $("pages").querySelectorAll(".pageWrap")) {
      applyTranslationToWrap(wrap, book[0], Number(wrap.dataset.page));
    }
  }
  updateTransButtons();
};
$("transModeBtn").onclick = () => setTransMode(getTransMode() === "panel" ? "bubble" : "panel");
$("closeTransPanel").onclick = () => setTransMode("bubble");
$("transModeSelect").onchange = () => setTransMode($("transModeSelect").value);
$("transOpacity").oninput = () => {
  opts.transOpacity = Number($("transOpacity").value);
  store.opts = JSON.stringify(opts);
  if (book) {
    for (const layer of $("pages").querySelectorAll(".transLayer")) {
      layer.style.setProperty("--trans-opacity", String(getTransOpacity() / 100));
    }
  }
};

function preloadAround(key, total, currentStart, currentEnd) {
  const targets = [];
  for (let i = currentEnd + 1; i <= Math.min(total, currentEnd + 5); i++) {
    targets.push(i);
  }
  if (currentStart > 1) targets.push(currentStart - 1);
  for (const i of targets) {
    const url = pageImgUrl(key, i);
    if (preloadPool.has(url)) continue;
    const pre = new Image();
    pre.decoding = "async";
    pre.src = url;
    preloadPool.set(url, pre);
    if (preloadPool.size > 18) {
      const oldest = preloadPool.keys().next().value;
      preloadPool.delete(oldest);
    }
  }
}

function updateBookmarkButton() {
  if (!book) return;
  const exists = currentBookmarks.some((bm) => bm.page === page);
  $("bookmarkBtn").textContent = exists ? "★ 已标记" : "☆ 书签";
  $("bookmarkBtn").classList.toggle("active", exists);
}

async function loadBookmarks(bookKey) {
  try {
    const res = await request("/bookmarks/" + bookKey);
    if (book && book[0] === bookKey) {
      currentBookmarks = res.bookmarks || [];
      updateBookmarkButton();
    }
  } catch {
    currentBookmarks = [];
  }
}

$("bookmarkBtn").onclick = async () => {
  if (!book) return;
  const exists = currentBookmarks.some((bm) => bm.page === page);
  try {
    const res = await request("/bookmarks/" + book[0], {
      action: exists ? "remove" : "add",
      page,
      note: "",
    });
    currentBookmarks = res.bookmarks || [];
    updateBookmarkButton();
  } catch (e) {
    alert(e.message);
  }
};

function renderBookmarksList() {
  const list = $("bookmarksList");
  list.replaceChildren();
  if (!currentBookmarks.length) {
    list.append(make("p", "empty", "还没有页内书签。阅读时点击顶部「☆ 书签」即可添加。"));
    return;
  }
  for (const bm of currentBookmarks) {
    const row = document.createElement("div");
    const label = make("strong", "", `第 ${bm.page} 页${bm.note ? " · " + bm.note : ""}`);
    const jump = make("button", "", "跳转");
    jump.onclick = () => {
      $("bookmarksDialog").close();
      show(bm.page);
    };
    const del = make("button", "dangerBtn", "删除");
    del.onclick = async () => {
      const res = await request("/bookmarks/" + book[0], { action: "remove", page: bm.page });
      currentBookmarks = res.bookmarks || [];
      updateBookmarkButton();
      renderBookmarksList();
    };
    row.append(label, jump, del);
    list.append(row);
  }
}

$("bookmarkListBtn").onclick = () => {
  renderBookmarksList();
  $("bookmarksDialog").showModal();
};
$("closeBookmarks").onclick = () => $("bookmarksDialog").close();

function cleanupWebtoonObserver() {
  if (webtoonObserver) {
    webtoonObserver.disconnect();
    webtoonObserver = null;
  }
}

function updateReaderToggles() {
  $("webtoon").classList.toggle("active", !!opts.webtoon);
  $("fit").classList.toggle("active", !!opts.fit);
  $("spread").classList.toggle("active", !!opts.spread);
  $("rtl").classList.toggle("active", !!opts.rtl);
  $("offset").classList.toggle("active", !!opts.offset);
  $("offset").hidden = !opts.spread || !!opts.webtoon;
  $("spread").hidden = !!opts.webtoon;
  $("rtl").hidden = !!opts.webtoon;
  $("fit").hidden = !!opts.webtoon;
}

/* Upload button */
$("uploadBtn").onclick = () => $("uploadInput").click();
$("uploadInput").onchange = async () => {
  const file = $("uploadInput").files?.[0];
  $("uploadInput").value = "";
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  $("uploadBtn").disabled = true;
  $("uploadBtn").textContent = "上传中…";
  try {
    const resp = await fetch("/upload", {
      method: "POST",
      headers: { "X-Moyu": "1" },
      body: form,
    });
    const j = await resp.json();
    if (!resp.ok) throw Error(j.error || "上传失败");
    items = [];
    $("grid").replaceChildren();
    await poll(++epoch);
  } catch (err) {
    alert(err.message);
  } finally {
    $("uploadBtn").disabled = false;
    $("uploadBtn").textContent = "↑ 上传";
  }
};

/* Display panel: brightness, warmth, zoom, auto-turn, pre-translate */
function applyDisplaySettings() {
  const br = Number(opts.bright ?? 100);
  const warm = Number(opts.warm ?? 0);
  const zoom = Number(opts.zoom ?? 100);
  const op = getTransOpacity();
  $("brRange").value = String(br);
  $("warmRange").value = String(warm);
  $("zoomRange").value = String(zoom);
  $("transOpacity").value = String(op);
  $("transModeSelect").value = getTransMode();
  if ($("imgQuality")) $("imgQuality").value = opts.imgQuality === "orig" ? "orig" : "fast";
  $("stage").style.setProperty("--reader-bright", String(br / 100));
  $("stage").style.setProperty("--reader-warm", String(warm / 100));
  $("stage").style.setProperty("--reader-zoom", String(zoom));
  $("pages").classList.toggle("zoomed", zoom !== 100);
}

function stopAutoTurn() {
  if (autoTurnTimer) {
    clearInterval(autoTurnTimer);
    autoTurnTimer = null;
  }
}

function startAutoTurn() {
  stopAutoTurn();
  const sec = Number($("autoTurn").value);
  if (!sec || !book) return;
  autoTurnTimer = setInterval(() => {
    if (!book || $("next").disabled) {
      stopAutoTurn();
      $("autoTurn").value = "0";
      return;
    }
    turn(1);
  }, sec * 1000);
}

$("displayBtn").onclick = () => {
  $("readerPanel").hidden = !$("readerPanel").hidden;
  $("displayBtn").classList.toggle("active", !$("readerPanel").hidden);
};
$("brRange").oninput = () => {
  opts.bright = Number($("brRange").value);
  store.opts = JSON.stringify(opts);
  applyDisplaySettings();
};
$("warmRange").oninput = () => {
  opts.warm = Number($("warmRange").value);
  store.opts = JSON.stringify(opts);
  applyDisplaySettings();
};
$("zoomRange").oninput = () => {
  opts.zoom = Number($("zoomRange").value);
  store.opts = JSON.stringify(opts);
  applyDisplaySettings();
};
if ($("imgQuality")) {
  $("imgQuality").onchange = () => {
    opts.imgQuality = $("imgQuality").value === "orig" ? "orig" : "fast";
    store.opts = JSON.stringify(opts);
    preloadPool.clear();
    if (book) show(page);
  };
}
$("autoTurn").onchange = startAutoTurn;
$("resetDisplay").onclick = () => {
  opts.bright = 100;
  opts.warm = 0;
  opts.zoom = 100;
  store.opts = JSON.stringify(opts);
  applyDisplaySettings();
};

function toggleReaderChrome(force) {
  const el = $("reader");
  if (!el) return;
  const hide = typeof force === "boolean" ? force : !el.classList.contains("chromeHidden");
  el.classList.toggle("chromeHidden", hide);
}

function promptJumpPage() {
  if (!book) return;
  const total = currentBookTotal();
  if (!total) return;
  const raw = prompt(`跳转到指定页码（1 - ${total}）：`, String(page));
  if (raw === null) return;
  const target = parseInt(raw.trim(), 10);
  if (!Number.isFinite(target) || target < 1 || target > total) {
    setTransStatus(`页码需在 1 - ${total} 之间`, 2500);
    return;
  }
  show(target);
}

if ($("num")) $("num").onclick = promptJumpPage;
if ($("shortcutsBtn")) $("shortcutsBtn").onclick = () => $("shortcutsDialog")?.showModal();
if ($("closeShortcuts")) $("closeShortcuts").onclick = () => $("shortcutsDialog")?.close();

function openBook(b, n, forceLang = null) {
  $("back").textContent = detail ? "‹ 详情" : "‹ 返回书库";
  if ($("toDetailBtn")) $("toDetailBtn").hidden = !!detail;
  book = b;
  const readyVars = getReadyBakedVariants(b[0]);
  if (forceLang !== null) {
    activeVariant = forceLang && readyVars.some((v) => v.lang === forceLang) ? forceLang : "";
  } else {
    const saved = getStoredBookLang(b[0]);
    activeVariant = saved && readyVars.some((v) => v.lang === saved) ? saved : "";
  }
  peekOriginalPages.clear();
  autoTranslate = false;
  translatingKeys.clear();
  setTransStatus("");
  $("transPanel").hidden = true;
  currentBookmarks = [];
  $("title").textContent = info(b).title;
  $("range").max = currentBookTotal();
  $("reader").hidden = false;
  $("reader").classList.remove("chromeHidden");
  $("readerPanel").hidden = true;
  $("displayBtn").classList.remove("active");
  document.body.style.overflow = "hidden";
  applyDisplaySettings();
  updateReaderToggles();
  history.pushState({ reading: true }, "", "#read");
  loadBookmarks(b[0]);
  show(n || progress[b[0]]?.page || 1);
}

function closeBook() {
  if (!book) return;
  flushProgress(false);
  stopAutoTurn();
  $("autoTurn").value = "0";
  cleanupWebtoonObserver();
  autoTranslate = false;
  cancelAutoTranslateQueue();
  translatingKeys.clear();
  peekOriginalPages.clear();
  activeVariant = "";
  preloadPool.clear();
  setTransStatus("");
  $("transPanel").hidden = true;
  book = null;
  $("reader").hidden = true;
  $("reader").classList.remove("chromeHidden");
  document.body.style.overflow = "";
  $("pages").replaceChildren();
  if ($("variantEditDialog")?.open) $("variantEditDialog").close();
  if ($("shortcutsDialog")?.open) $("shortcutsDialog").close();
  if (document.fullscreenElement) document.exitFullscreen();
  draw();
}

window.onpopstate = () => {
  if (book) {
    closeBook();
    if (detail) {
      $("details").hidden = false;
      if (!detailHydrated) {
        hydrateDetailView(detail);
      } else {
        paintDetail();
        refreshDetailVariants();
      }
      window.scrollTo(0, detailOffset);
    }
  } else if (detail) {
    closeDetail();
  }
};
$("back").onclick = () => history.back();
if ($("toDetailBtn")) {
  $("toDetailBtn").onclick = () => {
    if (!book || detail) return;
    const cur = book;
    listOffset = scrollY;
    detailOffset = 0;
    closeBook();
    detail = cur;
    const savedLang = getStoredBookLang(cur[0]);
    const bakedVars = getBookVariants(cur[0]).filter((v) => v.render_mode !== "bubble");
    selectedDetailLang = bakedVars.some((v) => v.lang === savedLang) ? savedLang : "";
    history.replaceState({ detail: true }, "", "#details");
    $("browse").hidden = true;
    $("details").hidden = false;
    hydrateDetailView(cur);
    window.scrollTo(0, 0);
  };
}

function showWebtoon(n) {
  cleanupWebtoonObserver();
  peekOriginalPages.clear();
  const key = book[0];
  const total = currentBookTotal();
  page = Math.max(1, Math.min(n, total));
  $("range").value = page;
  $("num").textContent = page + " / " + total;
  $("prev").disabled = page === 1;
  $("next").disabled = page === total;
  updateBookmarkButton();
  updateTransButtons();

  const container = $("pages");
  container.replaceChildren();
  container.className = "webtoon";

  const frag = document.createDocumentFragment();
  for (let i = 1; i <= total; i++) {
    const wrap = make("div", "pageWrap");
    wrap.dataset.page = String(i);
    const img = new Image();
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = "第 " + i + " 页";
    img.dataset.src = pageImgUrl(key, i);
    if (Math.abs(i - page) <= 4) img.src = img.dataset.src;
    const layer = make("div", "transLayer");
    wrap.append(img, layer);
    if (pageTranslations.has(transKey(key, i))) {
      applyTranslationToWrap(wrap, key, i);
    }
    frag.append(wrap);
  }
  container.append(frag);

  webtoonObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const wrap = entry.target;
        const pNum = Number(wrap.dataset.page);
        const img = wrap.querySelector("img");
        if (img && !img.src && img.dataset.src) img.src = img.dataset.src;
        if (entry.intersectionRatio >= 0.4) {
          page = pNum;
          $("range").value = page;
          $("num").textContent = page + " / " + total;
          $("prev").disabled = page === 1;
          $("next").disabled = page === total;
          saveProgress(key, page);
          updateBookmarkButton();
          updateTransButtons();
          if (!activeVariant) ensureAutoTranslateForVisible();
        }
      }
    },
    { root: $("stage"), threshold: [0.01, 0.4] }
  );
  for (const wrap of container.querySelectorAll(".pageWrap")) {
    webtoonObserver.observe(wrap);
  }
  const target = container.querySelector(`.pageWrap[data-page="${page}"]`);
  if (target) target.scrollIntoView({ behavior: "instant", block: "start" });
}

function show(n) {
  if (!book) return;
  if (opts.webtoon) {
    showWebtoon(n);
    return;
  }
  cleanupWebtoonObserver();
  peekOriginalPages.clear();
  const key = book[0];
  const total = currentBookTotal();
  page = Math.max(1, Math.min(n, total));
  const pages = getVisiblePages();
  const end = pages[pages.length - 1];
  $("range").value = page;
  $("num").textContent = page + (end > page ? "–" + end : "") + " / " + total;
  $("prev").disabled = page === 1;
  $("next").disabled = end === total;

  const container = $("pages");
  container.replaceChildren();
  container.className = (opts.fit ? "wide " : "") + (end > page ? "two " : "") + (opts.rtl ? "reverse" : "");
  $("stage").scrollTop = 0;

  for (const i of pages) {
    const wrap = make("div", "pageWrap");
    wrap.dataset.page = String(i);
    const img = new Image();
    img.alt = "加载第 " + i + " 页…";
    const layer = make("div", "transLayer");
    img.onload = () => {
      if (container.contains(wrap) && i === page) {
        saveProgress(key, page);
      }
    };
    img.onerror = () => {
      if (!container.contains(wrap)) return;
      const retry = make("button", "", "读取失败，点此重试");
      retry.onclick = (e) => {
        e.stopPropagation();
        poll(epoch)
          .then(() => show(page))
          .catch((err) => ($("msg").textContent = err.message));
      };
      wrap.replaceChildren(retry);
    };
    img.src = pageImgUrl(key, i);
    wrap.append(img, layer);
    if (pageTranslations.has(transKey(key, i))) {
      applyTranslationToWrap(wrap, key, i);
    }
    container.append(wrap);
  }
  preloadAround(key, total, page, end);
  updateBookmarkButton();
  updateTransButtons();
  if (!activeVariant) ensureAutoTranslateForVisible();
}

function turn(delta) {
  if (!book) return;
  if (delta > 0 && $("next").disabled) return;
  if (opts.webtoon) {
    show(page + delta);
    return;
  }
  let step = 1;
  if (opts.spread) {
    if (delta > 0) step = opts.offset && page === 1 ? 1 : 2;
    else step = opts.offset && page === 2 ? 1 : 2;
  }
  show(page + delta * step);
}

function side(delta) {
  turn(opts.rtl ? -delta : delta);
}

$("prev").onclick = () => turn(-1);
$("next").onclick = () => turn(1);
$("range").oninput = (e) => show(+e.target.value);

for (const k of ["fit", "spread", "rtl", "offset", "webtoon"]) {
  $(k).onclick = () => {
    opts[k] = !opts[k];
    store.opts = JSON.stringify(opts);
    updateReaderToggles();
    show(page);
  };
}

$("full").onclick = () =>
  document.fullscreenElement ? document.exitFullscreen() : $("reader").requestFullscreen?.();
if (!$("reader").requestFullscreen) $("full").hidden = true;

let start = null;
let last = 0;
const stage = $("stage");

stage.onclick = (e) => {
  if (e.target.closest(".transBubble, .transPin")) return;
  if (opts.webtoon) {
    if (Date.now() - last > 300) toggleReaderChrome();
    return;
  }
  if (Date.now() - last <= 350) return;
  const ratio = e.clientX / (innerWidth || 1);
  if (ratio >= 0.38 && ratio <= 0.62) {
    toggleReaderChrome();
  } else {
    side(ratio < 0.5 ? -1 : 1);
  }
};
stage.ontouchstart = (e) => {
  start = e.touches.length === 1 ? e.touches[0] : null;
};
stage.ontouchend = (e) => {
  if (opts.webtoon || !start || visualViewport.scale > 1) return;
  const t = e.changedTouches[0];
  const dx = t.clientX - start.clientX;
  if (Math.abs(dx) > 55 && Math.abs(dx) > Math.abs(t.clientY - start.clientY) * 1.5) {
    last = Date.now();
    side(dx < 0 ? 1 : -1);
  }
};
stage.onwheel = (e) => {
  if (opts.webtoon) return;
  if (
    !e.ctrlKey &&
    Math.abs(e.deltaY) > 20 &&
    Date.now() - last > 330 &&
    (e.deltaY > 0
      ? stage.scrollTop + stage.clientHeight >= stage.scrollHeight - 1
      : stage.scrollTop <= 0)
  ) {
    e.preventDefault();
    last = Date.now();
    turn(Math.sign(e.deltaY));
  }
};

document.onkeydown = (e) => {
  if (!book) {
    if (e.key === "Escape" && detail && !document.querySelector("dialog[open]")) history.back();
    return;
  }
  const sd = $("shortcutsDialog");
  const openDlg = document.querySelector("dialog[open]");
  if (e.key === "Escape") {
    if (openDlg) return;
    if (!document.fullscreenElement) history.back();
    return;
  }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
  if (e.key === "?") {
    if (sd) {
      e.preventDefault();
      if (sd.open) sd.close();
      else if (!openDlg) sd.showModal();
    }
    return;
  }
  if (openDlg) return;
  const low = e.key.toLowerCase();
  if (low === "o") {
    if (activeVariant) togglePeekOriginal();
    return;
  }
  if (low === "g") {
    e.preventDefault();
    promptJumpPage();
    return;
  }
  if (low === "h") {
    e.preventDefault();
    toggleReaderChrome();
    return;
  }
  if (low === "f") {
    e.preventDefault();
    $("full").click();
    return;
  }
  if (low === "b") {
    e.preventDefault();
    $("bookmarkBtn").click();
    return;
  }
  if (low === "t") {
    e.preventDefault();
    if (!activeVariant) runTranslate(false);
    return;
  }
  if (["ArrowLeft", "ArrowRight", "PageDown", "PageUp", " "].includes(e.key)) {
    e.preventDefault();
    if (e.key.startsWith("Arrow")) side(e.key === "ArrowLeft" ? -1 : 1);
    else turn(e.key === "PageUp" ? -1 : 1);
  }
};

if (["#read", "#details"].includes(location.hash)) history.replaceState(null, "", "/");

/* Theme & Account Management */
let dirty = false;
let editing = false;
let doc = null;
let entry = null;
let pg = 1;
let saving = false;

function theme(dark) {
  document.documentElement.classList.toggle("dark", dark);
  $("theme").textContent = dark ? "☀ 白天" : "☾ 夜间";
}

theme(store.theme ? store.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches);
$("theme").onclick = () => {
  const dark = !document.documentElement.classList.contains("dark");
  theme(dark);
  store.theme = dark ? "dark" : "light";
};

$("reveal").onclick = () => {
  const p = $("secret");
  p.type = p.type === "text" ? "password" : "text";
  $("reveal").textContent = p.type === "text" ? "隐藏" : "显示";
};

$("site").value = store.lastUser || "";

function syncSavedForProto() {
  const sel = $("saved");
  if (!sel || !me) return;
  const list =
    activeProto === "local"
      ? []
      : (me.history || []).filter((x) => detectProtoFromPath(x.path) === activeProto);
  sel.replaceChildren(new Option("选择历史连接", ""));
  for (const x of list) {
    const label = x.login ? `${x.saved ? "● " : ""}${x.login} · ${x.path}` : x.path;
    sel.add(new Option(label, x.id));
  }
  $("savedBox").hidden = !list.length;
  $("forget").disabled = true;
}

function connections() {
  const remoteHist = (me?.history || []).filter(
    (x) => detectProtoFromPath(x.path) !== "local"
  );
  let defaultProto = me?.local_roots?.length ? "local" : "smb";
  if (remoteHist.length && !me?.local_roots?.length) {
    defaultProto = detectProtoFromPath(remoteHist[0].path);
  }
  setProtocol(defaultProto, true);
  if (defaultProto !== "local" && remoteHist.length) {
    const match = remoteHist[0];
    $("saved").value = String(match.id);
    $("saved").onchange();
  }
}

$("saved").onchange = () => {
  const rec = (me?.history || []).find((x) => x.id === $("saved").value * 1);
  $("forget").disabled = !rec;
  if (rec) {
    $("path").value = rec.path.startsWith("local://") ? rec.path.slice(8) : rec.path;
    $("user").value = rec.login || "";
    $("pw").value = "";
    $("pw").placeholder = rec.saved ? "已保存，留空使用" : activeProto === "webdav" ? "匿名可留空" : "输入账号密码";
    $("savepw").checked = !!rec.saved;
  }
  $("remember").checked = true;
};

$("path").oninput = $("user").oninput = () => {
  if (activeProto !== "local") {
    $("pw").placeholder = activeProto === "webdav" ? "匿名可留空" : "输入账号密码";
    $("savepw").checked = false;
    $("pw").value = "";
  }
};
$("savepw").onchange = () => {
  if ($("savepw").checked) $("remember").checked = true;
};
$("remember").onchange = () => {
  if (!$("remember").checked) $("savepw").checked = false;
};
$("forget").onclick = async () => {
  if (confirm("删除此连接及保存的密码？")) {
    me = await request("/forget", { id: +$("saved").value });
    connections();
  }
};

function syncSpaceSwitch() {
  const pm = !!me?.private_mode;
  $("spaceSwitchArea").hidden = !pm;
  if (!pm) spaceScope = "all";
  $("spaceAllBtn").classList.toggle("selected", spaceScope === "all");
  $("spacePrivBtn").classList.toggle("selected", spaceScope === "private");
}

$("spaceAllBtn").onclick = () => {
  spaceScope = "all";
  limit = 60;
  syncSpaceSwitch();
  draw();
};
$("spacePrivBtn").onclick = () => {
  spaceScope = "private";
  limit = 60;
  syncSpaceSwitch();
  draw();
};

function syncSaveLibPrivate() {
  const show =
    $("saveLib").checked &&
    $("saveLibScope").value === "personal" &&
    !!me?.private_mode;
  $("saveLibPrivateWrap").hidden = !show;
  if (!show) $("saveLibPrivate").checked = false;
}

function syncPrivateControls() {
  const pm = !!me?.private_mode;
  $("exportPrivateWrap").hidden = !pm;
  $("clearPrivPw").hidden = !pm;
  $("spaceBanner").hidden = !pm;
  $("whoSpaceBadge").hidden = !pm;
  if (!pm) {
    $("exportPrivate").checked = false;
  }
  syncSaveLibPrivate();
  syncSpaceSwitch();
  syncLibFormFields();
}

async function switchLibrary(item) {
  if (!item) return;
  flushProgress(false);
  try {
    $("msg").textContent = "";
    me = await request("/connect", { library_id: item.id });
    if (!me?.private_mode && !item.is_private) {
      store["lastLib:" + me.name] = String(item.id);
    }
    closeDetail();
    resetLibrary();
    progress = me.lib_private ? {} : JSON.parse(store["progress:" + me.name] || "{}");
    items = [];
    syncPrivateControls();
    renderQuickLibraries();
    renderLibrarySwitcher();
    await poll(++epoch);
  } catch (err) {
    if (!$("welcome").hidden) $("msg").textContent = err.message;
    else alert(err.message);
  }
}

function getDisplayLibraries() {
  const real = me?.libraries || [];
  const hasReady = real.some((x) => x.exists !== false);
  const out = [];
  if (hasReady) {
    out.push({
      id: "virtual:all",
      name: "全部书库",
      protocol: "all",
      path: "聚合查看所有已就绪书库",
      is_private: false,
      exists: true,
      virtual: true,
    });
  }
  return out.concat(real);
}

function formatLibSubpath(item) {
  if (item.virtual) return item.path;
  if (item.protocol === "local") {
    const parts = (item.path || "").replace(/\\/g, "/").split("/").filter(Boolean);
    if (parts.length > 2) return ".../" + parts.slice(-2).join("/");
  }
  return item.path;
}

function syncManualPanel() {
  const hasQuick = getDisplayLibraries().length > 0;
  $("manualToggle").hidden = !hasQuick;
  const showManual = !hasQuick || manualOpen;
  $("manualConnectPanel").hidden = !showManual;
  $("manualToggle").textContent = manualOpen
    ? "▴ 收起手动连接"
    : "＋ 手动连接其他存储（SMB / 本地 / WebDAV）";
}

$("manualToggle").onclick = () => {
  manualOpen = !manualOpen;
  syncManualPanel();
};

function renderQuickLibraries() {
  const box = $("quickLibs");
  box.replaceChildren();
  const list = getDisplayLibraries();
  if (!list.length) {
    box.hidden = true;
    syncManualPanel();
    return;
  }
  box.hidden = false;
  for (const item of list) {
    const hasReady = item.exists !== false;
    const faultCount = Number(item.fault_count || 0);
    const cls =
      "quickLibBtn" +
      (item.is_private ? " isPrivate" : "") +
      (item.virtual ? " virtualLibBtn" : "") +
      (faultCount > 0 && hasReady ? " hasFault" : "");
    const btn = make("button", cls);
    btn.type = "button";
    btn.disabled = !hasReady;
    const tag = item.virtual
      ? "聚合"
      : item.is_private
      ? "独立"
      : item.source_count > 1
      ? `${item.source_count}源`
      : item.protocol.toUpperCase();
    const badgeLabel = !hasReady
      ? "未就绪"
      : faultCount > 0
      ? `${faultCount}异常`
      : tag;
    const head = make("span", "quickLibHead");
    head.append(
      make("span", "libName", item.name),
      make("span", "libBadge" + (faultCount > 0 ? " faultBadge" : ""), badgeLabel)
    );
    const subText =
      !item.virtual && item.source_count > 1
        ? `${item.ready_count || 0}/${item.source_count} 个存储源就绪`
        : formatLibSubpath(item);
    btn.append(head, make("span", "quickLibPath", subText));
    btn.title = item.path;
    btn.onclick = () => switchLibrary(item);
    box.append(btn);
  }
  syncManualPanel();
}

function renderLibrarySwitcher() {
  const area = $("libSwitchArea");
  const box = $("libSwitchList");
  box.replaceChildren();
  const list = getDisplayLibraries();
  area.hidden = false;
  if (!list.length) return;
  for (const item of list) {
    const hasReady = item.exists !== false;
    const faultCount = Number(item.fault_count || 0);
    const active = me?.library_id != null && String(me.library_id) === String(item.id);
    const cls =
      (active ? "selected " : "") +
      (item.is_private ? "isPrivate " : "") +
      (item.virtual ? "virtualLibBtn" : "");
    const btn = make("button", cls.trim());
    btn.type = "button";
    btn.disabled = !hasReady;
    const label = make("span", "shelfLabel", item.name);
    const badgeText = !hasReady
      ? "未就绪"
      : faultCount > 0
      ? `${faultCount}异常`
      : item.virtual
      ? item.is_private
        ? "独立"
        : ""
      : item.is_private
      ? "独立"
      : item.source_count > 1
      ? `${item.source_count}源`
      : item.protocol === "local"
      ? ""
      : item.protocol === "webdav"
      ? "DAV"
      : item.protocol.toUpperCase();
    btn.append(label);
    if (badgeText) {
      btn.append(make("span", "number" + (faultCount > 0 || !hasReady ? " faultBadgeText" : ""), badgeText));
    }
    btn.title = item.path;
    btn.onclick = () => {
      if (!active) switchLibrary(item);
    };
    box.append(btn);
  }
}

$("saveLib").onchange = () => {
  const show = $("saveLib").checked;
  $("saveLibName").hidden = !show;
  $("saveLibScope").hidden = !show;
  syncSaveLibPrivate();
};
$("saveLibScope").onchange = syncSaveLibPrivate;

async function enter(a, autoConnect = false) {
  me = a;
  store.lastUser = a.name;
  progress = a.lib_private ? {} : JSON.parse(store["progress:" + a.name] || "{}");
  $("gate").hidden = true;
  $("login").hidden = false;
  $("profile").hidden = false;
  $("profile").textContent = a.admin ? "管理中心" : "账号与书库";
  $("secret").value = "";
  spaceScope = "all";
  manualOpen = false;
  updateHeaderState();
  syncPrivateControls();
  renderLocalRootChips();
  renderQuickLibraries();
  renderLibrarySwitcher();
  connections();
  if (a.connected) {
    await poll(++epoch);
    return;
  }
  if (autoConnect) {
    const ready = getDisplayLibraries().filter((x) => x.exists !== false);
    let target = null;
    if (!a.private_mode) {
      const lastId = store["lastLib:" + a.name];
      if (lastId) target = ready.find((x) => String(x.id) === lastId) || null;
    }
    if (!target) target = ready.find((x) => x.id === "virtual:all") || ready[0] || null;
    if (target) await switchLibrary(target);
  }
}

$("gate").onsubmit = async (e) => {
  e.preventDefault();
  $("enter").disabled = true;
  try {
    await enter(
      await request("/signin", {
        name: $("site").value.trim(),
        pw: $("secret").value,
        keep: $("keep").checked,
      }),
      true
    );
  } catch (err) {
    $("err").textContent = err.message;
  } finally {
    $("enter").disabled = false;
  }
};

let onnxPollTimer = null;

function stopOnnxPoll() {
  if (onnxPollTimer) {
    clearTimeout(onnxPollTimer);
    onnxPollTimer = null;
  }
}
$("settings")?.addEventListener("close", stopOnnxPoll);

function renderFontSelect(fonts, selected) {
  availableFonts = Array.isArray(fonts) ? fonts : [];
  const sel = $("trFontSelect");
  if (!sel) return;
  sel.replaceChildren(new Option("自动（优先自定义字体，否则内置霞鹜漫黑）", ""));
  for (const f of availableFonts) {
    sel.add(new Option(`${f.label}（${f.size_mb} MB）`, f.name));
  }
  sel.value = selected && availableFonts.some((f) => f.name === selected) ? selected : "";
  syncFontDeleteBtn();
}

function syncFontDeleteBtn() {
  const cur = $("trFontSelect")?.value || "";
  const hit = availableFonts.find((f) => f.name === cur);
  if ($("trDeleteFontBtn")) $("trDeleteFontBtn").hidden = !hit || !!hit.builtin;
}

function renderOnnxModelStatus(status) {
  const list = $("trOnnxModelList");
  const prog = $("trDownloadProgress");
  const dlBtn = $("trDownloadModelsBtn");
  const delBtn = $("trDeleteModelsBtn");
  if (!list || !status) return;

  lastLamaReady = !!status.lama_ready;
  list.replaceChildren();
  const groups = status.groups || {};
  let anyUserDownloaded = false;
  let missingRequired = false;

  if (!status.runtime_available) {
    list.append(
      make(
        "small",
        "onnxWarn",
        "当前环境未安装 ONNX Runtime 运行库（onnxruntime / numpy），请检查镜像版本。"
      )
    );
  }

  const dl = status.download || {};
  for (const key of ["detector", "charspot_nano", "charspot_small", "ppocrv5", "lama"]) {
    const g = groups[key];
    if (!g) continue;
    if (g.user_downloaded) anyUserDownloaded = true;
    if (g.required_for_mode && !g.ready) missingRequired = true;

    const row = make("div", "onnxModelRow");
    const info = make("div", "onnxModelInfo");
    info.append(
      make("strong", "", `${g.label}（${g.size_mb} MB）`),
      make("small", "", g.detail || "")
    );
    const right = make("div", "onnxModelRight");
    const pillText = g.loaded
      ? "已加载"
      : g.builtin
        ? "已内置"
        : g.ready
          ? "已下载"
          : g.optional
            ? "可选"
            : "待下载";
    const pillCls = g.ready
      ? "metaPill okPill"
      : g.required_for_mode
        ? "metaPill accentPill"
        : "metaPill";
    right.append(make("span", pillCls, pillText));
    if (!g.ready && status.runtime_available) {
      const btn = make("button", "ghostBtn miniBtn", "下载");
      btn.type = "button";
      btn.disabled = !!dl.active;
      btn.onclick = () => triggerModelDownload([key]);
      right.append(btn);
    }
    row.append(info, right);
    list.append(row);
  }

  if (dl.active) {
    const cur = dl.current_file ? `正在下载 ${dl.current_file}` : "准备下载…";
    prog.textContent = `${cur}（${dl.progress || 0}%）`;
    dlBtn.disabled = true;
    dlBtn.textContent = "下载中…";
    delBtn.hidden = true;
    if (!onnxPollTimer && $("settings")?.open) {
      onnxPollTimer = setTimeout(() => {
        onnxPollTimer = null;
        loadOnnxModelStatus();
      }, 1200);
    }
  } else {
    stopOnnxPoll();
    dlBtn.disabled = !status.runtime_available;
    dlBtn.textContent = missingRequired ? "一键补全所需模型" : "校验 / 补全模型";
    delBtn.hidden = !anyUserDownloaded;
    if (dl.error) {
      prog.textContent = `下载失败：${dl.error}`;
    } else if (status.ready) {
      prog.textContent = "基础识别模型已就绪，空闲 3 分钟自动释放内存；LaMa 仅在后台精译时按需加载。";
    } else {
      prog.textContent = "模型保存在 /var/lib/moyu/models/onnx（内置基础包只读）。";
    }
  }
}

async function triggerModelDownload(groups = null) {
  try {
    $("trDownloadModelsBtn").disabled = true;
    const body = {
      mode: $("trOnnxMode").value || "auto",
      charspot_tier: $("trCharspotTier").value || "auto",
      hf_endpoint: $("trHfEndpoint").value.trim(),
    };
    if (Array.isArray(groups) && groups.length) body.groups = groups;
    const status = await request("/translate/models/download", body);
    renderOnnxModelStatus(status);
    if (!onnxPollTimer) {
      onnxPollTimer = setTimeout(() => {
        onnxPollTimer = null;
        loadOnnxModelStatus();
      }, 800);
    }
  } catch (err) {
    $("trDownloadProgress").textContent = err.message;
    $("trDownloadModelsBtn").disabled = false;
  }
}

async function loadOnnxModelStatus() {
  if (!me?.admin) return;
  try {
    const mode = $("trOnnxMode").value || "auto";
    const tier = $("trCharspotTier").value || "auto";
    const status = await request(
      `/translate/models?mode=${encodeURIComponent(mode)}&charspot_tier=${encodeURIComponent(tier)}`
    );
    renderOnnxModelStatus(status);
  } catch (e) {
    $("trDownloadProgress").textContent = e.message;
  }
}

function syncTranslateFields() {
  const ocrEngine = $("trOcrEngine").value;
  const provider = $("trMtProvider").value;
  const isOnnx = ocrEngine === "onnx";
  const isVision = ocrEngine === "vision_llm";
  const isExternal = ocrEngine === "manga_translator";
  $("trOnnxFields").hidden = !isOnnx;
  $("trMangaFields").hidden = !isExternal;
  $("trLayer2Fields").hidden = isExternal;
  $("trMtProviderWrap").hidden = isExternal || isVision;
  $("trMtFields").hidden = isExternal || isVision || provider === "llm";
  $("trLlmFields").hidden = isExternal || (!isVision && provider !== "llm");
  $("trMtAppWrap").hidden = isExternal || isVision || provider !== "baidu";
  $("trMtKeyWrap").hidden =
    isExternal || isVision || provider === "google" || provider === "llm";
  if ($("trLlmHint")) {
    $("trLlmHint").textContent = isVision
      ? "视觉大模型直接看图完成全语种（西/法/德/俄/韩/泰等）识别与口语化翻译，同时支持实时气泡与后台 LaMa 精译；部分云端模型可能存在内容风控。"
      : "仅将第一层识别出的纯文本对白发送给大模型（不上传图片），适合更自然、口语化的漫画台词翻译。";
  }
  if (isOnnx && me?.admin) {
    loadOnnxModelStatus();
  } else {
    stopOnnxPoll();
  }
}

$("trOcrEngine").onchange = syncTranslateFields;
$("trOnnxMode").onchange = () => {
  if ($("trOcrEngine").value === "onnx" && me?.admin) loadOnnxModelStatus();
};
$("trCharspotTier").onchange = () => {
  if ($("trOcrEngine").value === "onnx" && me?.admin) loadOnnxModelStatus();
};
$("trMtProvider").onchange = syncTranslateFields;
$("trFontSelect").onchange = syncFontDeleteBtn;
$("trUploadFontBtn").onclick = () => $("trFontFile").click();
$("trFontFile").onchange = async () => {
  const file = $("trFontFile").files?.[0];
  $("trFontFile").value = "";
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  try {
    $("trUploadFontBtn").disabled = true;
    const res = await fetch("/translate/fonts/upload", {
      method: "POST",
      headers: { "X-Moyu": "1" },
      body: form,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "字体上传失败");
    renderFontSelect(data.fonts, data.selected);
    $("notice").textContent = `已上传并选中字体：${data.name}`;
  } catch (err) {
    $("notice").textContent = err.message;
  } finally {
    $("trUploadFontBtn").disabled = false;
  }
};
$("trDeleteFontBtn").onclick = async () => {
  const name = $("trFontSelect").value;
  if (!name || !confirm(`确认删除自定义字体「${name}」？`)) return;
  try {
    const res = await request("/translate/fonts/delete", { name });
    renderFontSelect(res.fonts, res.selected);
    $("notice").textContent = "已删除自定义字体。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};
$("trHfOfficial").onclick = () => {
  $("trHfEndpoint").value = "";
};
$("trHfMirror").onclick = () => {
  $("trHfEndpoint").value = "https://hf-mirror.com";
};
$("trDownloadModelsBtn").onclick = () => triggerModelDownload(null);
$("trDeleteModelsBtn").onclick = async () => {
  if (!confirm("确认删除所有用户下载的 ONNX 模型？（Docker 内置基础模型不受影响）")) return;
  try {
    const status = await request("/translate/models/delete", {});
    renderOnnxModelStatus(status);
    $("notice").textContent = "已清理用户下载的模型。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

async function loadTranslateConfig() {
  try {
    const cfg = await request("/translate/config");
    translateEnabled = !!cfg.enabled;
    if (me?.admin) {
      const ocrEngine = cfg.ocr_engine || cfg.engine || "onnx";
      $("trOcrEngine").value = ["onnx", "vision_llm", "manga_translator"].includes(ocrEngine)
        ? ocrEngine
        : "onnx";
      $("trOnnxMode").value = cfg.onnx_mode || "auto";
      $("trCharspotTier").value = cfg.charspot_tier || "auto";
      $("trHfEndpoint").value = cfg.hf_endpoint || "";
      $("trMtProvider").value = cfg.mt_provider || "deeplx";
      $("trMtBase").value = cfg.mt_base || "";
      $("trMtAppId").value = cfg.mt_app_id || "";
      $("trMtKey").value = "";
      $("trMtKey").placeholder = cfg.has_mt_key ? "已保存密钥，留空保持不变" : "留空则保持无密钥";
      $("trMangaBase").value = cfg.manga_base || "";
      $("trBase").value = cfg.api_base || "";
      $("trKey").value = "";
      $("trKey").placeholder = cfg.has_llm_key ? "已保存密钥，留空保持不变" : "输入 API Key";
      $("trModel").value = cfg.model || "gpt-4o-mini";
      $("trLang").value = cfg.target_lang || "简体中文";
      renderFontSelect(cfg.fonts || [], cfg.typeset_font || "");
      $("clearTrMtKey").hidden = !cfg.has_mt_key;
      $("clearTrKey").hidden = !cfg.has_llm_key;
      const layerDesc =
        ocrEngine === "manga_translator"
          ? "manga-image-translator 外置服务"
          : ocrEngine === "vision_llm"
            ? `Vision LLM (${cfg.model || "未填模型"})`
            : `ONNX (${cfg.onnx_status?.effective_charspot || "nano"}) → ${cfg.mt_provider || "deeplx"}`;
      $("trState").textContent = cfg.enabled
        ? `当前状态：已启用（${layerDesc}）`
        : "当前状态：未启用（请补全当前翻译层所需参数）";
      if (cfg.onnx_status) {
        renderOnnxModelStatus(cfg.onnx_status);
      }
      syncTranslateFields();
    }
  } catch (e) {
    $("trState").textContent = e.message;
  }
}

async function loadSessions() {
  const box = $("sessionsList");
  box.replaceChildren();
  try {
    const res = await request("/sessions");
    for (const s of res.sessions || []) {
      const row = make("div", "listItemRow");
      const main = make("div", "listItemMain");
      main.append(
        make("strong", "", s.name),
        make("small", "", s.ip || "未知来源 IP")
      );
      if (s.current) main.append(make("span", "metaPill accentPill", "当前设备"));
      row.append(main);
      if (!s.current) {
        const kick = make("button", "dangerBtn", "踢出");
        kick.onclick = async () => {
          if (!confirm(`踢出 ${s.name}（${s.ip}）的会话？`)) return;
          await request("/sessions", { action: "revoke", id: s.id });
          loadSessions();
        };
        row.append(kick);
      }
      box.append(row);
    }
  } catch (err) {
    box.append(make("small", "", err.message));
  }
}

async function loadAuditLogs() {
  const box = $("auditList");
  box.replaceChildren();
  try {
    const res = await request("/audit?limit=40");
    for (const log of res.logs || []) {
      const row = make("div", "listItemRow");
      const main = make("div", "listItemMain");
      const dt = new Date(log.time).toLocaleString();
      main.append(
        make("strong", "", `${log.user} · ${log.event}${log.detail ? " (" + log.detail + ")" : ""}`),
        make("small", "", dt)
      );
      row.append(main);
      if (log.ip) row.append(make("span", "metaPill", log.ip));
      box.append(row);
    }
  } catch (err) {
    box.append(make("small", "", err.message));
  }
}

function formatProtoLabel(proto) {
  if (proto === "local") return "本地";
  if (proto === "webdav") return "WebDAV";
  return (proto || "").toUpperCase();
}

function formatScopeLabel(item) {
  if (item.is_private) return "独立空间";
  if (!item.owner) {
    return item.allowed_users ? `共享 · ${item.allowed_users}` : "共享 · 全员";
  }
  return "仅自己";
}

async function browseLibLocal(targetPath) {
  const box = $("libLocalBrowser");
  box.hidden = false;
  box.replaceChildren(make("small", "", "读取目录中…"));
  try {
    const q = targetPath ? `?path=${encodeURIComponent(targetPath)}` : "";
    const res = await request("/local/browse" + q);
    $("libPath").value = res.current;
    box.replaceChildren();
    const bar = make("div", "bar");
    bar.append(make("span", "", res.current));
    if (res.parent) {
      const up = make("button", "", "‹ 上一级");
      up.type = "button";
      up.onclick = () => browseLibLocal(res.parent);
      bar.append(up);
    }
    const close = make("button", "", "收起");
    close.type = "button";
    close.onclick = () => {
      box.hidden = true;
    };
    bar.append(close);
    box.append(bar);
    if (!res.dirs?.length) {
      box.append(make("small", "", "当前目录下没有子文件夹"));
      return;
    }
    for (const d of res.dirs) {
      const btn = make("button", "", "📁 " + d.name);
      btn.type = "button";
      btn.onclick = () => browseLibLocal(d.path);
      box.append(btn);
    }
  } catch (err) {
    box.replaceChildren(make("small", "", err.message));
  }
}
$("libBrowseBtn").onclick = () => browseLibLocal($("libPath").value.trim());

function syncLibFormFields() {
  const isNew = $("libTarget").value === "__new__";
  const isLocal = $("libProto").value === "local";
  const isPub = $("libScope").value === "public";
  $("libNewFields").hidden = !isNew;
  $("libName").required = isNew;
  $("libAuthRow").hidden = isLocal;
  $("libAllowedWrap").hidden = !isNew || !isPub;
  $("libPrivateWrap").hidden = !isNew || isPub;
  if (isPub) $("libPrivate").checked = false;
  $("libBrowseBtn").hidden = !(isLocal && me?.local_roots?.length);
  if (!isLocal) $("libLocalBrowser").hidden = true;
  $("libSubmitBtn").textContent = isNew ? "创建书库" : "添加到此书库";
  $("libPath").placeholder = isLocal
    ? me?.admin
      ? isNew && isPub
        ? "如 /library/shared 或物理机目录"
        : "如 /library/admin/comics 或物理机目录"
      : "本地目录路径（需在已授权目录范围内）"
    : $("libProto").value === "smb"
    ? "\\\\192.168.1.100\\共享目录\\漫画"
    : "https://192.168.1.100:5006/comics";
}
$("libTarget").onchange = syncLibFormFields;
$("libProto").onchange = syncLibFormFields;
$("libScope").onchange = syncLibFormFields;

async function loadLibrariesPanel() {
  const box = $("libsList");
  box.replaceChildren();
  const isAdmin = !!me?.admin;
  $("libsSubtitle").textContent = isAdmin
    ? "每个逻辑书库可挂载 1 个或多个存储源（本地 / SMB / WebDAV 混挂）。未就绪的本地目录会标记为「未就绪」，可按需补挂载或点击「新建空目录」。出于隐私保护，管理员无法查看其他用户的个人或独立空间书库。"
    : "每个逻辑书库可挂载多个存储源；某个源故障时其余源仍可正常阅读。";
  try {
    let list = me?.libraries || [];
    if (isAdmin) {
      const res = await request("/libraries?scope=admin");
      const dbLibs = res.libraries || [];
      const seenIds = new Set(dbLibs.map((x) => String(x.id)));
      const seenPaths = new Set();
      for (const lib of dbLibs) {
        for (const s of lib.sources || []) {
          if (s.protocol === "local") seenPaths.add(s.path);
        }
      }
      const builtinLibs = (me?.libraries || []).filter(
        (x) =>
          String(x.id).startsWith("env:") &&
          !seenIds.has(String(x.id)) &&
          !seenPaths.has(x.path)
      );
      list = builtinLibs.concat(dbLibs);
    }

    // Populate #libTarget selector preserving previous selection when still valid
    const targetSel = $("libTarget");
    const prevTarget = targetSel.value || "__new__";
    targetSel.replaceChildren(new Option("＋ 新建逻辑书库", "__new__"));
    for (const item of list) {
      const canEditSources =
        item.id === "env:admin-home" ||
        (!String(item.id).startsWith("env:") && item.can_delete !== false);
      if (canEditSources) {
        targetSel.add(new Option(`＋ 添加存储源到「${item.name}」`, String(item.id)));
      }
    }
    targetSel.value = [...targetSel.options].some((o) => o.value === prevTarget)
      ? prevTarget
      : "__new__";
    syncLibFormFields();

    if (!list.length) {
      box.append(make("small", "", "尚未配置任何书库。"));
      return;
    }

    for (const item of list) {
      const isBuiltin = String(item.id).startsWith("env:");
      const sources = item.sources?.length
        ? item.sources
        : [
            {
              id: "legacy",
              protocol: item.protocol,
              path: item.path,
              exists: item.exists !== false,
            },
          ];
      const readyCount = sources.filter((s) => s.exists !== false).length;
      const totalCount = sources.length;
      const statusText =
        readyCount === 0
          ? "未就绪"
          : readyCount < totalCount
          ? `${readyCount}/${totalCount} 就绪`
          : "全部就绪";
      const statusCls = readyCount === totalCount ? "ok" : "pending";

      const card = make("div", "libGroupCard");
      const head = make("div", "libGroupHead");
      const titleWrap = make("div", "libGroupTitle");
      titleWrap.append(
        make("strong", "", item.name),
        make("span", "metaPill" + (item.is_private ? " accentPill" : ""), formatScopeLabel(item))
      );
      if (isBuiltin) titleWrap.append(make("span", "metaPill", "默认"));
      titleWrap.append(make("span", "libStatus " + statusCls, statusText));

      const actions = make("div", "libGroupActions");
      if (!item.owner || item.owner === me.name) {
        const openBtn = make("button", "", "进入");
        openBtn.type = "button";
        openBtn.disabled = readyCount === 0;
        openBtn.onclick = () => {
          $("settings").close();
          switchLibrary(item);
        };
        actions.append(openBtn);
      }
      const canAddSource =
        item.id === "env:admin-home" || (!isBuiltin && item.can_delete !== false);
      if (canAddSource) {
        const addSrcBtn = make("button", "", "＋ 添加源");
        addSrcBtn.type = "button";
        addSrcBtn.onclick = () => {
          $("libTarget").value = String(item.id);
          syncLibFormFields();
          $("libPath").focus();
          $("libForm").scrollIntoView({ behavior: "smooth", block: "center" });
        };
        actions.append(addSrcBtn);
      }
      if (!isBuiltin && item.can_delete !== false) {
        const del = make("button", "dangerBtn", "删除");
        del.type = "button";
        del.onclick = async () => {
          if (!confirm(`确认删除书库「${item.name}」及其全部存储源？`)) return;
          try {
            const r = await request("/libraries/delete", { id: item.id });
            me.libraries = r.libraries || [];
            renderQuickLibraries();
            renderLibrarySwitcher();
            await loadLibrariesPanel();
          } catch (err) {
            $("notice").textContent = err.message;
          }
        };
        actions.append(del);
      }
      head.append(titleWrap, actions);

      const srcList = make("div", "sourceList");
      for (const s of sources) {
        const sRow = make("div", "sourceSubRow");
        const sMain = make("div", "sourceSubMain");
        const line = make("div", "libPathLine");
        line.append(
          make("span", "protoChip", formatProtoLabel(s.protocol)),
          make("span", "libPathText", s.path),
          make("span", "libStatus " + (s.exists === false ? "pending" : "ok"), s.exists === false ? "未就绪" : "就绪")
        );
        sMain.append(line);
        if (isAdmin && s.protocol === "local" && s.exists === false) {
          sMain.append(make("code", "dockerSnippet", `- /宿主机路径:${s.path}`));
        }
        const sActs = make("div", "sourceSubActions");
        if (isAdmin && s.protocol === "local" && s.exists === false) {
          const mkBtn = make("button", "", "新建空目录");
          mkBtn.type = "button";
          mkBtn.onclick = async () => {
            try {
              const r = await request(`/libraries/${encodeURIComponent(item.id)}/sources/mkdir`, {
                source_id: s.id,
              });
              me.libraries = r.libraries || [];
              renderQuickLibraries();
              renderLibrarySwitcher();
              await loadLibrariesPanel();
              $("notice").textContent = `已创建目录：${s.path}`;
            } catch (err) {
              $("notice").textContent = err.message;
            }
          };
          sActs.append(mkBtn);
        }
        if (totalCount > 1 && !isBuiltin && item.can_delete !== false && s.id !== "env" && s.id !== "legacy") {
          const rmBtn = make("button", "dangerBtn", "移除");
          rmBtn.type = "button";
          rmBtn.onclick = async () => {
            if (!confirm(`确认从「${item.name}」移除存储源 ${s.path}？`)) return;
            try {
              const r = await request(`/libraries/${encodeURIComponent(item.id)}/sources/delete`, {
                source_id: s.id,
              });
              me.libraries = r.libraries || [];
              renderQuickLibraries();
              renderLibrarySwitcher();
              await loadLibrariesPanel();
              $("notice").textContent = "已移除存储源。";
            } catch (err) {
              $("notice").textContent = err.message;
            }
          };
          sActs.append(rmBtn);
        }
        sRow.append(sMain);
        if (sActs.childElementCount) sRow.append(sActs);
        srcList.append(sRow);
      }

      card.append(head, srcList);
      box.append(card);
    }
  } catch (err) {
    box.append(make("small", "", err.message));
  }
}

$("libForm").onsubmit = async (e) => {
  e.preventDefault();
  const target = $("libTarget").value || "__new__";
  const isNew = target === "__new__";
  const scope = $("libScope").value;
  const isPub = scope === "public";
  const isPriv = !isPub && $("libPrivate").checked;
  try {
    let res;
    if (isNew) {
      res = await request("/libraries", {
        name: $("libName").value.trim(),
        protocol: $("libProto").value,
        path: $("libPath").value.trim(),
        owner: isPub ? "" : me.name,
        is_public: isPub,
        allowed_users: isPub ? $("libAllowed").value.trim() : "",
        login: $("libUser").value.trim(),
        pw: $("libPw").value,
        is_private: isPriv,
      });
    } else {
      res = await request(`/libraries/${encodeURIComponent(target)}/sources`, {
        protocol: $("libProto").value,
        path: $("libPath").value.trim(),
        login: $("libUser").value.trim(),
        pw: $("libPw").value,
      });
    }
    me.libraries = res.libraries || [];
    $("libForm").reset();
    $("libTarget").value = "__new__";
    $("libLocalBrowser").hidden = true;
    syncLibFormFields();
    renderQuickLibraries();
    renderLibrarySwitcher();
    await loadLibrariesPanel();
    if (isNew && isPriv && !me?.private_mode) {
      $("notice").textContent = "已添加到独立空间（使用独立密码登录后可见）。";
    } else if (res.library?.fault_count > 0) {
      $("notice").textContent = "已登记存储源（未就绪），可在上方点击「新建空目录」或按挂载提示完成挂载。";
    } else {
      $("notice").textContent = isNew ? "书库已创建并就绪。" : "存储源已添加到书库。";
    }
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

$("privatePassForm").onsubmit = async (e) => {
  e.preventDefault();
  try {
    me = await request("/private-password", {
      action: "set",
      normal_pw: $("privNormalPw").value,
      pw: $("privNewPw").value,
    });
    $("privatePassForm").reset();
    syncPrivateControls();
    $("notice").textContent = "独立空间密码已更新。退出登录后在登录页输入新密码即可进入。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

$("clearPrivPw").onclick = async () => {
  const normalPw = $("privNormalPw").value;
  if (!normalPw) {
    $("notice").textContent = "请先填写当前普通登录密码。";
    $("privNormalPw").focus();
    return;
  }
  if (!confirm("确认清除独立空间密码？已保存的独立空间远程凭据密码将被清空。")) return;
  try {
    me = await request("/private-password", {
      action: "clear",
      normal_pw: normalPw,
    });
    $("privatePassForm").reset();
    syncPrivateControls();
    renderQuickLibraries();
    renderLibrarySwitcher();
    loadLibrariesPanel();
    $("notice").textContent = "已清除独立空间密码。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

$("exportProfile").onclick = () => {
  const inc = me?.private_mode && $("exportPrivate").checked ? "?include_private=1" : "";
  location.href = "/profile/export" + inc;
};
$("importProfile").onclick = () => $("importInput").click();
$("importInput").onchange = async () => {
  const file = $("importInput").files?.[0];
  $("importInput").value = "";
  if (!file) return;
  try {
    const payload = JSON.parse(await file.text());
    const res = await request("/profile/import", payload);
    const i = res.imported;
    $("notice").textContent = `导入成功：书架 ${i.shelves}、资料 ${i.catalog}、进度 ${i.progress}、书签 ${i.bookmarks}。`;
    if (me?.connected) {
      items = [];
      await poll(++epoch);
    }
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

const settingsMeta = {
  libs: ["书库管理", "管理你的个人、共享与独立空间存储源"],
  account: ["账号与数据", "修改登录密码、独立空间密码、备份与在线会话"],
  "admin-users": ["用户管理", "创建或管理站点账号、编辑权限与目录范围"],
  "admin-net": ["网络与安全", "热生效配置反向代理、网段白名单与日志级别"],
  "admin-system": ["翻译与日志", "配置漫画内嵌翻译引擎并查看安全审计记录"],
};

function selectSettingsTab(tabName) {
  const isAdmin = !!me?.admin;
  let target = tabName;
  if (!isAdmin && target?.startsWith("admin-")) target = "libs";
  if (!target) target = "libs";
  activeSettingsTab = target;
  const [title, desc] = settingsMeta[target] || settingsMeta.libs;
  $("settingsPageTitle").textContent = title;
  $("settingsPageDesc").textContent = desc;
  for (const el of $("settingsTabs").querySelectorAll(".adminTab, button")) {
    const isAdminEl = el.classList.contains("adminTab");
    el.hidden = isAdminEl && !isAdmin;
    if (el.tagName === "BUTTON") {
      el.classList.toggle("selected", el.dataset.tab === target);
    }
  }
  for (const panel of $("settings").querySelectorAll(".tabPanel")) {
    panel.hidden = panel.dataset.panel !== target;
  }
  if (target === "libs") loadLibrariesPanel();
  else if (target === "account") loadSessions();
  else if (target === "admin-users" && isAdmin) users({});
  else if (target === "admin-net" && isAdmin) loadSystemConfig();
  else if (target === "admin-system" && isAdmin) {
    loadTranslateConfig();
    loadAuditLogs();
  }
}

for (const btn of $("settingsTabs").querySelectorAll("button")) {
  btn.onclick = () => selectSettingsTab(btn.dataset.tab);
}

function openSettingsModal(preferredTab = "") {
  $("notice").textContent = "";
  $("who").textContent = me.name;
  $("whoRole").textContent = me.admin ? "管理员" : me.editor ? "可编辑" : "只读";
  $("whoAvatar").textContent = (me.name || "?").slice(0, 1).toUpperCase();
  $("adminarea").hidden = !me.admin;
  if ($("selfRenameCard")) $("selfRenameCard").hidden = !me.admin;
  syncPrivateControls();
  syncLibFormFields();
  const nextTab = preferredTab || activeSettingsTab || "libs";
  selectSettingsTab(nextTab);
  $("settings").showModal();
}

$("profile").onclick = () => openSettingsModal();
$("openLibSettings").onclick = () => openSettingsModal("libs");
$("dismiss").onclick = () => $("settings").close();
$("settings").onclose = () => {
  $("newuser").reset();
  $("change").reset();
};
$("signout").onclick = async () => {
  await request("/exit", {});
  location.replace("/");
};

$("change").onsubmit = async (e) => {
  e.preventDefault();
  try {
    me = await request("/password", { old: $("old").value, pw: $("fresh").value });
    $("change").reset();
    $("notice").textContent = "访问密码已更新。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

let userHomeTouched = false;
function syncSuggestedUserHome() {
  if (userHomeTouched || $("newuser").dataset.reset) return;
  const baseRoot = (me?.local_roots?.[0] || "/library").replace(/[\\/]+$/, "");
  const nick = $("nickname").value.trim();
  $("userHomePath").value = nick ? `${baseRoot}/${nick}/default` : "";
}
$("nickname").addEventListener("input", syncSuggestedUserHome);
$("userHomePath").addEventListener("input", () => {
  userHomeTouched = true;
});
$("clearUserHome").onclick = () => {
  $("userHomePath").value = "";
  userHomeTouched = true;
  $("userHomePath").focus();
};

function resetForm() {
  $("newuser").reset();
  $("newuser").dataset.reset = "";
  userHomeTouched = false;
  $("nickname").readOnly = false;
  $("allowWrap").hidden = false;
  $("homePathWrap").hidden = false;
  $("userHomePath").value = "";
  $("userRootsAdv").hidden = false;
  $("userRootsAdv").open = false;
  $("cancelReset").hidden = true;
  $("userSubmit").textContent = "创建普通账号";
}

$("cancelReset").onclick = () => {
  resetForm();
  $("notice").textContent = "";
};

let renameTargetUser = "";
function openRenameDialog(targetName) {
  renameTargetUser = targetName;
  $("renameTargetLabel").textContent = `当前用户名：${targetName}${targetName === me?.name ? "（当前登录账号）" : ""}`;
  $("renameNewName").value = targetName;
  $("renameError").textContent = "";
  $("renameUserDialog").showModal();
  setTimeout(() => {
    $("renameNewName").focus();
    $("renameNewName").select();
  }, 20);
}
if ($("selfRenameBtn")) $("selfRenameBtn").onclick = () => me && openRenameDialog(me.name);
if ($("cancelRename")) $("cancelRename").onclick = () => $("renameUserDialog")?.close();
if ($("renameUserForm")) {
  $("renameUserForm").onsubmit = async (e) => {
    e.preventDefault();
    const newName = $("renameNewName").value.trim();
    if (!newName || newName === renameTargetUser) {
      $("renameError").textContent = "请输入与当前不同的新用户名。";
      return;
    }
    $("confirmRenameBtn").disabled = true;
    $("renameError").textContent = "";
    try {
      const ok = await users({ action: "rename", name: renameTargetUser, new_name: newName });
      if (ok) $("renameUserDialog").close();
    } catch (err) {
      $("renameError").textContent = err.message;
    } finally {
      $("confirmRenameBtn").disabled = false;
    }
  };
}

async function users(data) {
  try {
    const result = await request("/admin", data);
    if (result.renamed && me && result.renamed.old === me.name) {
      const oldN = result.renamed.old;
      const newN = result.self_name || result.renamed.new;
      try {
        if (store["progress:" + oldN] != null && store["progress:" + newN] == null) {
          store["progress:" + newN] = store["progress:" + oldN];
        }
        store.removeItem("progress:" + oldN);
        if (store["lastLib:" + oldN] != null && store["lastLib:" + newN] == null) {
          store["lastLib:" + newN] = store["lastLib:" + oldN];
        }
        store.removeItem("lastLib:" + oldN);
      } catch {
        // ignore storage errors
      }
      me.name = newN;
      store.lastUser = newN;
      $("who").textContent = newN;
      $("whoAvatar").textContent = (newN || "?").slice(0, 1).toUpperCase();
    } else if (result.self_name && me) {
      me.name = result.self_name;
    }

    $("people").replaceChildren();
    for (const u of result.users) {
      const isSelf = u.name === me.name;
      const row = make("div", "userRow");
      const head = make("div", "userRowHead");
      const roleText = !u.active ? "已停用" : u.admin ? "管理员" : u.editor ? "可编辑" : "只读";
      head.append(
        make("strong", "", u.name),
        make("span", "metaPill" + (!u.active ? " warnPill" : u.admin ? " accentPill" : ""), roleText)
      );
      if (isSelf) head.append(make("span", "metaPill accentPill", "当前账号"));
      if (u.local_roots) head.append(make("span", "metaPill", u.local_roots));
      row.append(head);

      const actWrap = make("div", "userRowActions");
      const actions = isSelf
        ? [
            ["rename", "改用户名"],
            ["reset", "改密码"],
          ]
        : [
            ["rename", "改用户名"],
            ["reset", "改密码"],
            ["editor", u.editor ? "改只读" : "允许编辑"],
            ["roots", "目录权限"],
            ["admin", u.admin ? "取消管理员" : "设管理员"],
            ["active", u.active ? "停用" : "启用"],
            ["delete", "删除"],
          ];
      for (const [action, label] of actions) {
        const b = make("button", action === "delete" ? "dangerBtn" : "", label);
        b.onclick = () => {
          if (action === "rename") {
            openRenameDialog(u.name);
            return;
          }
          if (action === "roots") {
            const next = prompt(
              `设置 ${u.name} 可访问的本地目录（必须在 MOYU_LOCAL_ROOTS 范围内；留空则遵循 MOYU_DEFAULT_USER_LOCAL_ROOTS，默认 none 禁止访问；填 * 共享全部；支持 名称=路径 逗号分隔）：`,
              u.local_roots || ""
            );
            if (next === null) return;
            users({ action: "roots", name: u.name, local_roots: next.trim() });
            return;
          }
          if (action === "reset") {
            $("nickname").value = u.name;
            $("nickname").readOnly = true;
            $("allowWrap").hidden = true;
            $("homePathWrap").hidden = true;
            $("userRootsAdv").hidden = true;
            $("cancelReset").hidden = false;
            $("initial").focus();
            $("newuser").dataset.reset = "1";
            $("userSubmit").textContent = isSelf ? "确认修改密码" : "确认重置密码";
            $("notice").textContent = isSelf
              ? "修改当前账号的登录密码（会保留已保存的远程连接密码）。"
              : "重置会清除此用户保存的远程密码。";
            return;
          }
          const msg =
            action === "delete"
              ? `确认彻底删除账号「${u.name}」及其书架、进度、书签和历史记录？此操作不可撤销。`
              : `确认对 ${u.name} 执行「${label}」？该用户需要重新登录。`;
          if (confirm(msg)) users({ action, name: u.name });
        };
        actWrap.append(b);
      }
      row.append(actWrap);
      $("people").append(row);
    }
    if (data.action) {
      $("notice").textContent =
        data.action === "rename"
          ? `用户名已修改为「${result.renamed?.new || data.new_name}」。`
          : "账号设置已更新。";
      resetForm();
      if (["create", "delete", "rename"].includes(data.action)) {
        loadLibrariesPanel();
      }
    }
    return true;
  } catch (e) {
    if (data.action === "rename" && $("renameUserDialog")?.open) {
      $("renameError").textContent = e.message;
    } else {
      $("notice").textContent = e.message;
    }
    return false;
  }
}

$("settings").addEventListener("close", resetForm);
$("newuser").onsubmit = (e) => {
  e.preventDefault();
  const isReset = !!$("newuser").dataset.reset;
  users({
    action: isReset ? "reset" : "create",
    name: $("nickname").value,
    pw: $("initial").value,
    editor: $("allow").checked,
    home_path: isReset ? "" : $("userHomePath").value.trim(),
    local_roots: $("userRoots").value.trim(),
  });
};

$("translateForm").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await request("/translate/config", {
      ocr_engine: $("trOcrEngine").value,
      onnx_mode: $("trOnnxMode").value,
      charspot_tier: $("trCharspotTier").value,
      hf_endpoint: $("trHfEndpoint").value.trim(),
      mt_provider: $("trMtProvider").value,
      mt_base: $("trMtBase").value.trim(),
      mt_app_id: $("trMtAppId").value.trim(),
      mt_key: $("trMtKey").value.trim(),
      manga_base: $("trMangaBase").value.trim(),
      api_base: $("trBase").value.trim(),
      api_key: $("trKey").value.trim(),
      model: $("trModel").value.trim(),
      target_lang: $("trLang").value.trim(),
      typeset_font: $("trFontSelect").value,
    });
    await loadTranslateConfig();
    $("notice").textContent = "翻译设置已保存。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

$("clearTrMtKey").onclick = async () => {
  if (!confirm("确认清除已保存的机翻 API Key？")) return;
  await request("/translate/config", { clear_mt_key: true });
  await loadTranslateConfig();
};

$("clearTrKey").onclick = async () => {
  if (!confirm("确认清除已保存的 LLM API Key？")) return;
  await request("/translate/config", { clear_llm_key: true });
  await loadTranslateConfig();
};

/* Hot-reloadable system config (Admin) */
function applySysConfigUI(cfg) {
  $("sysTrustProxy").checked = !!cfg.trust_proxy;
  $("sysCookieSecure").value = cfg.cookie_secure_mode || "auto";
  $("sysAllowedHosts").value = cfg.allowed_hosts || "";
  $("sysClientNets").value = cfg.allowed_client_nets || "";
  $("sysNasNets").value = cfg.allowed_nas_nets || "";
  $("sysAllowPublicWebdav").checked = !!cfg.allow_public_webdav;
  $("sysWebdavVerifyTls").checked = !!cfg.webdav_verify_tls;
  $("sysDefaultLocalRoots").value = cfg.default_user_local_roots || "none";
  $("sysLogLevel").value = cfg.log_level || "INFO";

  const roots = cfg.local_roots?.length ? cfg.local_roots.join("、") : "未配置";
  const cookieDesc =
    cfg.cookie_secure_mode === "auto"
      ? "按访问协议自动（HTTPS 启用 / HTTP 兼容）"
      : cfg.cookie_secure_effective
        ? "始终开启"
        : "关闭";
  $("sysCfgInfo").textContent =
    `启动级只读项：内置 TLS = ${cfg.tls_enabled ? "已开启" : "已关闭（推荐由反代终结 HTTPS）"} · ` +
    `本地目录全局上限 (MOYU_LOCAL_ROOTS) = ${roots}。` +
    `当前 Cookie Secure 策略：${cookieDesc}。`;
  const ov = cfg.overridden || [];
  $("sysCfgState").textContent = ov.length
    ? `当前已有 ${ov.length} 项通过网页覆盖持久化：${ov.join(", ")}`
    : "当前全部采用环境变量默认值。";
}

async function loadSystemConfig() {
  try {
    const cfg = await request("/system/config");
    applySysConfigUI(cfg);
  } catch (err) {
    $("sysCfgState").textContent = err.message;
  }
}

$("sysConfigForm").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const cfg = await request("/system/config", {
      trust_proxy: $("sysTrustProxy").checked,
      cookie_secure_mode: $("sysCookieSecure").value,
      allowed_hosts: $("sysAllowedHosts").value.trim(),
      allowed_client_nets: $("sysClientNets").value.trim(),
      allowed_nas_nets: $("sysNasNets").value.trim(),
      allow_public_webdav: $("sysAllowPublicWebdav").checked,
      webdav_verify_tls: $("sysWebdavVerifyTls").checked,
      default_user_local_roots: $("sysDefaultLocalRoots").value.trim() || "none",
      log_level: $("sysLogLevel").value,
    });
    applySysConfigUI(cfg);
    $("notice").textContent = "网络与安全设置已保存并立即生效。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

$("resetSysConfigBtn").onclick = async () => {
  if (!confirm("确认清除所有网页覆盖项，恢复为环境变量默认值？")) return;
  try {
    const cfg = await request("/system/config", { reset: true });
    applySysConfigUI(cfg);
    $("notice").textContent = "已恢复为环境变量默认设置。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

/* Safe pure-DOM Markdown renderer (zero innerHTML) */
function appendInlineMd(parent, text) {
  const re = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*)/g;
  let lastIdx = 0;
  let match;
  while ((match = re.exec(text)) !== null) {
    if (match.index > lastIdx) parent.append(document.createTextNode(text.slice(lastIdx, match.index)));
    const tok = match[0];
    if (tok.startsWith("`")) parent.append(make("code", "", tok.slice(1, -1)));
    else if (tok.startsWith("**")) parent.append(make("strong", "", tok.slice(2, -2)));
    else parent.append(make("em", "", tok.slice(1, -1)));
    lastIdx = re.lastIndex;
  }
  if (lastIdx < text.length) parent.append(document.createTextNode(text.slice(lastIdx)));
}

function renderMarkdownSafe(container, mdText) {
  container.replaceChildren();
  const root = make("div", "mdRender");
  const lines = (mdText || "").replace(/\r\n/g, "\n").split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("```")) {
      const codeLines = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      i++;
      const pre = make("pre");
      pre.append(make("code", "", codeLines.join("\n")));
      root.append(pre);
      continue;
    }
    if (/^---+$/.test(line.trim())) {
      root.append(document.createElement("hr"));
      i++;
      continue;
    }
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const h = document.createElement("h" + heading[1].length);
      appendInlineMd(h, heading[2]);
      root.append(h);
      i++;
      continue;
    }
    if (line.startsWith(">")) {
      const bq = document.createElement("blockquote");
      appendInlineMd(bq, line.replace(/^>\s?/, ""));
      root.append(bq);
      i++;
      continue;
    }
    if (/^[-*]\s+/.test(line)) {
      const ul = document.createElement("ul");
      while (i < lines.length && /^[-*]\s+/.test(lines[i])) {
        const li = document.createElement("li");
        appendInlineMd(li, lines[i].replace(/^[-*]\s+/, ""));
        ul.append(li);
        i++;
      }
      root.append(ul);
      continue;
    }
    if (!line.trim()) {
      i++;
      continue;
    }
    const p = document.createElement("p");
    appendInlineMd(p, line);
    root.append(p);
    i++;
  }
  container.append(root);
}

/* Document / EPUB / PDF / Markdown Reader, Editor & Backups */
const popup = $("document");
const statusBox = $("docStatus");
const body = $("bodyText");
const textViewport = $("docArea");
const fontSlider = $("fontScale");
let manualSize = 0;
let wordOriginal = false;
let wordOffset = 0;

function isWord() {
  return doc?.kind === "doc" || doc?.kind === "docx";
}

function isEpub() {
  return doc?.kind === "epub";
}

function fontKey() {
  if (isEpub()) return "epubSize:" + me.name;
  return (isWord() ? "wordSize:" : "textSize:") + me.name;
}

$("wordMode").onclick = () => {
  if (!isWord() || editing || !doc.pages || !doc.lines?.length) return;
  if (!wordOriginal) wordOffset = textViewport.scrollTop;
  wordOriginal = !wordOriginal;
  store["wordView:" + me.name] = wordOriginal ? "page" : "text";
  renderDoc();
  if (!wordOriginal) textViewport.scrollTop = wordOffset;
};

function textSize() {
  const w = textViewport.clientWidth;
  return manualSize || (w < 500 ? 16 : w < 900 ? 18 : 20);
}

function applyTextSize() {
  if ($("typeTools").hidden) return;
  const px = textSize();
  body.style.setProperty("--reading-size", px + "px");
  fontSlider.value = px;
  $("fontValue").textContent = px + " px";
  $("smaller").disabled = px <= 12;
  $("larger").disabled = px >= 40;
  $("autoSize").setAttribute("aria-pressed", String(!manualSize));
}

function changeSize(n) {
  const box = editing && !isWord() ? body.querySelector("textarea") || textViewport : textViewport;
  const fraction = box.scrollTop / Math.max(1, box.scrollHeight - box.clientHeight);
  manualSize = n ? Math.max(12, Math.min(40, n)) : 0;
  store[fontKey()] = String(manualSize);
  applyTextSize();
  box.scrollTop = fraction * (box.scrollHeight - box.clientHeight);
}

$("smaller").onclick = () => changeSize(textSize() - 1);
$("larger").onclick = () => changeSize(textSize() + 1);
fontSlider.oninput = () => changeSize(+fontSlider.value);
$("autoSize").onclick = () => changeSize(0);
new ResizeObserver(applyTextSize).observe(textViewport);

function closeDoc() {
  if (saving || (dirty && !confirm("放弃未保存的修改？"))) return;
  flushProgress(false);
  popup.close();
  dirty = false;
  doc = null;
  entry = null;
  body.replaceChildren();
  $("preview").removeAttribute("src");
  draw();
}

popup.oncancel = (e) => {
  e.preventDefault();
  closeDoc();
};
$("closeDoc").onclick = closeDoc;
window.onbeforeunload = (e) => {
  if (dirty || saving) {
    e.preventDefault();
    e.returnValue = "";
  }
};

/* Document Backup Management */
async function loadBackups() {
  if (!entry) return;
  $("backupNotice").textContent = "";
  const list = $("backupsList");
  list.replaceChildren(make("p", "", "正在加载备份列表…"));
  try {
    const res = await request("/doc/" + entry[0] + "/backups");
    list.replaceChildren();
    const backups = res.backups || [];
    if (!backups.length) {
      list.append(make("p", "empty", "此文档暂无历史 .bak 备份。"));
      return;
    }
    for (const item of backups) {
      const row = document.createElement("div");
      row.append(make("strong", "", `${item.time}  ·  ${item.name}`));
      const restore = make("button", "", "恢复此版本");
      restore.onclick = async () => {
        if (!confirm(`确认将文档恢复到 ${item.time} 的版本？当前版本会自动保留为新备份。`)) return;
        try {
          const r = await request("/doc/" + entry[0] + "/backups", {
            action: "restore",
            name: item.name,
          });
          $("backupsDialog").close();
          await openDoc(entry, "已恢复备份 · 当前版本已另存为 " + r.backup);
        } catch (err) {
          $("backupNotice").textContent = err.message;
        }
      };
      const del = make("button", "dangerBtn", "删除");
      del.onclick = async () => {
        if (!confirm(`确认删除备份 ${item.name}？`)) return;
        try {
          await request("/doc/" + entry[0] + "/backups", {
            action: "delete",
            name: item.name,
          });
          await loadBackups();
        } catch (err) {
          $("backupNotice").textContent = err.message;
        }
      };
      row.append(restore, del);
      list.append(row);
    }
  } catch (err) {
    list.replaceChildren();
    $("backupNotice").textContent = err.message;
  }
}

$("docBackups").onclick = () => {
  $("backupsDialog").showModal();
  loadBackups();
};
$("closeBackups").onclick = () => $("backupsDialog").close();

/* EPUB chapter switching (with embedded illustration images) */
function renderEpubChapter(idx) {
  if (!doc?.chapters?.length) return;
  epubChapter = Math.max(0, Math.min(idx, doc.chapters.length - 1));
  const ch = doc.chapters[epubChapter];
  $("epubChapter").value = String(epubChapter);
  $("prevChapter").disabled = epubChapter === 0;
  $("nextChapter").disabled = epubChapter === doc.chapters.length - 1;
  body.replaceChildren();
  if (ch.blocks?.length) {
    for (const blk of ch.blocks) {
      if (blk.t === "img") {
        const img = new Image();
        img.className = "epubImg";
        img.loading = "lazy";
        img.src = `/doc/${entry[0]}/asset?path=${encodeURIComponent(blk.src)}`;
        body.append(img);
      } else if (blk.t === "p") {
        body.append(make("p", "", blk.v));
      }
    }
  } else {
    body.textContent = ch.text || "（空章节）";
  }
  $("docArea").scrollTop = 0;
  statusBox.textContent = `${doc.title || entry[1]}${doc.author ? " · " + doc.author : ""} · ${epubChapter + 1} / ${doc.chapters.length}`;
  saveProgress(entry[0], epubChapter + 1);
}

$("epubChapter").onchange = (e) => renderEpubChapter(Number(e.target.value));
$("prevChapter").onclick = () => renderEpubChapter(epubChapter - 1);
$("nextChapter").onclick = () => renderEpubChapter(epubChapter + 1);

/* PDF TOC & Search */
$("pdfToc").onchange = (e) => {
  const targetPage = Number(e.target.value);
  if (targetPage >= 1 && doc?.pages && targetPage <= doc.pages) {
    pg = targetPage;
    preview();
  }
};
$("pdfSearchBtn").onclick = async () => {
  const q = $("pdfSearch").value.trim();
  if (!q || !entry) return;
  const box = $("pdfHits");
  box.hidden = false;
  box.replaceChildren(make("span", "", "搜索中…"));
  try {
    const res = await request(`/doc/${entry[0]}/search?q=${encodeURIComponent(q)}`);
    box.replaceChildren();
    if (!res.hits?.length) {
      box.append(make("span", "", "未找到匹配内容。"));
      return;
    }
    for (const hit of res.hits) {
      const btn = make("button", "", `P${hit.page} (${hit.count})`);
      btn.title = hit.snippet;
      btn.onclick = () => {
        pg = hit.page;
        preview();
      };
      box.append(btn);
    }
  } catch (err) {
    box.replaceChildren(make("span", "", err.message));
  }
};
function updateDocOrgControls() {
  if (!entry) {
    $("docFavBtn").hidden = true;
    $("docShelfSelect").hidden = true;
    return;
  }
  const m = info(entry);
  $("docFavBtn").hidden = false;
  $("docFavBtn").textContent = m.favorite ? "★ 已收藏" : "☆ 收藏";
  $("docFavBtn").classList.toggle("isFav", m.favorite);
  const sel = $("docShelfSelect");
  sel.hidden = false;
  sel.replaceChildren(new Option("未归架", ""));
  for (const n of shelves) sel.add(new Option(n, n));
  sel.value = m.shelf || "";
}
$("docFavBtn").onclick = () => entry && toggleFavorite(entry[0]);
$("docShelfSelect").onchange = async () => {
  if (!entry) return;
  const key = entry[0];
  const existing = catalog[key] || {};
  try {
    await shelfUpdate({
      action: "save",
      key,
      name: $("docShelfSelect").value,
      title: existing.title || "",
      author: existing.author || "",
      lang: existing.lang || "",
      intro: existing.intro || "",
      tags: existing.tags || [],
    });
    updateDocOrgControls();
    draw();
  } catch (err) {
    statusBox.textContent = err.message;
    updateDocOrgControls();
  }
};

function updateDocPrivateButton() {
  if (!entry || me?.lib_private || isSharedItem(entry[0])) {
    $("docPrivateBtn").hidden = true;
    return;
  }
  const isPriv = privateItems.has(entry[0]);
  $("docPrivateBtn").hidden = false;
  $("docPrivateBtn").textContent = isPriv ? "移回普通空间" : "移入独立空间";
}
$("docPrivateBtn").onclick = () =>
  entry && toggleItemsPrivate([entry[0]], !privateItems.has(entry[0]));

$("docDownload").onclick = () => {
  if (entry) location.href = `/download/doc/${entry[0]}`;
};
$("mdMode").onclick = () => {
  mdRendered = !mdRendered;
  renderDoc();
};

async function openDoc(b, success = "") {
  const [key, name] = b;
  doc = null;
  entry = b;
  editing = dirty = false;
  mdRendered = true;
  pg = 1;
  $("docName").textContent = name;
  body.replaceChildren();
  $("annotations").textContent = "";
  $("pdfHits").replaceChildren();
  $("pdfSearch").value = "";
  for (const id of ["docFavBtn", "docShelfSelect", "mdMode", "docPrivateBtn", "docDownload", "pdfTools", "pdfHits", "docBackups", "epubBar", "wordMode", "typeTools", "paging", "edit", "sync", "preview"]) {
    $(id).hidden = true;
  }
  statusBox.textContent = "正在打开…";
  if (!popup.open) popup.showModal();
  try {
    const result = await request("/doc/" + key);
    if (entry !== b) return;
    doc = result;
    if (isEpub()) {
      epubChapter = Math.max(0, (progress[key]?.page || 1) - 1);
    } else {
      saveProgress(key, 1);
    }
    wordOffset = 0;
    const readable = isWord() && doc.lines?.some((line) => line.trim());
    wordOriginal = isWord() && !!doc.pages && (!readable || store["wordView:" + me.name] === "page");
    const editable = doc.kind !== "pdf" && doc.kind !== "epub" && me.editor && (!isWord() || readable);
    $("edit").hidden = !editable;
    $("docDownload").hidden = false;
    updateDocOrgControls();
    updateDocPrivateButton();
    $("docBackups").hidden = !(me.editor && ["txt", "md", "doc", "docx"].includes(doc.kind));
    $("edit").textContent = "编辑";
    renderDoc();
    if (success) statusBox.textContent = success;
  } catch (e) {
    statusBox.textContent = e.message;
  }
}

function renderDoc() {
  if (isEpub()) {
    $("typeTools").hidden = false;
    $("epubBar").hidden = false;
    $("pdfTools").hidden = $("pdfHits").hidden = $("mdMode").hidden = true;
    $("paging").hidden = $("preview").hidden = true;
    $("wordMode").hidden = $("sync").hidden = true;
    popup.classList.add("plainText");
    const preferred = Number(store[fontKey()]);
    manualSize = preferred >= 12 && preferred <= 40 ? preferred : 0;
    applyTextSize();

    const sel = $("epubChapter");
    sel.replaceChildren();
    doc.chapters.forEach((ch, i) => {
      sel.add(new Option(ch.title || `第 ${i + 1} 章`, String(i)));
    });
    renderEpubChapter(epubChapter);
    return;
  }

  const isTxt = doc.kind === "txt" || doc.kind === "md";
  const isMd = doc.kind === "md";
  const isPdf = doc.kind === "pdf";
  const visual = !!doc.pages && (isPdf || (!editing && wordOriginal));
  $("epubBar").hidden = true;
  $("mdMode").hidden = !isMd || editing;
  $("mdMode").textContent = mdRendered ? "源码" : "渲染";
  $("pdfTools").hidden = !isPdf;
  if (isPdf) {
    const toc = doc.toc || [];
    $("pdfToc").hidden = !toc.length;
    if (toc.length) {
      $("pdfToc").replaceChildren(new Option("目录跳转…", ""));
      for (const item of toc) {
        const prefix = "　".repeat(Math.max(0, (item.level || 1) - 1));
        $("pdfToc").add(new Option(`${prefix}${item.title} (P${item.page})`, String(item.page)));
      }
    }
  }
  $("wordMode").hidden = !isWord() || editing || !doc.pages || !doc.lines?.some((line) => line.trim());
  $("wordMode").textContent = visual ? "文本阅读" : "原版式";
  $("typeTools").hidden = visual;
  popup.classList.toggle("plainText", !visual);

  const preferred = Number(store[fontKey()]);
  manualSize = preferred >= 12 && preferred <= 40 ? preferred : 0;
  applyTextSize();

  $("paging").hidden = $("preview").hidden = !visual;
  $("sync").hidden = !editing;
  $("sync").disabled = !dirty;
  $("edit").textContent = editing ? "取消编辑" : "编辑";
  statusBox.textContent = editing
    ? isTxt
      ? "正在编辑 · " + doc.encoding
      : "按段落修改正文。复杂排版可能变化，保存时保留原件备份。"
    : "仅查看" + (isTxt ? " · " + doc.encoding : "");

  if (isWord() && !editing) {
    statusBox.textContent = visual
      ? "原版式 · 仅查看"
      : "文本阅读 · 仅显示正文，图片和排版请看原版式";
    if (!doc.pages) statusBox.textContent = "原版式暂不可用 · 仅显示正文";
  }

  body.replaceChildren();
  $("annotations").textContent = "";
  $("docArea").scrollTop = 0;

  if (visual) {
    preview();
    return;
  }
  if (!editing) {
    if (isMd && mdRendered) {
      renderMarkdownSafe(body, doc.text);
    } else {
      body.textContent = isTxt ? doc.text : doc.lines.join("\n\n") || "没有可显示的文字。";
    }
    return;
  }
  const lines = isTxt ? [doc.text] : doc.lines;
  for (const line of lines) {
    const area = document.createElement("textarea");
    area.value = line;
    area.spellcheck = false;
    area.rows = isTxt ? 24 : Math.min(10, Math.max(2, Math.ceil(line.length / 36)));
    area.oninput = () => {
      dirty = true;
      $("sync").disabled = false;
    };
    body.append(area);
  }
}

async function preview() {
  const i = pg;
  const url = "/doc/" + entry[0] + "/" + i;
  $("preview").src = url;
  $("annotations").textContent = "";
  $("docArea").scrollTop = 0;
  $("earlier").disabled = pg === 1;
  $("later").disabled = pg === doc.pages;
  $("current").textContent = pg + " / " + doc.pages;

  if (doc.kind === "pdf") {
    try {
      const res = await request(url + "?notes=1");
      if (pg === i && entry && url === "/doc/" + entry[0] + "/" + i) {
        $("annotations").textContent = res.notes.join("\n");
      }
    } catch (e) {
      statusBox.textContent = e.message;
    }
  }
}

$("preview").onerror = () => {
  if (doc && popup.open) statusBox.textContent = "页面读取失败，请重新打开文件。";
};
$("earlier").onclick = () => {
  pg--;
  preview();
};
$("later").onclick = () => {
  pg++;
  preview();
};
$("edit").onclick = () => {
  if (doc.kind === "pdf" || doc.kind === "epub") return;
  if (dirty && !confirm("放弃修改？")) return;
  editing = !editing;
  dirty = false;
  renderDoc();
};
$("sync").onclick = async () => {
  if (doc.kind === "pdf" || doc.kind === "epub" || !dirty || saving || !confirm("保存修改？原件会在同目录保留隐藏的 .bak 备份。")) return;
  const data = { version: doc.version };
  if (doc.kind === "txt" || doc.kind === "md") data.text = body.firstChild.value;
  else data.lines = Array.from(body.children, (x) => x.value);
  saving = true;
  $("sync").disabled = true;
  popup.inert = true;
  statusBox.textContent = "正在校验并保存…";
  try {
    const result = await request("/doc/" + entry[0], data);
    await openDoc(entry, "已保存 · 备份 " + result.backup);
  } catch (e) {
    statusBox.textContent = e.message;
    $("sync").disabled = false;
  } finally {
    saving = false;
    popup.inert = false;
  }
};

request("/me").then(enter).catch(() => {});
