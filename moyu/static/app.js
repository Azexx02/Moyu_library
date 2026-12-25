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
let filter = 0;
let activeProto = "smb";
let shelves = [];
let catalog = {};
let parsedMeta = {};
let activeShelf = null;
let detail = null;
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
const translatingKeys = new Set();
let privateItems = new Set();
let itemSources = {};
let activeSettingsTab = "";
let progressTimers = new Map();
let batchMode = false;
let selectedKeys = new Set();
let currentBookmarks = [];
let webtoonObserver = null;
let epubChapter = 0;
let autoTurnTimer = null;
let mdRendered = true;

const FAV_SHELF = "__fav__";
const opts = JSON.parse(store.opts || "{}");
const sectionLabels = ["漫画", "PDF", "Word", "TXT / MD", "EPUB"];
const protoLabels = {
  smb: {
    kicker: "NAS  /  SMB",
    hint: "连接 SMB 共享目录，阅读漫画（含 ZIP/CBZ）和文档。",
    pathLabel: "共享路径",
    placeholder: "\\\\192.168.1.100\\共享目录\\漫画",
    userPlaceholder: "输入 SMB 账号",
  },
  local: {
    kicker: "DISK  /  LOCAL",
    hint: "直接读取服务器或 Docker 挂载的本地目录，免填账号密码。",
    pathLabel: "本地目录路径",
    placeholder: "/library/admin",
    userPlaceholder: "",
  },
  webdav: {
    kicker: "NET  /  WEBDAV",
    hint: "连接 NAS / Alist / Nextcloud 等 WebDAV 服务。",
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
  $("protoKicker").textContent = info.kicker;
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
  $("localRoots").hidden = !isLocal || !me?.local_roots?.length;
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
  box.hidden = activeProto !== "local" || !rootItems.length;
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
  itemSources = {};
  autoTranslate = false;
  translatingKeys.clear();
  setTransStatus("");
  $("transPanel").hidden = true;
  if (me) {
    me.lib_private = false;
    me.library_id = null;
    progress = JSON.parse(store["progress:" + me.name] || "{}");
  }
  $("spaceBanner").hidden = !me?.private_mode;
  $("whoSpaceBadge").hidden = !me?.private_mode;
  renderQuickLibraries();
  $("grid").replaceChildren();
  $("pages").replaceChildren();
  $("welcome").hidden = false;
  $("library").hidden = $("disconnect").hidden = $("reader").hidden = true;
  $("state").className = "";
  $("state").textContent = "未连接";
  document.body.style.overflow = "";
}

$("disconnect").onclick = async () => {
  try {
    me = await request("/logout", {});
    offline();
    connections();
  } catch (e) {
    alert(e.message);
  }
};

$("login").onsubmit = async (e) => {
  e.preventDefault();
  $("msg").textContent = "";
  $("submit").disabled = true;
  $("submit").firstChild.data = "正在连接…";
  const path = $("path").value.trim();
  const user = activeProto === "local" ? "" : $("user").value.trim();
  const pw = activeProto === "local" ? "" : $("pw").value;
  try {
    me = await request("/connect", {
      protocol: activeProto,
      path,
      user,
      pw,
      history: $("remember").checked,
      save: activeProto !== "local" && $("savepw").checked,
      save_library: $("saveLib").checked,
      library_name: $("saveLibName").value.trim(),
      private: !!(me?.private_mode && $("connectPrivate").checked),
    });
    $("pw").value = "";
    $("saveLib").checked = false;
    $("saveLibName").value = "";
    $("saveLibName").hidden = true;
    $("connectPrivate").checked = false;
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
    $("submit").firstChild.data = "连接并打开书架 ";
  }
};

function mergeServerProgress(serverProgress) {
  if (!serverProgress) return;
  for (const [k, v] of Object.entries(serverProgress)) {
    if (!progress[k] || (v.time || 0) >= (progress[k].time || 0)) {
      progress[k] = v;
    }
  }
  if (me && !me.lib_private) {
    const safeCopy = {};
    for (const [k, v] of Object.entries(progress)) {
      if (!privateItems.has(k)) safeCopy[k] = v;
    }
    store["progress:" + me.name] = JSON.stringify(safeCopy);
  }
}

function saveProgress(itemKey, pageNum) {
  const stamp = Date.now();
  progress[itemKey] = { page: pageNum, time: stamp };
  if (me && !me.lib_private && !privateItems.has(itemKey)) {
    const safeCopy = {};
    for (const [k, v] of Object.entries(progress)) {
      if (!privateItems.has(k)) safeCopy[k] = v;
    }
    store["progress:" + me.name] = JSON.stringify(safeCopy);
  }
  const existing = progressTimers.get(itemKey);
  if (existing) clearTimeout(existing);
  const id = setTimeout(() => {
    progressTimers.delete(itemKey);
    request("/progress", { key: itemKey, page: pageNum, time: stamp }).catch(() => {});
  }, 600);
  progressTimers.set(itemKey, id);
}

function updateHeaderState() {
  if (!me) {
    $("state").className = "";
    $("state").textContent = "未登录";
    return;
  }
  if (!me.connected) {
    $("state").className = "";
    $("state").textContent = me.private_mode ? "独立空间 · 未连接" : "未连接";
    return;
  }
  const activeLib = (me.libraries || []).find(
    (x) => me.library_id != null && String(x.id) === String(me.library_id)
  );
  const libLabel =
    me.library_id === "virtual:all"
      ? "全部书库"
      : me.library_id === "virtual:private"
      ? "仅独立空间"
      : activeLib?.name || folder || "已连接";
  $("state").className = "on";
  $("state").textContent = me.private_mode && me.lib_private ? `独立空间 · ${libLabel}` : libLabel;
}

async function poll(id) {
  clearTimeout(timer);
  const j = await request("/books?start=" + items.length);
  if (id !== epoch) return;
  if (me) {
    me.connected = true;
    me.lib_private = !!j.lib_private;
    me.library_id = j.library_id ?? me.library_id;
  }
  privateItems = new Set(me?.private_mode ? j.private_items || [] : []);
  $("welcome").hidden = true;
  $("library").hidden = $("disconnect").hidden = false;
  if (!items.length) {
    catalog = {};
    parsedMeta = {};
    itemSources = {};
    progress = j.lib_private ? {} : JSON.parse(store["progress:" + me.name] || "{}");
  }
  shelves = j.shelves || [];
  Object.assign(catalog, j.meta || {});
  Object.assign(parsedMeta, j.parsed || {});
  Object.assign(itemSources, j.item_sources || {});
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
  const raw = b[1].replace(/\.(?:zip|cbz)$/i, "").replace(/^\d{4,}\s*-\s*/, "");
  const found = raw.match(/^(?:\([^)]*\)\s*)?[\[【]([^\]】]+)[\]】]\s*(.+)$/);
  const parsed = parsedMeta[b[0]] || {};
  const meta = catalog[b[0]] || {};
  return {
    title: meta.title || parsed.title || found?.[2] || raw,
    author: meta.author || parsed.author || found?.[1] || "",
    lang: meta.lang || parsed.lang || "",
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
  if (m.lang) box.append(make("span", "langBadge", m.lang));
  for (const tag of m.tags) box.append(make("span", "tag", "# " + tag));
}

async function toggleItemsPrivate(keys, makePrivate) {
  if (!me?.private_mode) return false;
  const list = [...new Set(keys)].filter(Boolean);
  if (!list.length) return false;
  try {
    const res = await request("/private-items", { keys: list, private: !!makePrivate });
    privateItems = new Set(res.private_items || []);
    if (makePrivate && !me.lib_private) {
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

function resetLibrary() {
  activeShelf = null;
  filter = 0;
  limit = 60;
  batchMode = false;
  selectedKeys.clear();
  $("search").value = "";
  $("tagFilter").value = "";
  $("langFilter").value = "";
  catalog = {};
  parsedMeta = {};
  itemSources = {};
  shelves = [];
}

function selectSection(i, shelf = null) {
  filter = i;
  activeShelf = shelf;
  limit = 60;
  batchMode = false;
  selectedKeys.clear();
  $("search").value = "";
  $("tagFilter").value = "";
  $("langFilter").value = "";
  draw();
}

const navBtns = Array.from($("sections").children);
navBtns.forEach((b, i) => {
  b.onclick = () => selectSection(i);
});

async function toggleFavorite(key, e) {
  e?.stopPropagation();
  try {
    const res = await request("/shelves", { action: "favorite", key });
    Object.assign(catalog, res.meta || {});
    if (detail && detail[0] === key) paintDetail();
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
  $("batchToggle").hidden = !!filter;
  $("batchToggle").textContent = batchMode ? "完成整理" : "批量整理";
  $("batchBar").hidden = !batchMode || !!filter;
  $("batchCount").textContent = `已选 ${selectedKeys.size} 本`;
  $("batchPrivate").hidden = !me?.private_mode;
  $("batchUnprivate").hidden = !me?.private_mode;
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
  const keys = [...selectedKeys];
  if (!keys.length) return alert("请先勾选至少一本漫画。");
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
$("batchPrivate").onclick = () => toggleItemsPrivate([...selectedKeys], true);
$("batchUnprivate").onclick = () => toggleItemsPrivate([...selectedKeys], false);

function draw() {
  $("shelfArea").hidden = !!filter;
  updateBatchBar();

  const counts = [0, 0, 0, 0, 0];
  const perShelf = new Map();
  let favCount = 0;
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

  for (const b of items) {
    const i = kind(b);
    counts[i]++;
    const m = i ? null : info(b);
    if (m) {
      perShelf.set(m.shelf, 1 + (perShelf.get(m.shelf) || 0));
      if (m.favorite) favCount++;
    }
    if (i !== filter) continue;
    if (activeShelf === FAV_SHELF) {
      if (!m?.favorite) continue;
    } else if (activeShelf !== null && m?.shelf !== activeShelf) {
      continue;
    }
    if (m) {
      for (const t of m.tags) tags.add(t);
      if (m.lang) langs.add(m.lang);
    }
    const haystack = [b[1], b[4], m?.title, m?.author, m?.lang, m?.intro, ...(m?.tags || [])]
      .join(" ")
      .toLowerCase();
    if (!q || haystack.includes(q)) list.push(b);
  }

  navBtns.forEach((el, i) => {
    el.classList.toggle("selected", filter === i && activeShelf === null);
    el.replaceChildren(
      document.createTextNode(sectionLabels[i]),
      make("span", "number", counts[i])
    );
  });

  const rail = $("shelfList");
  rail.replaceChildren();
  const favBtn = make("button", activeShelf === FAV_SHELF ? "selected" : "");
  favBtn.append(make("span", "shelfLabel", "★ 已收藏"), make("span", "number", favCount));
  favBtn.onclick = () => selectSection(0, FAV_SHELF);
  rail.append(favBtn);

  for (const n of ["", ...shelves]) {
    const btn = make("button", activeShelf === n ? "selected" : "");
    btn.append(
      make("span", "shelfLabel", n || "未归架"),
      make("span", "number", perShelf.get(n) || 0)
    );
    btn.onclick = () => selectSection(0, n);
    rail.append(btn);
  }

  $("manageShelf").hidden = !activeShelf || activeShelf === FAV_SHELF;
  $("uploadBtn").hidden = !me?.editor || !!me?.library_id?.startsWith("virtual:");
  $("sectionName").textContent =
    activeShelf === null
      ? sectionLabels[filter]
      : activeShelf === FAV_SHELF
      ? "已收藏"
      : activeShelf || "未归架";

  // Continue reading strip (top 6 recently read comics)
  const contBar = $("continueBar");
  const contList = $("continueList");
  if (!filter && !activeShelf && !q && !batchMode) {
    const recent = items
      .filter((b) => !b[3] && progress[b[0]]?.page)
      .sort((a, b) => (progress[b[0]]?.time || 0) - (progress[a[0]]?.time || 0))
      .slice(0, 6);
    contList.replaceChildren();
    for (const rb of recent) {
      const rm = info(rb);
      const btn = make("button");
      const rimg = new Image();
      rimg.loading = "lazy";
      rimg.src = "/image/" + rb[0] + "/0";
      rimg.alt = rm.title;
      btn.append(
        rimg,
        make("span", "", rm.title),
        make("small", "", `第 ${progress[rb[0]].page} / ${rb[2]} 页`)
      );
      btn.onclick = () => openBook(rb);
      contList.append(btn);
    }
    contBar.hidden = !recent.length;
  } else {
    contBar.hidden = true;
  }
  $("search").placeholder = filter ? "搜索文件名或路径" : "搜索标题、作者、语言、编号或标签";
  $("sort").options[2].hidden = !!filter;
  if (filter && $("sort").selectedIndex === 2) $("sort").selectedIndex = 0;

  const langSel = $("langFilter");
  const prevLang = langSel.value;
  langSel.hidden = !!filter;
  langSel.replaceChildren(new Option("全部语言", ""));
  for (const l of [...langs].sort()) langSel.add(new Option(l, l));
  if (langs.has(prevLang)) langSel.value = prevLang;

  const sel = $("tagFilter");
  const prevTag = sel.value;
  sel.hidden = !!filter;
  sel.replaceChildren(new Option("筛选标签", ""));
  for (const t of [...tags].sort()) sel.add(new Option("# " + t, t));
  if (tags.has(prevTag)) sel.value = prevTag;

  let result = sel.value ? list.filter((b) => info(b).tags.includes(sel.value)) : list;
  if (!filter && langSel.value) {
    result = result.filter((b) => info(b).lang === langSel.value);
  }

  if ($("sort").selectedIndex === 1) {
    result.sort((a, b) => (progress[b[0]]?.time || 0) - (progress[a[0]]?.time || 0));
  } else if ($("sort").selectedIndex === 2) {
    result.sort((a, b) => b[2] - a[2]);
  } else {
    result.sort((a, b) => a[1].localeCompare(b[1], "zh-CN", { numeric: true }));
  }

  $("quantity").textContent = result.length + (filter ? " 份" : " 本");
  $("count").textContent = [
    currentProtocol.toUpperCase(),
    folder,
    scanning
      ? "扫描中…"
      : filter === 1 || filter === 4
      ? "仅查看"
      : filter
      ? "点击打开文档"
      : "点击封面阅读，点击文字查看详情",
    skipped ? "跳过 " + skipped + " 个目录或压缩包" : "",
  ]
    .filter(Boolean)
    .join("　·　");

  const grid = $("grid");
  const frag = document.createDocumentFragment();
  grid.classList.toggle("comicList", !filter);
  const sliced = result.slice(0, limit);
  lastVisibleComicKeys = !filter ? sliced.map((b) => b[0]) : [];

  for (const b of sliced) {
    const [key, name, total] = b;
    const pos = progress[key]?.page;
    if (filter) {
      const card = make("button");
      card.dataset.key = key;
      card.title = b[4];
      const subText = filter === 1 ? "仅查看" : filter === 4 ? "电子书" : pos ? "最近查看" : "文档";
      card.append(
        make("div", "cover " + b[3], b[3].toUpperCase()),
        make("b", "", name),
        make("small", "", subText)
      );
      if (me?.private_mode && privateItems.has(key)) {
        card.append(make("span", "docPrivBadge", "独立空间"));
      }
      if (me?.library_id?.startsWith("virtual:") && itemSources[key]) {
        card.append(make("span", "docSourceBadge", itemSources[key]));
      }
      card.onclick = () => openDoc(b);
      frag.append(card);
      continue;
    }

    const m = info(b);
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
    img.src = "/image/" + key + "/0";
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
      make("span", pos ? "reading" : "", pos ? (pos >= total ? "已读完" : "读至第 " + pos + " 页") : "未读"),
      actions
    );
    desc.replaceChildren(make("span", "comicName", m.title), by);
    if (m.intro) desc.append(make("span", "blurb", m.intro));
    if (badges.childElementCount) desc.append(badges);
    desc.append(foot);

    card.append(cover, desc);
    frag.append(card);
  }

  grid.replaceChildren(frag);
  if (!result.length) {
    grid.append(
      make(
        "p",
        "empty",
        scanning
          ? "正在读取书库…"
          : q || sel.value || langSel.value
          ? "没有匹配的结果"
          : activeShelf === FAV_SHELF
          ? "还没有收藏的漫画，点击 ☆ 即可收藏。"
          : activeShelf
          ? "书架是空的。在漫画详情中选择「编辑资料与书架」即可放入。"
          : "此目录没有" + sectionLabels[filter]
      )
    );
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

function paintDetail() {
  const m = info(detail);
  $("detailTitle").textContent = m.title;
  $("byline").textContent =
    "作者　" + (m.author || "未标注") + (m.lang ? "　·　语言 " + m.lang : "") + "　·　" + detail[2] + " 页";
  $("intro").textContent = m.intro || "暂无简介";
  $("resumeBook").textContent = progress[detail[0]] ? "继续阅读" : "开始阅读";
  $("favDetailBtn").textContent = m.favorite ? "★ 已收藏" : "☆ 收藏";
  $("favDetailBtn").classList.toggle("isFav", m.favorite);
  const isPriv = privateItems.has(detail[0]);
  $("privDetailBtn").hidden = !me?.private_mode;
  $("privDetailBtn").textContent = isPriv ? "移出独立空间" : "归入独立空间";
  $("privDetailBtn").classList.toggle("isFav", isPriv);
  badgeList($("detailTags"), m, detail[0]);
}

$("favDetailBtn").onclick = () => detail && toggleFavorite(detail[0]);
$("privDetailBtn").onclick = () =>
  detail && toggleItemsPrivate([detail[0]], !privateItems.has(detail[0]));

function showDetail(b) {
  detail = b;
  listOffset = scrollY;
  history.pushState({ detail: true }, "", "#details");
  $("browse").hidden = true;
  $("details").hidden = false;
  $("detailCover").src = "/image/" + b[0] + "/0";
  paintDetail();
  thumbnails($("strip"), b);
  window.scrollTo(0, 0);
}

function closeDetail() {
  if (!detail) return;
  detail = null;
  $("browse").hidden = false;
  $("details").hidden = true;
  $("strip").replaceChildren();
  $("detailCover").removeAttribute("src");
  if ($("gallery").open) $("gallery").close();
  if ($("editMeta").open) $("editMeta").close();
  draw();
  window.scrollTo(0, listOffset);
}

function readDetail(n) {
  detailOffset = scrollY;
  $("details").hidden = true;
  openBook(detail, n);
}

$("resumeBook").onclick = $("bigCover").onclick = () => readDetail();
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
    selectSection(0, name || null);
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
  $("comicLang").value = m.lang;
  $("summary").value = m.intro;
  $("labels").value = m.tags.join("，");
  const sel = $("destination");
  sel.replaceChildren(new Option("未归架", ""));
  for (const n of shelves) sel.add(new Option(n, n));
  sel.value = m.shelf;
  sel.add(new Option("＋ 新建书架", ""));
  $("inlineShelf").hidden = true;
  $("inlineShelf").value = "";
  $("metaPrivateWrap").hidden = !me?.private_mode;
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
  return bookKey + ":" + pageNum;
}

function getVisiblePages() {
  if (!book) return [];
  if (opts.webtoon) return [page];
  const [, , total] = book;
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
  const hasAny = pages.some((i) => pageTranslations.has(transKey(book[0], i)));
  const mode = getTransMode();
  $("translateBtn").classList.toggle("active", autoTranslate);
  $("translateBtn").textContent = autoTranslate ? "翻译:开" : "翻译";
  $("toggleTrans").hidden = !hasAny;
  $("retranslateBtn").hidden = !hasAny;
  $("transModeBtn").hidden = !hasAny;
  $("toggleTrans").textContent = showTranslation ? "隐藏译文" : "显示译文";
  $("transModeBtn").textContent = mode === "panel" ? "气泡" : "对照栏";
  $("transModeSelect").value = mode;
  renderTransPanel();
}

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
    const res = await request("/translate/" + key + "/" + pageNum + "/save", { blocks: updated });
    pageTranslations.set(transKey(key, pageNum), {
      mode: "blocks",
      blocks: res.blocks || [],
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
    const targetSrc = showTranslation ? entryData.image : "/image/" + key + "/" + pageNum;
    if (img.src !== targetSrc) img.src = targetSrc;
    img.classList.toggle("translatedImg", showTranslation);
    return;
  }

  const origSrc = "/image/" + key + "/" + pageNum;
  if (!img.getAttribute("src")?.startsWith(origSrc)) img.src = origSrc;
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
  if (translatingKeys.has(k)) return false;
  translatingKeys.add(k);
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
    translatingKeys.delete(k);
  }
}

async function ensureAutoTranslateForVisible() {
  if (!autoTranslate || !book) return;
  const targetBook = book;
  const pages = getVisiblePages();
  const pending = pages.filter((p) => !pageTranslations.has(transKey(targetBook[0], p)));
  if (pending.length) {
    setTransStatus("自动翻译中…");
    try {
      for (const p of pending) {
        if (!autoTranslate || book !== targetBook) return;
        await translatePageSilent(targetBook, p, false);
      }
      setTransStatus("已翻译", 2200);
    } catch (err) {
      setTransStatus("翻译失败：" + err.message, 4500);
    }
  }
  const nextPage = pages[pages.length - 1] + 1;
  if (autoTranslate && book === targetBook && nextPage <= targetBook[2]) {
    if (!pageTranslations.has(transKey(targetBook[0], nextPage))) {
      translatePageSilent(targetBook, nextPage, false).catch(() => {});
    }
  }
}

async function runTranslate(force = false) {
  if (!book) return;
  const targetBook = book;
  const pages = getVisiblePages();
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

$("translateBtn").onclick = () => {
  if (!book) return;
  autoTranslate = !autoTranslate;
  if (autoTranslate) {
    showTranslation = true;
    updateTransButtons();
    ensureAutoTranslateForVisible();
  } else {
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

function preloadAround(key, total, currentEnd) {
  for (let i = currentEnd + 1; i <= Math.min(total, currentEnd + 3); i++) {
    const pre = new Image();
    pre.src = "/image/" + key + "/" + i;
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
$("autoTurn").onchange = startAutoTurn;
$("resetDisplay").onclick = () => {
  opts.bright = 100;
  opts.warm = 0;
  opts.zoom = 100;
  store.opts = JSON.stringify(opts);
  applyDisplaySettings();
};
$("pretranslateBtn").onclick = async () => {
  if (!book) return;
  const targetBook = book;
  const btn = $("pretranslateBtn");
  btn.disabled = true;
  btn.textContent = "预翻译中…";
  try {
    const startPg = getVisiblePages().slice(-1)[0] + 1;
    for (let i = startPg; i <= Math.min(targetBook[2], startPg + 2); i++) {
      if (book !== targetBook) break;
      const k = transKey(targetBook[0], i);
      if (pageTranslations.has(k)) continue;
      const res = await request("/translate/" + targetBook[0] + "/" + i, { force: false });
      pageTranslations.set(k, {
        mode: res.mode || "blocks",
        blocks: res.blocks || [],
        image: res.image || "",
      });
    }
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "预翻译后 3 页";
  }
};

function openBook(b, n) {
  $("back").textContent = detail ? "‹ 详情" : "‹ 返回书库";
  book = b;
  autoTranslate = false;
  translatingKeys.clear();
  setTransStatus("");
  $("transPanel").hidden = true;
  currentBookmarks = [];
  $("title").textContent = info(b).title;
  $("range").max = b[2];
  $("reader").hidden = false;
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
  stopAutoTurn();
  $("autoTurn").value = "0";
  cleanupWebtoonObserver();
  autoTranslate = false;
  translatingKeys.clear();
  setTransStatus("");
  $("transPanel").hidden = true;
  book = null;
  $("reader").hidden = true;
  document.body.style.overflow = "";
  $("pages").replaceChildren();
  if (document.fullscreenElement) document.exitFullscreen();
  draw();
}

window.onpopstate = () => {
  if (book) {
    closeBook();
    if (detail) {
      $("details").hidden = false;
      $("resumeBook").textContent = "继续阅读";
      window.scrollTo(0, detailOffset);
    }
  } else if (detail) {
    closeDetail();
  }
};
$("back").onclick = () => history.back();

function showWebtoon(n) {
  cleanupWebtoonObserver();
  const [key, , total] = book;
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
    img.dataset.src = "/image/" + key + "/" + i;
    if (Math.abs(i - page) <= 3) img.src = img.dataset.src;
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
          ensureAutoTranslateForVisible();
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
  const [key, , total] = book;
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
        preloadAround(key, total, end);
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
    img.src = "/image/" + key + "/" + i;
    wrap.append(img, layer);
    if (pageTranslations.has(transKey(key, i))) {
      applyTranslationToWrap(wrap, key, i);
    }
    container.append(wrap);
  }
  updateBookmarkButton();
  updateTransButtons();
  ensureAutoTranslateForVisible();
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
  if (opts.webtoon) return;
  if (Date.now() - last > 350) side(e.clientX < innerWidth / 2 ? -1 : 1);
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
  if (e.key === "Escape" && !document.fullscreenElement) history.back();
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

function connections() {
  const sel = $("saved");
  sel.replaceChildren(new Option("选择历史连接", ""));
  $("savedBox").hidden = !me.history.length;
  for (const x of me.history) {
    const label = x.login ? `${x.saved ? "● " : ""}${x.login} · ${x.path}` : x.path;
    sel.add(new Option(label, x.id));
  }
  sel.selectedIndex = me.history.length ? 1 : 0;
  sel.onchange();
}

$("saved").onchange = () => {
  const rec = me.history.find((x) => x.id === $("saved").value * 1);
  $("forget").disabled = !rec;
  if (rec) {
    const proto = detectProtoFromPath(rec.path);
    setProtocol(proto, false);
    $("path").value = rec.path.startsWith("local://") ? rec.path.slice(8) : rec.path;
    $("user").value = rec.login || "";
    $("pw").value = "";
    $("pw").placeholder = rec.saved ? "已保存，留空使用" : proto === "webdav" ? "匿名可留空" : "输入账号密码";
    $("savepw").checked = !!rec.saved;
  } else {
    setProtocol(me?.local_roots?.length ? "local" : "smb", true);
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

function syncPrivateControls() {
  const pm = !!me?.private_mode;
  $("connectPrivateWrap").hidden = !pm;
  $("myLibPrivateWrap").hidden = !pm;
  $("exportPrivateWrap").hidden = !pm;
  $("clearPrivPw").hidden = !pm;
  $("spaceBanner").hidden = !pm;
  $("whoSpaceBadge").hidden = !pm;
  if (!pm) {
    $("connectPrivate").checked = false;
    $("myLibPrivate").checked = false;
    $("exportPrivate").checked = false;
  }
}

async function switchLibrary(item) {
  if (!item) return;
  try {
    $("msg").textContent = "";
    me = await request("/connect", { library_id: item.id });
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
    if (me?.private_mode) {
      out.push({
        id: "virtual:private",
        name: "仅独立空间",
        protocol: "vault",
        path: "仅查看独立空间书库与单本归入的作品",
        is_private: true,
        exists: true,
        virtual: true,
      });
    }
  }
  return out.concat(real);
}

function renderQuickLibraries() {
  const box = $("quickLibs");
  box.replaceChildren();
  const list = getDisplayLibraries();
  if (!list.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  for (const item of list) {
    const cls =
      "quickLibBtn" +
      (item.is_private ? " isPrivate" : "") +
      (item.virtual ? " virtualLibBtn" : "");
    const btn = make("button", cls);
    btn.type = "button";
    btn.disabled = item.protocol === "local" && item.exists === false;
    const tag = item.virtual
      ? item.is_private
        ? "独立聚合"
        : "聚合"
      : item.is_private
      ? "私密"
      : item.protocol.toUpperCase();
    btn.append(
      make("span", "libName", item.name),
      make("span", "libBadge", item.exists === false ? "待挂载" : tag)
    );
    btn.title = item.path;
    btn.onclick = () => switchLibrary(item);
    box.append(btn);
  }
}

function renderLibrarySwitcher() {
  const area = $("libSwitchArea");
  const box = $("libSwitchList");
  box.replaceChildren();
  const list = getDisplayLibraries();
  if (!list.length) {
    area.hidden = true;
    return;
  }
  area.hidden = false;
  for (const item of list) {
    const active = me?.library_id != null && String(me.library_id) === String(item.id);
    const cls =
      (active ? "selected " : "") +
      (item.is_private ? "isPrivate " : "") +
      (item.virtual ? "virtualLibBtn" : "");
    const btn = make("button", cls.trim());
    btn.type = "button";
    btn.disabled = item.protocol === "local" && item.exists === false;
    const label = make("span", "shelfLabel", item.name);
    const badge = make(
      "span",
      "number",
      item.virtual
        ? item.is_private
          ? "独立"
          : "全部"
        : item.exists === false
        ? "待挂载"
        : item.is_private
        ? "私密"
        : item.protocol.toUpperCase()
    );
    btn.append(label, badge);
    btn.title = item.path;
    btn.onclick = () => {
      if (!active) switchLibrary(item);
    };
    box.append(btn);
  }
}

$("saveLib").onchange = () => {
  $("saveLibName").hidden = !$("saveLib").checked;
};

async function enter(a) {
  me = a;
  store.lastUser = a.name;
  progress = a.lib_private ? {} : JSON.parse(store["progress:" + a.name] || "{}");
  $("gate").hidden = true;
  $("login").hidden = false;
  $("profile").hidden = false;
  $("profile").textContent = a.admin ? "管理中心" : "账号与书库";
  $("secret").value = "";
  updateHeaderState();
  syncPrivateControls();
  renderLocalRootChips();
  renderQuickLibraries();
  renderLibrarySwitcher();
  connections();
  if (a.connected) await poll(++epoch);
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
      })
    );
  } catch (err) {
    $("err").textContent = err.message;
  } finally {
    $("enter").disabled = false;
  }
};

function syncTranslateFields() {
  const engine = $("trEngine").value;
  const provider = $("trMtProvider").value;
  $("trOcrMtFields").hidden = engine !== "ocr_mt";
  $("trMangaFields").hidden = engine !== "manga_translator";
  $("trLlmFields").hidden = !(
    engine === "vision_llm" || (engine === "ocr_mt" && provider === "openai_text")
  );
  $("trLlmHint").hidden = engine !== "vision_llm";
  $("trMtAppWrap").hidden = !(engine === "ocr_mt" && provider === "baidu");
  $("trMtKeyWrap").hidden = !(engine === "ocr_mt" && provider !== "google" && provider !== "openai_text");
}

$("trEngine").onchange = syncTranslateFields;
$("trMtProvider").onchange = syncTranslateFields;

async function loadTranslateConfig() {
  try {
    const cfg = await request("/translate/config");
    translateEnabled = !!cfg.enabled;
    if (me?.admin) {
      $("trEngine").value = cfg.engine || "ocr_mt";
      $("trOcrLang").value = cfg.ocr_lang || "jpn+jpn_vert+eng";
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
      $("clearTrMtKey").hidden = !cfg.has_mt_key;
      $("clearTrKey").hidden = !cfg.has_llm_key;
      $("trState").textContent = cfg.enabled
        ? `当前状态：已启用（引擎：${cfg.engine}）`
        : "当前状态：未启用（请补全当前引擎所需参数）";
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
      const row = document.createElement("div");
      const label = `${s.name}${s.current ? "（当前）" : ""} · ${s.ip || "-"}`;
      row.append(make("strong", "", label));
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
      const row = document.createElement("div");
      const dt = new Date(log.time).toLocaleString();
      row.append(
        make("strong", "", `${dt} · ${log.user} · ${log.event}${log.detail ? " (" + log.detail + ")" : ""}`),
        make("small", "", log.ip || "")
      );
      box.append(row);
    }
  } catch (err) {
    box.append(make("small", "", err.message));
  }
}

function syncMyLibProtoFields() {
  const isLocal = $("myLibProto").value === "local";
  $("myLibUser").hidden = isLocal;
  $("myLibPw").hidden = isLocal;
  $("myLibPath").placeholder = isLocal
    ? "本地目录路径（必须在已授权目录内）"
    : $("myLibProto").value === "smb"
    ? "\\\\192.168.1.100\\共享目录\\漫画"
    : "https://192.168.1.100:5006/comics";
}
$("myLibProto").onchange = syncMyLibProtoFields;

function renderMyLibraries() {
  const box = $("myLibsList");
  box.replaceChildren();
  const list = me?.libraries || [];
  if (!list.length) {
    box.append(make("small", "", "暂无已保存的书库。"));
    return;
  }
  for (const item of list) {
    const row = make("div", "libRow");
    const info = make("div", "libMeta");
    const title = make("strong", "", item.name);
    const meta = make(
      "small",
      "",
      `${item.protocol.toUpperCase()} · ${item.path}${item.is_private ? " · 私密" : ""}`
    );
    info.append(title, meta);
    const status = make(
      "span",
      "libStatus " + (item.exists === false ? "pending" : "ok"),
      item.exists === false ? "待挂载" : "已就绪"
    );
    row.append(info, status);
    const openBtn = make("button", "", "进入");
    openBtn.type = "button";
    openBtn.disabled = item.protocol === "local" && item.exists === false;
    openBtn.onclick = () => {
      $("settings").close();
      switchLibrary(item);
    };
    row.append(openBtn);
    if (item.can_delete) {
      const del = make("button", "dangerBtn", "删除");
      del.type = "button";
      del.onclick = async () => {
        if (!confirm(`确认删除书库「${item.name}」？`)) return;
        try {
          const res = await request("/libraries/delete", { id: item.id });
          me.libraries = res.libraries || [];
          renderMyLibraries();
          renderQuickLibraries();
          renderLibrarySwitcher();
          if (me.admin) loadAdminLibraries();
        } catch (err) {
          $("notice").textContent = err.message;
        }
      };
      row.append(del);
    }
    box.append(row);
  }
}

$("myLibForm").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const res = await request("/libraries", {
      name: $("myLibName").value.trim(),
      protocol: $("myLibProto").value,
      path: $("myLibPath").value.trim(),
      login: $("myLibUser").value.trim(),
      pw: $("myLibPw").value,
      is_private: !!(me?.private_mode && $("myLibPrivate").checked),
    });
    me.libraries = res.libraries || [];
    $("myLibForm").reset();
    syncMyLibProtoFields();
    renderMyLibraries();
    renderQuickLibraries();
    renderLibrarySwitcher();
    if (me.admin) loadAdminLibraries();
    $("notice").textContent = "书库已添加。";
  } catch (err) {
    $("notice").textContent = err.message;
  }
};

function syncAdminLibProtoFields() {
  const isLocal = $("admLibProto").value === "local";
  $("admLibUser").hidden = isLocal;
  $("admLibPw").hidden = isLocal;
  $("admLibCreateDirWrap").hidden = !isLocal;
  $("admLibPath").placeholder = isLocal
    ? "容器路径（如 /library/alice）"
    : $("admLibProto").value === "smb"
    ? "\\\\192.168.1.100\\共享目录\\漫画"
    : "https://192.168.1.100:5006/comics";
}
$("admLibProto").onchange = syncAdminLibProtoFields;

async function loadAdminLibraries() {
  const box = $("adminLibsList");
  box.replaceChildren();
  try {
    const res = await request("/libraries?scope=admin");
    const list = res.libraries || [];
    if (!list.length) {
      box.append(make("small", "", "尚未登记任何书库。"));
      return;
    }
    for (const item of list) {
      const row = make("div", "libRow adminLibRow");
      const info = make("div", "libMeta");
      const scopeLabel = item.is_private
        ? "私密"
        : item.owner
        ? `专属:${item.owner}`
        : item.allowed_users
        ? `公共:${item.allowed_users}`
        : "公共:全员";
      info.append(
        make("strong", "", `${item.name}（${scopeLabel}）`),
        make("small", "", `${item.protocol.toUpperCase()} · ${item.path}`)
      );
      if (item.protocol === "local" && item.exists === false) {
        const snippet = `- /宿主机路径:${item.path}`;
        const code = make("code", "dockerSnippet", snippet);
        info.append(code);
      }
      const status = make(
        "span",
        "libStatus " + (item.exists === false ? "pending" : "ok"),
        item.exists === false ? "待挂载" : "已就绪"
      );
      const del = make("button", "dangerBtn", "删除");
      del.type = "button";
      del.onclick = async () => {
        if (!confirm(`确认删除书库登记「${item.name}」？`)) return;
        try {
          const r = await request("/libraries/delete", { id: item.id });
          me.libraries = r.libraries || [];
          renderQuickLibraries();
          renderLibrarySwitcher();
          renderMyLibraries();
          await loadAdminLibraries();
        } catch (err) {
          $("notice").textContent = err.message;
        }
      };
      row.append(info, status, del);
      box.append(row);
    }
  } catch (err) {
    box.append(make("small", "", err.message));
  }
}

$("adminLibForm").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const res = await request("/libraries", {
      name: $("admLibName").value.trim(),
      protocol: $("admLibProto").value,
      path: $("admLibPath").value.trim(),
      owner: $("admLibOwner").value.trim(),
      allowed_users: $("admLibAllowed").value.trim(),
      login: $("admLibUser").value.trim(),
      pw: $("admLibPw").value,
      create_dir: $("admLibCreateDir").checked,
    });
    me.libraries = res.libraries || [];
    $("adminLibForm").reset();
    $("admLibCreateDir").checked = true;
    syncAdminLibProtoFields();
    renderQuickLibraries();
    renderLibrarySwitcher();
    renderMyLibraries();
    await loadAdminLibraries();
    $("notice").textContent =
      res.library?.exists === false
        ? "已登记路径（待挂载），请按列表中的 Docker 映射行挂载后重启容器。"
        : "书库已登记并就绪。";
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
  if (!confirm("确认清除独立空间密码？已保存的私密远程凭据密码将被清空。")) return;
  try {
    me = await request("/private-password", {
      action: "clear",
      normal_pw: normalPw,
    });
    $("privatePassForm").reset();
    syncPrivateControls();
    renderQuickLibraries();
    renderLibrarySwitcher();
    renderMyLibraries();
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

function selectSettingsTab(tabName) {
  const isAdmin = !!me?.admin;
  let target = tabName;
  if (!isAdmin && target?.startsWith("admin-")) target = "mylibs";
  if (!target) target = isAdmin ? "admin-libs" : "mylibs";
  activeSettingsTab = target;
  for (const btn of $("settingsTabs").querySelectorAll("button")) {
    const isAdminBtn = btn.classList.contains("adminTab");
    btn.hidden = isAdminBtn && !isAdmin;
    btn.classList.toggle("selected", btn.dataset.tab === target);
  }
  for (const panel of $("settings").querySelectorAll(".tabPanel")) {
    panel.hidden = panel.dataset.panel !== target;
  }
  if (target === "mylibs") renderMyLibraries();
  else if (target === "security") loadSessions();
  else if (target === "admin-libs" && isAdmin) loadAdminLibraries();
  else if (target === "admin-users" && isAdmin) users({});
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
  $("who").textContent = me.name + (me.admin ? " · 管理员" : me.editor ? " · 可编辑" : " · 只读");
  $("adminarea").hidden = !me.admin;
  syncPrivateControls();
  syncMyLibProtoFields();
  syncAdminLibProtoFields();
  const nextTab = preferredTab || activeSettingsTab || (me.admin ? "admin-libs" : "mylibs");
  selectSettingsTab(nextTab);
  $("settings").showModal();
}

$("profile").onclick = () => openSettingsModal();
$("openLibSettings").onclick = () =>
  openSettingsModal(me?.admin ? "admin-libs" : "mylibs");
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
  $("userHomePath").value = nick ? `${baseRoot}/${nick}` : "";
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
  $("userRoots").hidden = false;
  $("cancelReset").hidden = true;
  $("userSubmit").textContent = "创建普通账号";
}

$("cancelReset").onclick = () => {
  resetForm();
  $("notice").textContent = "";
};

async function users(data) {
  try {
    const result = await request("/admin", data);
    $("people").replaceChildren();
    for (const u of result.users) {
      if (u.name === me.name || u.name === "admin") continue;
      const row = document.createElement("div");
      const roleText = !u.active ? "已停用" : u.admin ? "管理员" : u.editor ? "可编辑" : "只读";
      const rootHint = u.local_roots ? ` [${u.local_roots}]` : "";
      const nameEl = make("strong", "", u.name + " · " + roleText + rootHint);
      row.append(nameEl);

      const actions = [
        ["editor", u.editor ? "改只读" : "允许编辑"],
        ["roots", "目录权限"],
        ["admin", u.admin ? "取消管理员" : "设管理员"],
        ["active", u.active ? "停用" : "启用"],
        ["reset", "重置密码"],
        ["delete", "删除"],
      ];
      for (const [action, label] of actions) {
        const b = make("button", action === "delete" ? "dangerBtn" : "", label);
        b.onclick = () => {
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
            $("userRoots").hidden = true;
            $("cancelReset").hidden = false;
            $("initial").focus();
            $("newuser").dataset.reset = "1";
            $("userSubmit").textContent = "确认重置密码";
            $("notice").textContent = "重置会清除此用户保存的远程密码。";
            return;
          }
          const msg =
            action === "delete"
              ? `确认彻底删除账号「${u.name}」及其书架、进度、书签和历史记录？此操作不可撤销。`
              : `确认对 ${u.name} 执行「${label}」？该用户需要重新登录。`;
          if (confirm(msg)) users({ action, name: u.name });
        };
        row.append(b);
      }
      $("people").append(row);
    }
    if (data.action) {
      $("notice").textContent = "账号设置已更新。";
      resetForm();
      if (data.action === "create" || data.action === "delete") {
        loadAdminLibraries();
      }
    }
  } catch (e) {
    $("notice").textContent = e.message;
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
      engine: $("trEngine").value,
      ocr_lang: $("trOcrLang").value,
      mt_provider: $("trMtProvider").value,
      mt_base: $("trMtBase").value.trim(),
      mt_app_id: $("trMtAppId").value.trim(),
      mt_key: $("trMtKey").value.trim(),
      manga_base: $("trMangaBase").value.trim(),
      api_base: $("trBase").value.trim(),
      api_key: $("trKey").value.trim(),
      model: $("trModel").value.trim(),
      target_lang: $("trLang").value.trim(),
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
function updateDocPrivateButton() {
  if (!entry || !me?.private_mode) {
    $("docPrivateBtn").hidden = true;
    return;
  }
  const isPriv = privateItems.has(entry[0]);
  $("docPrivateBtn").hidden = false;
  $("docPrivateBtn").textContent = isPriv ? "移出独立空间" : "归入独立空间";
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
  for (const id of ["mdMode", "docPrivateBtn", "docDownload", "pdfTools", "pdfHits", "docBackups", "epubBar", "wordMode", "typeTools", "paging", "edit", "sync", "preview"]) {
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
