# MoyuWeb（墨屿私人书房）交接文档

> 生成时间：2026-12-28 · 适用基线：`main` @ `b68ab2b`（标签 `v1.2.3`）

---

## 一、项目概览与发布状态

| 项目 | 当前值 |
| --- | --- |
| 仓库 | `https://github.com/Azexx02/Moyu_library.git`（`origin`） |
| 主分支 | `main`（发布目标 **`v1.3.0`**） |
| 最新标签 | **`v1.3.0`**（推送后触发 GHCR 多架构镜像构建与 Android APK Release 上传） |
| GHCR 镜像 | `ghcr.io/azexx02/moyu_library`（以及 `-web`、`-office`） |
| 镜像架构 | `linux/amd64`, `linux/arm64`（仅在 `v*` 标签或手动 dispatch 时构建，见 `.github/workflows/docker-publish.yml`） |
| 版本序列 | `v1.0.0` → `v1.0.1` → `v1.1.0` → `v1.1.1` → `v1.2.0` → `v1.2.1` → `v1.2.2` → `v1.2.3` → `v1.3.0` |
| 单测基线 | Python 88 tests OK（`skipped=1`，本机无 LibreOffice 跳过 1 个 Office 用例）+ Android JVM 6 tests OK |

### 近期关键提交
- `b68ab2b`（`v1.2.3`）：修复「继续阅读」退出到详情页（含阅读器 `详情` 快捷按钮）、自动翻译升级为「防抖 + 单并发锁 + 最新页优先 + 空闲续翻」、移除「预翻译后 3 页」、理顺 LaMa 勾选框文案。
- `b3f28e2`（`v1.2.2`）：修复 `.dockerignore` 排除 `scripts/prefetch_onnx_models.py` 导致的镜像构建失败。
- `f1f0e2d`（`v1.2.1`）：共享翻译缓存（预翻译与实时气泡统一复用）、4 种重嵌/重译模式、上传其他语言版本与 CBZ 下载、彻底移除前端「气泡版」多语言语义。
- `2f22d41`（`v1.2.0`）：移除 Tesseract，内置 ONNX starter pack（~35.5 MB）与霞鹜漫黑字体，新增全页 LaMa 后台嵌字与 Vision LLM 全语种模式。

---

## 二、核心目录与模块地图

```text
MoyuWeb/
├── moyu/
│   ├── __init__.py
│   ├── config.py                # 环境变量配置、网段/路径校验
│   ├── db.py                    # SQLite 初始化、自动迁移（含 book_variants.render_mode）
│   ├── accounts.py              # 账号鉴权、双密码独立空间、在线会话管理、CLI 重置密码
│   ├── libraries.py             # 逻辑书库、多存储源（本地 / SMB / WebDAV）与空间隔离
│   ├── storage.py               # 统一存储后端实现、备份与上传
│   ├── archives.py              # ZIP/CBZ 原生 + RAR/CBR/7Z/CB7 统一读取与解压缓存
│   ├── metadata.py              # 文件名解析、ComicInfo.xml / info.json 刮削
│   ├── library.py               # 目录/压缩包扫描、自然排序、图片魔数校验
│   ├── shelves.py               # 书架、收藏、书签、批量整理、进度同步、导出/导入
│   ├── documents.py             # TXT/MD/DOC/DOCX/PDF/EPUB 解析、插图、搜索、.bak 管理
│   ├── onnx_ocr.py              # 内置 ONNX 识别包 + 可选 charspot_small / 全页 LaMa 管理
│   ├── typeset.py               # 自适应横/竖排嵌字、字体校验与优先级、WebP 输出
│   ├── translate.py             # 两层解耦翻译（识别层 + 翻译层）与共享缓存读写
│   ├── variants.py              # 侧车多语言版本、后台批处理队列、4 模式重嵌、上传与 CBZ 导出
│   ├── sysconfig.py             # 管理中心热更新系统设置（反代/网段/WebDAV/日志）
│   ├── convert.py               # 独立 LibreOffice 转换服务（严格纯标准库）
│   ├── server.py                # aiohttp Web 工厂、路由注册、ETag/no-store/CSRF 中间件
│   ├── entrypoint.py            # 启动入口、证书/初始管理员、reset-password、健康检查
│   └── static/                  # 纯原生前端（index.html / app.js / style.css / manifest / sw.js / icon.svg）
├── scripts/
│   ├── generate_checksums.py    # 重新生成 SHA256SUMS
│   └── prefetch_onnx_models.py  # Docker 构建时预下载并校验 ONNX starter pack 与霞鹜漫黑字体
├── deploy/systemd/              # Ubuntu 24.04 裸机安装脚本与 systemd unit
├── tests/                       # 10 个测试模块（共 86 个用例）
├── wheels/                      # 离线安装用 Linux x86_64 cp312 wheel 包（已入库，勿误删）
├── Dockerfile                   # 多阶段构建：base / office / web / all-in-one（默认）
├── docker-compose.yml           # 单容器一体化部署（mem_limit: 4g，适配后台全页 LaMa）
├── docker-compose.isolated.yml  # 双容器隔离部署（office 断网）
├── docker-compose.build.yml     # 本地源码构建覆盖文件
├── .env.example                 # 环境变量模板
├── requirements.txt             # 运行时依赖
├── requirements-offline.txt     # 离线 hash 锁定依赖（与 wheels/ 对应）
└── SHA256SUMS                   # 分发文件完整性校验清单（install.py --check 读取）
```

---

## 三、核心设计不变量（后续修改不可破坏）

1. **严格双空间术语与隔离（普通空间 / 独立空间）**：
   - 系统中**没有**“隐私空间”这一概念，统一称为**普通空间 / 独立空间**。
   - 共享书库及其作品不能归入独立空间；独立空间响应必须带 `Cache-Control: no-store`，且不写入浏览器 `localStorage` 或 Service Worker 缓存。
   - 管理员后台无法查看其他用户的个人或独立空间书库。
2. **原书只读保护与侧车目录**：
   - 所有后台嵌字版和用户上传的其他语言版均存于 `<state_dir>/translated_books/<scope>/<book>/<lang_slug>/`，**严禁修改 `/library` 原文件**。
   - `scope` 区分 `shared`（普通空间公共书库）与 `user:<owner>` + `is_private=1`（个人/独立空间）。
3. **默认本地目录约定**：
   - `MOYU_LOCAL_ROOTS=/library` 为全局上限；管理员默认 `/library/admin/default`，普通用户默认建议 `/library/<用户名>/default`，公共书库 `/library/shared:ro`。
   - `MOYU_DEFAULT_USER_LOCAL_ROOTS` 默认为 `none`（最小权限）。
4. **`moyu/convert.py` 必须 100% 仅依赖 Python 标准库**（用于断网 `office` 容器）。
5. **前端安全与规范**：
   - `moyu/static/app.js` **零 `innerHTML` 赋值**，统一纯 DOM（`make()` + `textContent`）。
   - 保持 LF 换行；修改任何被校验文件后必须重新运行 `scripts/generate_checksums.py` 并通过 `deploy/systemd/install.py --check`。

---

## 四、翻译与多语言子系统设计（v1.2.x）

### 1. 两层解耦架构
- **第一层（识别/擦字）**：
  - `onnx`（默认，Docker 内置 ~35.5 MB starter pack）：
    - `detector`：`ogkalu/comic-text-and-bubble-detector/detector-v4-s_int8.onnx`（11.1 MB）
    - `charspot_nano`：`muscgab/manga-ocr-charspot-v2-nano/model.onnx`（7.8 MB）
    - `ppocrv5`：`PaddlePaddle/PP-OCRv5_mobile_rec_onnx/inference.onnx`（16.5 MB）
    - 可选按需下载（存可写 `<state_dir>/models/onnx/`）：`charspot_small`（41.8 MB）、`lama`（`lama-manga-dynamic.onnx`，206 MB，**仅后台批处理使用，空闲自动卸载**）。
  - `vision_llm`：OpenAI 兼容视觉大模型，覆盖西班牙语/法语/德语/俄语/韩语/泰语等全语种。
  - `manga_translator`：外置 `manga-image-translator` HTTP 服务。
- **第二层（翻译，均未内置进镜像，按需对接外部或自建服务）**：
  - `deeplx` / `deepl` / `libretranslate` / `baidu` / `google`（免 Key） / `llm`（OpenAI 兼容纯文本口语化翻译，如 SakuraLLM / Ollama）。
- **内置字体**：`LXGWMarkerGothic-Regular.ttf`（霞鹜漫黑，~3.45 MB，SIL OFL 1.1），支持在后台上传自定义 `.ttf/.otf/.ttc`（≤ 40 MB）。

### 2. 预翻译缓存 vs 多语言版本边界
`book_variants.render_mode` 有三种取值，语义严格区分：
- **`bubble`（整本预翻译）**：仅写入共享 `translations` 缓存和 `{p:04d}.json`，**不**生成 `[语言2]` 标签，**不**出现在 `#readerLangSelect`。在详情页 `#pretransList` 中展示进度，进入漫画后点「翻译」或「自动译」直接命中缓存；可一键「生成 LaMa 嵌字版」。
- **`lama`（多语言嵌字版）**：生成烧录后的 `.webp` 图片，计入 `[语言1][语言2]` 多语言标签、筛选栏及阅读器版本切换器。支持**勾选 LaMa AI 擦字**或**不勾选纯底色覆盖**。
- **`uploaded`（用户上传语言版）**：用户上传的压缩包（`ZIP/CBZ/RAR/CBR/7Z/CB7`），按自然序与图片魔数解包至侧车目录，允许与原书页数不同；自动隐藏不适用的「校对重嵌 / 重译此页 / 重嵌 / 重译」按钮。

### 3. 4 种重嵌 / 重译模式（`#rebuildVariantDialog` / `rebuild_mode`）
- `changed`（仅重嵌修改页）：比对共享 `translations` 缓存与 `{p:04d}.json`，只删除并重嵌改动页或缺失页，**零额外 OCR/MT 调用**。
- `retypeset`（全部重新嵌字）：清空旧嵌字图，复用最新共享缓存整本重嵌，**零额外 OCR/MT 调用**。
- `retranslate`（全部重新翻译）：强制重跑 OCR + 翻译更新共享缓存，不覆盖现有嵌字图。
- `retranslate_bake`（全部重翻并重新嵌字）：清空旧嵌字图与旧 `.json`，全本强制重翻并重新擦字嵌字。

### 4. 自动翻译队列（`moyu/static/app.js`）
- `translatingKeys` 为 `Map`（保存进行中的请求 Promise），翻页命中正在预翻的页面时直接复用。
- `ensureAutoTranslateForVisible()`：`450 ms` 防抖（开启开关时 `0 ms`）+ `autoTransBusy` 单并发锁 + `autoTransNeedsRestart` 最新页优先（快速连翻跳过中间页，中速连翻仅追最新停留页）+ 停留 `800 ms` 后每隔 `350 ms` 空闲连续往后预翻。

---

## 五、关键 API 与前端入口速查

| 路由 | 用途 |
| --- | --- |
| `POST /translate/{key}/{page}` | 实时翻译单页（命中预翻译共享缓存直接返回） |
| `POST /translate/{key}/{page}/save` | 保存手动校对的译文气泡至共享缓存 |
| `GET /variants/{key}` | 查询本书全部版本/预翻译任务及 `lama_ready` 状态 |
| `POST /variants/{key}/start` | 启动预翻译（`render_mode="bubble"`）、嵌字（`"lama"`）或 4 种 `rebuild_mode` |
| `POST /variants/{key}/upload` | 上传其他语言版本压缩包（`multipart/form-data`：`lang`, `file`） |
| `GET /variants/{key}/{page}/blocks?lang=` | 读取指定版本该页的气泡 JSON（供「校对重嵌」弹窗使用） |
| `POST /variants/{key}/{page}/rebake` | 单页重译或携带 `blocks` 保存校对并立即重嵌 |
| `GET /variants/{key}/export?lang=` | 打包下载嵌字版或上传版为 CBZ |
| `GET /image/{key}/{n}?variant=<lang>` | 读取多语言版本图片（按实际 MIME 返回，私有版本 `no-store`） |

---

## 六、开发、校验与发版命令（Windows PowerShell 5.1）

> PowerShell 5.1 不支持 `&&` / `||`，请用 `;` 并检查 `$LASTEXITCODE`；运行 Python 建议加 `-B` 避免生成 `__pycache__`。

```powershell
# 1. 重新生成校验和并检查分发完整性
python -B scripts/generate_checksums.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
python -B deploy/systemd/install.py --check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# 2. 前端语法与零 innerHTML 赋值检查
node --check moyu/static/app.js
Select-String -Path moyu/static/app.js -Pattern "innerHTML\s*="

# 3. 运行全量单元测试（预期 86 tests OK, skipped=1）
python -B -m unittest discover -s tests -q

# 4. 发版（仅在推送 v* 标签时触发 GHCR 多架构构建）
git tag -a v1.2.4 -m "Release v1.2.4: ..."
git push origin main; git push origin v1.2.4
```

---

## 七、已踩坑记录与环境说明

1. **`.dockerignore` 陷阱**：BuildKit 下写 `scripts` 会阻止 `!scripts/prefetch_onnx_models.py` 生效，必须保持 `scripts/*` + `!scripts/prefetch_onnx_models.py`（已在 `v1.2.2` 修复）。
2. **`ArchiveHandle` 不是上下文管理器**：使用 `open_path_archive()` 必须用 `try ... finally: ah.close()`，不能用 `with`。
3. **嵌字缓存优先级**：`_run_single_job()` 的 `lama` 分支必须**优先读 `get_shared_cached_blocks()`**，缺失时再回退 `{p:04d}.json`，否则阅读器里的手动校对无法带入后续重嵌。
4. **阅读器导航栈**：从「继续阅读」进入阅读器走 `openFromContinue()`，会先 `pushState(#details)` 再 `openBook()`，确保退出时先回详情页再回书库；从封面直接进入则显示顶栏 `详情` 按钮（`#toDetailBtn`）。
5. **本地开发环境限制**：本机为 Windows 11 + Python 3.12.10 + Node v24.13.0，未安装 `docker`、`libreoffice`、`gh` CLI，因此无法本地构建镜像或运行 LibreOffice 转换测试（对应 1 个用例自动 skip）。
6. **`wheels/` 目录**：内含 Linux x86_64 cp312 离线安装依赖，与 `requirements-offline.txt` 及 `SHA256SUMS` 对应，请勿误删。

---

## 八、后续可选优化项

- 若需为 `app.js` 的单并发自动翻译队列和 `openFromContinue()` 补齐自动化覆盖，可考虑引入轻量 Node / Playwright 冒烟脚本（不依赖重型浏览器常驻）。
- 当前 `moyu/static/app.js` 体积约 5,400 行，后续功能继续增长时可评估按模块拆分静态 JS（需同步更新 `index.html`、`sw.js` 与 `SHA256SUMS`）。
- 实机部署后可重点关注全页 LaMa（`max_side=2048`）在 4 GB 内存上限下的长条漫切片峰值内存，以及 `charspot_nano` vs `charspot_small` 的日漫竖排识别对比。

## 九、近期新增特性（Android 手机客户端 / 移动端修复 / 管理员改名改密）

- **Android 原生手机客户端（`android/`，包名 `com.moyu.reader`）**：
  - 按用户要求不保留桌面客户端，桌面端直接使用网页；手机端采用 **Kotlin + Jetpack Compose 1.5.4 + Material 3 1.1.2**（AGP 8.2.0 / Gradle 8.2 / Kotlin 1.9.20 / SDK 34 / minSdk 26）。
  - 支持通过 Android SAF 直接阅读**手机本地**漫画目录、`CBZ/ZIP`、`PDF`（原生 `PdfRenderer`）、`EPUB` 与 `TXT/MD`，含离线书架、继续阅读、收藏、书签、亮度/暖色护眼、音量键翻页、沉浸隐藏系统栏、以及内嵌 WebView 远程 MoyuWeb 多服务器切换。
  - 新增远程书房**离线缓存（下载）**：`OfflineCacheManager` 接管 WebView 下载并支持从 `/books` 弹窗一键缓存原版 CBZ、已精译多语言版本及文档至 `filesDir/offline_cache/`（`file://` 零拷贝直读）；服务端 `GET /download/book/{key}` 支持将文件夹漫画与非 ZIP 压缩包（`?format=cbz`）实时打包为 CBZ 并返回 `Content-Length`。
  - 构建：`android\gradlew.bat testDebugUnitTest assembleDebug`（产物 `android/app/build/outputs/apk/debug/app-debug.apk`，已在 `.gitignore` 与 `generate_checksums.py` 中排除）。
- **手机端阅读器顶栏自动翻译防溢出修复**：
  - `<= 900px` 下 `#transStatus` 改为顶栏下方居中悬浮胶囊，不挤占横向空间；`.readerNavTop` 与 `.readerNavTools` 增加横向滚动与最小宽度约束，`#title` 改为 `flex: 1 1 0; min-width: 0;`。
- **管理员改用户名 / 改密码（支持自己与所有其他账号）**：
  - `/admin` 新增 `action: "rename"`（原子迁移所有用户表、`libraries.allowed_users`、`book_variants.scope`、磁盘侧车目录与 `settings.primary_admin`，保留当前操作管理员会话），`action: "reset"` 允许管理员修改自己及他人密码（改自己时保留 `dek` 与已保存的远程连接密码）。
  - `bootstrap_admin()` 与 `ensure_admin()` 改为检查 `has_any_admin()`，避免重命名 `admin` 后重启重新创建默认 `admin`。
- **阅读器体验增强**：
  - 沉浸模式（轻点画面中央 24% 或按 `H` 隐藏/显示工具栏）、点击底部页码 `#num` 或按 `G` 快速跳页、快捷键（`F`/`B`/`T`/`O`/`?`）与 `#shortcutsDialog`。
