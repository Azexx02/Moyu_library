# 墨屿私人书房 · MoyuWeb

局域网私人漫画与文档阅读器，支持 **SMB 共享**、**本地目录**（含 Docker 挂载卷）、**WebDAV** 三种存储方式；支持 **ZIP / CBZ / RAR / CBR / 7Z / CB7 漫画压缩包直读**、**`ComicInfo.xml` / `info.json` 元数据刮削**、**EPUB 电子书（含插图）**、**PDF 目录大纲与全文搜索**、**Markdown 渲染编辑**、**机翻/本地优先的多引擎漫画内嵌翻译**、**收藏/书签/批量整理**、**跨设备进度同步与个人数据导出/导入**、**在线会话管理与审计日志**、**授权文件上传与原件下载**、**`.bak` 备份可视化管理**及 **PWA 桌面安装**。

Docker 镜像已内置 **LibreOffice**、**ONNX 漫画检测与 OCR 轻量包（气泡检测 + 日漫 `charspot_nano` + 中英多语 `ppocrv5`，约 35.5 MB）**、**霞鹜漫黑漫画字体**、**7zip / bsdtar**、中文字体与时区数据，**宿主机无需额外安装任何组件**。支持**逻辑书库与多存储源一键无缝切换**、**多语言嵌字/上传/下载版本**及**双密码隐藏式独立空间**。

## 目录结构

```text
MoyuWeb/
├── moyu/                        # Python 主包
│   ├── __init__.py
│   ├── config.py                # 环境变量配置与网段校验
│   ├── db.py                    # SQLite 初始化、自动迁移、缓存与审计日志表
│   ├── accounts.py              # 账号鉴权、双密码独立空间、在线会话管理与 CLI 重置密码
│   ├── libraries.py             # 逻辑书库与多存储源管理（本地 / SMB / WebDAV）及独立空间隔离
│   ├── storage.py               # 统一存储后端（SMB / 本地目录 / WebDAV）与备份/上传
│   ├── archives.py              # 统一压缩包读取（ZIP/CBZ 原生 + RAR/CBR/7Z/CB7）
│   ├── metadata.py              # 文件名解析、ComicInfo.xml / info.json 元数据刮削
│   ├── library.py               # 目录与多格式压缩包扫描、侧车元数据刮削
│   ├── shelves.py               # 书架、收藏、书签、批量整理、进度同步、导出/导入
│   ├── documents.py             # TXT/MD/DOC/DOCX/PDF/EPUB 解析、插图、搜索、备份管理
│   ├── onnx_ocr.py              # 内置 ONNX 检测/OCR 与可选 charspot_small / 后台全页 LaMa 擦字
│   ├── typeset.py               # 自适应横/竖排嵌字、字体校验与优先级、WebP 输出
│   ├── translate.py             # 两层解耦翻译（识别层 + 翻译层）与共享翻译缓存
│   ├── variants.py              # 侧车多语言版本（预翻译/嵌字/4 模式重嵌/上传/CBZ 下载）
│   ├── sysconfig.py             # 管理中心热更新系统设置（反代/网段/WebDAV/日志）
│   ├── convert.py               # 独立 LibreOffice 转换服务（仅依赖标准库）
│   ├── server.py                # aiohttp Web 应用工厂、上传下载与安全中间件
│   ├── entrypoint.py            # 容器/CLI 启动入口（证书/管理员初始化、reset-password、健康检查）
│   └── static/                  # 格式化后的前端静态资源与 PWA 清单
├── deploy/systemd/              # Ubuntu 24.04 裸机 systemd 部署
├── scripts/
│   ├── generate_checksums.py    # 重新生成 SHA256SUMS
│   └── prefetch_onnx_models.py  # 构建镜像时预下载并校验 ONNX 入门包与内置漫画字体
├── tests/                       # 单元测试与端到端测试
├── wheels/                      # 离线安装用 Python 依赖包（Linux x86_64 cp312）
├── Dockerfile                   # 默认 all-in-one 单容器
├── docker-compose.yml           # 默认单容器一体化部署
├── docker-compose.isolated.yml  # 可选双容器安全隔离部署
├── .env.example                 # 环境变量模板
├── HANDOFF.md                   # 项目交接与维护指南
├── pyproject.toml
├── requirements.txt
├── requirements-offline.txt
└── SHA256SUMS
```

---

## 一、Docker 单容器部署（默认推荐，直接拉取镜像）

无需克隆源码，只需保存 `docker-compose.yml`（及可选 `.env`）：

```bash
docker compose pull
docker compose up -d
```

- 默认镜像：`ghcr.io/azexx02/moyu_library:latest`（GitHub Actions 自动构建 `linux/amd64` 与 `linux/arm64` 双架构；首次发布后请在 GitHub Package 设置中将其设为 Public 以便免登录拉取）。
- 如需从本地源码构建：
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
  ```

启动后访问：`http://宿主机IP:8443`

- **默认不启用内置 TLS / 自签名证书，开箱即用适配反向代理**：服务直接以 HTTP 提供，默认信任来自私网/回环反向代理（Nginx / Lucky / Caddy / 飞牛反代等）的转发头，不限制客户端来源 IP，且 `Cookie Secure` 默认按访问协议自动切换——**HTTPS 反代（含高位端口）与局域网 HTTP 直连可同时正常登录**。Nginx 建议将 `client_max_body_size` 调整到至少 `64m`；如需收紧客户端网段或 Host 白名单，可在网页「管理中心 → 网络与安全」随时配置。
- **网页热更新系统设置**：`docker-compose.yml` 仅保留端口、挂载、时区、初始管理员密码与 `MOYU_TLS_ENABLED` 等必需启动项；反代、Cookie Secure、Host 白名单、客户端/NAS 网段、WebDAV 策略、新用户默认目录、日志级别均可在「管理中心 → 网络与安全」中热更新（内置防锁死校验与「恢复环境变量默认」按钮）。
- **需要应用直接提供 HTTPS**：设置 `MOYU_TLS_ENABLED=true`，首次启动会自动生成自签名证书（可用 `MOYU_CERT_SANS` 添加局域网 IP 或域名）。默认的 HTTP 模式只建议在内网使用，或置于反向代理之后，不要把 8443 端口直接暴露到公网。
- **本地目录、网页新建子目录与多用户隔离**：
  - `MOYU_LOCAL_ROOTS` 是容器内的**全局根目录上限**（默认保持 `/library` 即可；只有挂到 `/library` 以外路径时才需追加逗号分隔）：
    ```yaml
    volumes:
      - moyu_data:/var/lib/moyu
      - /book:/library/admin/default         # 管理员默认书库
      - /data/alice:/library/alice/default   # 普通用户默认书库（额外书库可用 /library/alice/<名称>）
      - /vol2/public_comics:/library/shared/comics:ro
      - /vol3/public_docs:/library/shared/docs:ro
    ```
    ```dotenv
    MOYU_LOCAL_ROOTS=/library
    ```
  - **网页端浏览与新建目录 / 统一书库源管理**：
    - 管理员可在「管理中心 → 书库管理」中登记逻辑书库，并为每个书库挂载一个或多个存储源（本地目录、SMB、WebDAV 均可混挂）；某条源掉线或未挂载时，其余源仍可正常阅读，且界面会准确标出故障源。新建普通用户时会自动建议并填入默认目录 **`/library/<用户名>/default`**，提交前可直接修改路径或点击「清空」取消生成。
    - 若登记的本地路径尚未存在，界面会显示**「未就绪」**，并提供可复制的 `- /宿主机路径:/容器路径` Docker 映射参考，以及按需的 **`新建空目录`** 按钮。
    - 选择「本地目录」后点击 **`浏览子目录`** 可逐层进入；有编辑/管理权限的账号可点击 **`＋ 新建目录`** 直接在网页端创建子目录。
    - 已登记的普通书库（如「我的书库」「公共漫画」「公共文档」）在书房左侧栏可直接**一键无缝切换**，无需断开重连。
  - **双密码隐藏式独立空间**：
    - 在「管理中心 → 账号与数据 → 独立空间密码」中可为自己设置一个与普通密码不同的独立密码（1–256 字符）。
    - **登录页完全不提示存在独立空间**：输入普通密码时，完全看不到独立空间书库、连接历史、书架/阅读进度/书签，导出 JSON 也不包含独立空间记录；输入独立密码登录后，可同时在**独立空间书库与所有普通书库之间无缝切换**。
    - 共享书库及其中的作品不能归入独立空间（仅个人书库或个人作品可归入）；管理员后台永远无法看到其他用户的个人或独立空间书库。独立空间进度不写入浏览器 `localStorage`，导出 JSON 需在独立空间内**手动勾选**才会包含独立空间数据。
  - **多用户目录权限与安全默认策略**：
    - 默认约定：`/library` 作为全局根目录上限（`MOYU_LOCAL_ROOTS=/library`），`admin` 的默认书库为 **`/library/admin/default`**，普通用户默认目录为 `/library/<用户名>/default`（额外书库可平级放在 `/library/<用户名>/<名称>`，避免与默认书库嵌套），公共书库挂到 `/library/shared:ro`。
    - **`MOYU_DEFAULT_USER_LOCAL_ROOTS` 默认为 `none`**：新建普通用户默认无法访问 `/library` 下的任何目录，不会泄露管理员或他人文件。
    - 可将 `MOYU_DEFAULT_USER_LOCAL_ROOTS` 设为带 `{user}` 的模板实现全自动隔离（例如 `我的书库=/library/{user},公共书库=/library/shared`），或由管理员在「管理 → 用户管理 → 目录权限」中逐个分配（填 `*` 表示共享全局 `MOYU_LOCAL_ROOTS`）。
    - 系统始终强制校验普通用户的目录必须位于全局 `MOYU_LOCAL_ROOTS` 范围内。
  - **远程 SMB / WebDAV** 无需挂载任何 Docker 卷，可在网页端直接连接任意数量的不同服务器或共享目录。
- **忘记管理员密码 / 命令行重置**：
  ```bash
  docker exec -it moyu-web python -m moyu.entrypoint reset-password admin
  docker compose restart moyu
  ```
- **可选双容器安全隔离部署**（将 LibreOffice 放入完全断网容器 `network_mode: none`）：
  ```bash
  docker compose -f docker-compose.isolated.yml up -d --build
  ```

---

## 二、漫画阅读与多引擎翻译

- **翻页模式齐全**：默认保留**左右翻页**（支持 `右翻左` / `左翻右` 方向开关、点击左右半区、滑动、方向键、空格与滚轮），可按需开启 **`条漫`** 竖向连续滚动与 **`首单`**（双页首页居中对齐），自动预加载后 3 页。
- **画面调节与自动翻页**：顶部「显示」面板支持 **亮度、暖色护眼、缩放、画质、译文样式与自动翻页**；阅读器开启「自动译」后采用**防抖 + 单并发锁 + 最新页优先 + 空闲连续向后预翻**策略（避免快速连翻打爆请求）。
- **两层解耦翻译与多语言版本**（「管理中心 → 翻译与日志」）：
  1. **第一层（识别/擦字）**：内置 **ONNX 轻量识别包**（支持按需下载高精度 `charspot_small` 与后台全页 **LaMa** 擦字模型），也支持 **`vision_llm`**（全语种看图识别+翻译）与 **`manga_translator`** 外置服务。
  2. **第二层（翻译，均需自建或填 API）**：支持 **DeepLX / DeepL / LibreTranslate / 百度翻译 / Google 机翻（免 Key） / 文本大模型（SakuraLLM / Ollama / OpenAI 兼容）**。
  - **整本预翻译**：后台直接写入共享翻译缓存，进漫画点「翻译」或开「自动译」即刻命中。
  - **多语言嵌字版 / 上传与下载**：支持后台擦字嵌字（可选 LaMa AI 或纯底色覆盖）、阅读器单页「校对重嵌」、4 种重嵌/重译模式（仅重嵌修改页 / 全部重新嵌字 / 全部重新翻译 / 全部重翻并重新嵌字）、上传其他语言压缩包（`ZIP/CBZ/RAR/CBR/7Z/CB7`），以及 **CBZ 打包下载**；原书文件始终只读保护。

---

## 三、主要功能一览

- **多格式漫画与刮削**：支持文件夹及 `.zip` / `.cbz` / `.rar` / `.cbr` / `.7z` / `.cb7`；自动识别文件名及 `ComicInfo.xml` / `info.json`（标题、作者、简介、语言、标签）。
- **书房整理**：「继续阅读」快捷栏、`★ 已收藏`、自定义书架与标签、语言筛选、`批量整理`（移入书架、追加标签、批量收藏、批量刮削/识别）。
- **文档与电子书**：`PDF`（目录大纲跳转 + 全文搜索 + 批注查看）、`EPUB`（内嵌插图 + 章节目录 + 字号调节 + 进度同步）、`MD`（安全 DOM 渲染预览 / 源码切换 + 编辑）、`DOC` / `DOCX` / `TXT`；可编辑文档支持 **`.bak` 历史备份查看、恢复与删除**。
- **上传与下载**：授权用户（编辑/管理员）可在书房直接上传漫画压缩包或文档（不覆盖同名文件），文档与压缩包支持下载原件。
- **隐私、安全与跨端**：双密码隐藏式独立空间（加密密钥隔离）、普通/独立空间数据彻底隔离、跨设备 SQLite 阅读进度同步、个人数据 JSON 导出/导入（独立空间记录默认不导出）、在线会话查看与踢出、管理员安全审计日志、PWA 手机桌面安装（Service Worker 不缓存独立空间数据）。

---

## 四、Ubuntu 24.04 裸机 systemd 部署

```bash
python3 deploy/systemd/install.py --check
sudo apt update
sudo apt install python3.12-venv libreoffice-writer fonts-noto-cjk 7zip libarchive-tools
sudo /usr/bin/python3 deploy/systemd/install.py 192.168.1.10
```

裸机安装默认同样监听 HTTP（`http://<IP>:8443`）。需要应用直接提供 HTTPS 时，在 `/etc/moyu/moyu.env` 中设置 `MOYU_TLS_ENABLED=true` 后重启服务（首次启动自动生成自签名证书），或置于反向代理之后。

## 五、手机客户端（Android · 墨屿阅读器）

桌面端直接访问网页即可；`android/` 目录提供原生 **Kotlin + Jetpack Compose** 手机客户端，专为**手机本地离线阅读**与远程 MoyuWeb 书房访问设计：

- **手机本地书房**：通过系统存储访问框架（SAF）添加本地目录或直接打开单文件，支持：
  - 漫画目录、`CBZ / ZIP` 压缩包（自然排序、`ComicInfo.xml` / `info.json` 刮削、封面缓存）
  - `PDF`（原生 `PdfRenderer`，双指缩放与反色护眼）
  - `EPUB`（章节目录、字号与纸白/护眼/夜间主题）
  - `TXT / Markdown`（UTF-8 / GB18030 / Shift_JIS 自动解码）
  - 继续阅读栏、搜索、格式筛选、收藏、页内书签与本地阅读进度持久化
- **漫画阅读体验**：右翻左 / 左翻右 / 条漫三种模式、双指缩放/双击放大、点击中央沉浸隐藏状态栏与工具栏、**音量键翻页**、亮度与暖色护眼调节、点击页码快速跳转。
- **远程书房与离线缓存**：支持保存并一键切换多个 MoyuWeb NAS / 域名服务器（内嵌 WebView，支持文件上传与返回导航）；内置**离线缓存管理**（自动接管网页下载按钮，亦可从当前远程书库一键缓存原版 CBZ、已精译多语言版本或文档至手机本地离线阅读，与临时缩略图缓存分离管理）。
- **构建方式**：
  ```bash
  cd android
  ./gradlew assembleDebug    # Windows 使用 gradlew.bat assembleDebug
  ```
  产物位于 `android/app/build/outputs/apk/debug/app-debug.apk`。

---

## 六、本地开发与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
```
