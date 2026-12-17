<div align="center">

<img src="./assets/workbench.png" width="110" alt="视频下载工作台图标">

<h1>视频下载工作台</h1>

<b>抖音 · B站 关注作者自动同步 · 点赞/时间排序 · 三键清屏筛选 · 本地批量下载</b><br>
基于多平台无水印解析内核打造，让「追更对标作者 → 筛选选题 → 无水印下载」一站闭环。

<br>

<img src="https://img.shields.io/badge/平台-Windows-0078d4?style=flat-square&logo=windows&logoColor=white" alt="Windows">
<img src="https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python">
<img src="https://img.shields.io/badge/支持平台-抖音%20%7C%20B站%20%7C%20TikTok%20%7C%20小红书-fe2c55?style=flat-square" alt="Platforms">

</div>

---

## ✨ 为什么做这个工作台

以前用无水印下载工具，每次都要打开作者主页一条条翻、复制链接、手动保存，**看过哪条、哪条准备做、哪条不想做**全靠脑子记。

**视频下载工作台**把下载站升级为桌面工作台，完全运行在本机 `127.0.0.1`：
- **打开自动更新**：每次打开自动同步所有关注作者的最新作品，不再漏更。
- **数据排序筛选**：支持按 **点赞量**、**发布时间**、**播放量** 升降序排列，以及置顶优先、关键词搜索。
- **三键分类清屏**：每条视频都可以直接点选 **待做 / 不做 / 已做**：
  - 点选 **待做**：归入左侧「待做」清单；
  - 点选 **已做** / **不做**：立刻从「全部作者」与「作者页面」移除隐藏，再也不用在一堆已看过的旧视频里反复翻找，误点还支持一键撤销。
- **自定义路径批量落盘**：设置好保存目录（支持系统原生文件夹弹窗 + 按作者自动建子文件夹），点下载直接后台静默落盘，支持抖音图集打包 ZIP 与 B站 `ffmpeg` 高清音视频合流。

---

## 🖥️ 实机界面一览（作者与视频信息已做打码处理）

### 1. 全部作者工作台 & 自动同步
每次打开自动更新同步所有关注作者的最新视频，支持按 **发布时间 / 点赞量 / 播放量** 排序与「全部可见 / 仅未分类 / 仅待做」子筛选：

<div align="center">
<img src="./docs/screenshots/01-workbench-home.png" width="880" alt="工作台主界面">
</div>

### 2. 作者页面：三键分类与原主页直达
在作者页面支持 **置顶优先**、**加载更多历史作品**、**打开原主页 ↗**，点击「已做」或「不做」会立刻从作者页清屏隐藏：

<div align="center">
<img src="./docs/screenshots/02-author-page.png" width="880" alt="作者页面">
</div>

### 3. 下载路径设置与双平台 Cookie
支持浏览选择本机保存路径、按作者建子文件夹、开启/关闭自动同步，并可选填抖音与 B站 Cookie 解锁更多视频与更高清晰度：

<div align="center">
<img src="./docs/screenshots/03-settings-modal.png" width="880" alt="工作台设置弹窗">
</div>

### 4. 添加作者 & 单链解析一键关注
添加作者时既可贴主页链接，也能**直接粘贴该作者的任意一条视频链接**；单链解析结果会展示高清封面、作者信息并支持 **直接关注作者**：

<div align="center">
<img src="./docs/screenshots/04-add-and-parse.png" width="880" alt="添加作者与单链解析">
</div>

---

## 🎨 图文卡片

仓库内 [`docs/promo/`](./docs/promo) 目录还附带了一套 3:4 比例的功能图文卡片与发布配文，可直接用于项目宣发或分享。

---

## 🚀 快速开始

### 1. 安装依赖

```bash
git clone https://github.com/gdSHAY/video-download-workbench.git
cd video-download-workbench
pip install -r requirements.txt
```

- **B站高清合流依赖 `ffmpeg`**：请确保系统 `PATH` 中有 `ffmpeg`（或将 `ffmpeg.exe` 放在项目根目录 / 通过环境变量 `FFMPEG_PATH` 指定）。

### 2. 启动工作台

```bash
python server.py
```

Windows 也可直接双击 [启动工作台.bat](./启动工作台.bat)，浏览器会自动打开 `http://127.0.0.1:8790`（若已在运行则自动唤醒浏览器，不会重复多开）。

### 3. 可选 Cookie 说明

| 平台 | 未登录游客模式 | 填入 Cookie 后 |
| --- | --- | --- |
| **抖音** | 正常同步首屏视频与下载；部分作者会被抖音隐藏最近几天的新作且限制翻页 | 解锁作者最新发布的视频与完整历史翻页 |
| **B站** | 最高 480P | 解锁 1080P / 高码率 / 4K 合流下载 |

---

## 🔒 本地隐私与文件说明

所有个人数据均只保存在本机运行目录（已加入 `.gitignore`，不会上传到任何远端）：
- `follows.json`：关注的作者列表
- `workbench_videos.json`：同步到的视频索引与「待做 / 不做 / 已做」分类状态
- `workbench_settings.json`：下载路径与同步偏好设置
- `douyin_config.json` / `bili_config.json` / `tiktok_config.json`：本地 Cookie 与代理配置
- `downloads/`：默认下载保存目录

---

## 🧪 运行离线测试

```bash
python 工作台单测.py
```
