# -*- coding: utf-8 -*-
"""
视频下载工作台 · 后端服务（基于多平台无水印下载站）

在保留原有单链解析、代理下载、B站合流、关注列表等全部能力的基础上，
新增「视频下载工作台」能力：
  · 自动同步所有关注作者的最新视频并本地持久化
  · 支持按点赞量 / 发布时间 / 播放量升降序排列
  · 支持自定义下载路径（含 Windows 原生文件夹选择器）与按作者分目录保存
  · 支持收藏分类（待做 / 不做 / 已做）：待做存入待做视图，已做和不做从作者页隐藏
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

import bili_parser
import dash_muxer
import disk_saver
import douyin_hd
import douyin_parser
import douyin_user
import runtime_paths
import tiktok_parser
import workbench_store
import workbench_sync
import xhs_parser
from bili_parser import BiliError
from bili_parser import parse as bili_parse
from douyin_parser import ParseError, parse as douyin_parse
from douyin_user import UserError as DouyinUserError
from tiktok_parser import TikTokError
from tiktok_parser import parse as tiktok_parse
from workbench_store import WorkbenchError
from xhs_parser import XHSError
from xhs_parser import parse as xhs_parse

BASE_DIR = runtime_paths.resource_dir()
STATIC_DIR = os.path.join(BASE_DIR, "static")
PORT = int(
    os.environ.get(
        "PORT",
        os.environ.get("WORKBENCH_PORT", os.environ.get("DOUYIN_DL_PORT", "8790")),
    )
)
ACTUAL_PORT = PORT
HOST = (os.environ.get("HOST") or "127.0.0.1").strip()

ALLOWED_HOST_SUFFIXES = (
    # —— 抖音系 ——
    "douyinvod.com",
    "douyinpic.com",
    "douyinstatic.com",
    "snssdk.com",
    "ixigua.com",
    "iesdouyin.com",
    "douyin.com",
    "amemv.com",
    "byteimg.com",
    "bytecdn.cn",
    "pstatp.com",
    "toutiaovod.com",
    "huoshan.com",
    # —— B站系 ——
    "bilibili.com",
    "hdslb.com",
    "bilivideo.com",
    "bilivideo.cn",
    "biliapi.net",
    "akamaized.net",
    "bstarstatic.com",
    "mountaintoys.cn",
    # —— TikTok 系 ——
    "tiktok.com",
    "tiktokv.com",
    "tiktokv.us",
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "tiktokcdn-eu.com",
    "ttwstatic.com",
    "byteoversea.com",
    "ibyteimg.com",
    "muscdn.com",
    "musical.ly",
    # —— 小红书系 ——
    "xhscdn.com",
    "xiaohongshu.com",
    "xhs.cn",
)

CDN_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) EdgiOS/121.0.2277.107 Version/17.0 Mobile/15E148 Safari/604.1"
)
CDN_HEADERS = {
    "User-Agent": CDN_UA,
    "Referer": "https://www.douyin.com/",
    "Accept": "*/*",
}
BILI_HEADERS = {
    "User-Agent": bili_parser.UA,
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept": "*/*",
}
TIKTOK_HEADERS = {
    "User-Agent": tiktok_parser.UA,
    "Referer": "https://www.tiktok.com/",
    "Origin": "https://www.tiktok.com",
    "Accept": "*/*",
}
XHS_HEADERS = {
    "User-Agent": xhs_parser.UA,
    "Referer": "https://www.xiaohongshu.com/",
    "Origin": "https://www.xiaohongshu.com",
    "Accept": "*/*",
}

PLATFORM_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("bilibili", re.compile(r"(bilibili\.com|b23\.tv|acg\.tv|BV[0-9A-Za-z]{10})", re.I)),
    ("xiaohongshu", re.compile(r"(xiaohongshu\.com|xhslink\.(?:com|cn))", re.I)),
    ("tiktok", re.compile(r"(tiktok\.com|tiktokv\.com)", re.I)),
    ("douyin", re.compile(r"(douyin\.com|iesdouyin\.com)", re.I)),
)


def detect_platform(text: str) -> str:
    for name, pattern in PLATFORM_PATTERNS:
        if pattern.search(text or ""):
            return name
    return ""


def find_ffmpeg() -> Optional[str]:
    explicit = (os.environ.get("FFMPEG_PATH") or "").strip().strip('"')
    if explicit and os.path.isfile(explicit):
        return explicit

    bundled = [
        os.path.join(runtime_paths.resource_dir(), "ffmpeg.exe"),
        os.path.join(runtime_paths.app_dir(), "ffmpeg.exe"),
        os.path.join(runtime_paths.resource_dir(), "bin", "ffmpeg.exe"),
        os.path.join(runtime_paths.app_dir(), "bin", "ffmpeg.exe"),
    ]
    for path in bundled:
        if path and os.path.isfile(path):
            return path

    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = [
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        os.path.join(os.environ.get("ProgramFiles", ""), "ffmpeg", "bin", "ffmpeg.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_port(preferred: int, tries: int = 20) -> int:
    for offset in range(tries):
        candidate = preferred + offset
        if _port_available(candidate):
            return candidate
    raise SystemExit(
        f"端口 {preferred}–{preferred + tries - 1} 全被占用，无法启动。"
        f"可设环境变量 WORKBENCH_PORT 指定其它端口后重试。"
    )


app = FastAPI(title="视频下载工作台 · 抖音/B站/TikTok/小红书", docs_url="/docs")

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range"],
)


class ParseRequest(BaseModel):
    text: str
    platform: Optional[str] = None
    page: int = 0


class BiliConfigRequest(BaseModel):
    text: str = ""
    force: bool = False


class TikTokConfigRequest(BaseModel):
    proxy: str = ""


class ZipItem(BaseModel):
    url: str
    name: Optional[str] = None


class ZipRequest(BaseModel):
    urls: Optional[List[str]] = None
    items: Optional[List[ZipItem]] = None
    name: str = "douyin_images"


_MEDIA_HOSTS_LOCK = threading.Lock()
_MEDIA_HOSTS: "OrderedDict[str, None]" = OrderedDict()
MEDIA_HOSTS_LIMIT = 600


def _walk_hosts(node: Any, found: List[str], depth: int = 0) -> None:
    if depth > 12:
        return
    if isinstance(node, str):
        if node.startswith("http://") or node.startswith("https://"):
            host = (urlparse(node).hostname or "").lower()
            if host:
                found.append(host)
        return
    if isinstance(node, dict):
        for value in node.values():
            _walk_hosts(value, found, depth + 1)
    elif isinstance(node, (list, tuple)):
        for value in node:
            _walk_hosts(value, found, depth + 1)


def _remember_media_hosts(payload: Any) -> None:
    try:
        found: List[str] = []
        _walk_hosts(payload, found)
        if not found:
            return
        with _MEDIA_HOSTS_LOCK:
            for host in found:
                _MEDIA_HOSTS[host] = None
                _MEDIA_HOSTS.move_to_end(host)
            while len(_MEDIA_HOSTS) > MEDIA_HOSTS_LIMIT:
                _MEDIA_HOSTS.popitem(last=False)
    except Exception:
        pass


def _assert_allowed(url: str) -> None:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        raise HTTPException(status_code=400, detail="非法地址")
    if not host:
        raise HTTPException(status_code=400, detail="非法地址")
    if any(host == s or host.endswith("." + s) for s in ALLOWED_HOST_SUFFIXES):
        return
    with _MEDIA_HOSTS_LOCK:
        if host in _MEDIA_HOSTS:
            return
    raise HTTPException(status_code=400, detail=f"不支持代理该域名：{host}")


BILI_HOST_SUFFIXES = (
    "bilibili.com",
    "hdslb.com",
    "bilivideo.com",
    "bilivideo.cn",
    "biliapi.net",
    "akamaized.net",
    "bstarstatic.com",
    "mountaintoys.cn",
)
TIKTOK_HOST_SUFFIXES = (
    "tiktok.com",
    "tiktokv.com",
    "tiktokv.us",
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "tiktokcdn-eu.com",
    "ttwstatic.com",
    "byteoversea.com",
    "ibyteimg.com",
    "muscdn.com",
    "musical.ly",
)
XHS_HOST_SUFFIXES = (
    "xhscdn.com",
    "xiaohongshu.com",
    "xhs.cn",
)
DOUYIN_HOST_SUFFIXES = (
    "douyin.com",
    "iesdouyin.com",
    "snssdk.com",
    "amemv.com",
    "douyinvod.com",
    "douyinpic.com",
)


def _platform_of(url: str, platform: str = "") -> str:
    kind = (platform or "").strip().lower()
    if kind in ("douyin", "bilibili", "tiktok", "xiaohongshu"):
        return kind
    if kind and kind not in ("auto", "all"):
        return kind

    host = (urlparse(url).hostname or "").lower()
    for name, suffixes in (
        ("tiktok", TIKTOK_HOST_SUFFIXES),
        ("bilibili", BILI_HOST_SUFFIXES),
        ("xiaohongshu", XHS_HOST_SUFFIXES),
        ("douyin", DOUYIN_HOST_SUFFIXES),
    ):
        if any(host == s or host.endswith("." + s) for s in suffixes):
            return name
    return ""


def _headers_for(url: str, platform: str = "") -> Dict[str, str]:
    kind = _platform_of(url, platform)
    if kind == "tiktok":
        return dict(TIKTOK_HEADERS)
    if kind == "bilibili":
        return dict(BILI_HEADERS)
    if kind == "xiaohongshu":
        return dict(XHS_HEADERS)
    return dict(CDN_HEADERS)


_DIRECT = requests.Session()
_DIRECT.trust_env = False
_TUNNEL = requests.Session()
_TUNNEL.trust_env = False


def _proxy_plan(url: str, platform: str = ""):
    if _platform_of(url, platform) != "tiktok":
        return _DIRECT, {}, "直连"
    try:
        proxy, _source = tiktok_parser.current_proxy()
    except Exception:
        proxy = ""
    if not proxy:
        return _DIRECT, {}, "直连（没有探测到可用的 TikTok 代理）"
    return _TUNNEL, {"http": proxy, "https": proxy}, "经代理 %s" % proxy


def _outlet(url: str, platform: str = "") -> str:
    return _proxy_plan(url, platform)[2]


def _describe(url: str, platform: str = "") -> str:
    host = (urlparse(url).hostname or "").lower() or "?"
    return "%s · %s" % (host, _outlet(url, platform))


RETRY_ATTEMPTS = {"tiktok": 2, "douyin": 2}
DEFAULT_ATTEMPTS = 1
RETRY_PAUSE = 0.6
REJECT_CODES = (403, 404)
TIKTOK_ALT_LIMIT = 3


def _candidates(url: str, platform: str = "") -> List[str]:
    kind = _platform_of(url, platform)
    if kind == "tiktok":
        rest = [u for u in tiktok_parser.alternatives(url) if u and u != url]
        return [url] + rest[:TIKTOK_ALT_LIMIT]
    if kind == "douyin":
        return [url] + [u for u in douyin_parser.play_variants(url) if u and u != url]
    return [url]


def _open_url(
    url: str,
    platform: str = "",
    headers: Optional[Dict[str, str]] = None,
    stream: bool = True,
    timeout: Any = 60,
    trace: Optional[List[str]] = None,
):
    kind = _platform_of(url, platform)
    attempts = RETRY_ATTEMPTS.get(kind, DEFAULT_ATTEMPTS)
    candidates = _candidates(url, platform)

    last_exc: Optional[Exception] = None
    for index, candidate in enumerate(candidates):
        has_next = index + 1 < len(candidates)
        session, proxies, _outlet = _proxy_plan(candidate, platform)
        cand_headers = dict(headers) if headers else _headers_for(candidate, platform)
        host = (urlparse(candidate).hostname or "?").lower()

        for attempt in range(attempts):
            last_attempt = attempt + 1 >= attempts
            try:
                resp = session.get(
                    candidate,
                    headers=cand_headers,
                    proxies=proxies,
                    stream=stream,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                last_exc = exc
                if trace is not None:
                    trace.append("%s → %s" % (host, type(exc).__name__))
                if last_attempt:
                    if has_next:
                        break
                    raise
                time.sleep(RETRY_PAUSE)
                continue

            if trace is not None:
                trace.append("%s → HTTP %d" % (host, resp.status_code))

            if resp.status_code in REJECT_CODES and has_next:
                resp.close()
                break
            if resp.status_code < 500 or last_attempt:
                return resp
            resp.close()
            if not last_attempt:
                time.sleep(RETRY_PAUSE)

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("不可达")


REASON_MAX_BYTES = 8192


def _reason_from(resp) -> str:
    length = resp.headers.get("Content-Length")
    try:
        if length is not None and int(length) > REASON_MAX_BYTES:
            return ""
    except (TypeError, ValueError):
        return ""
    try:
        raw = resp.raw.read(REASON_MAX_BYTES, decode_content=True) or b""
    except Exception:
        return ""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        return text[:300]
    if isinstance(data, dict):
        detail = data.get("detail", data.get("error", ""))
        if isinstance(detail, (dict, list)):
            return json.dumps(detail, ensure_ascii=False)[:300]
        return str(detail)[:300]
    return text[:300]


def _error(message: str, platform: str = "") -> JSONResponse:
    return JSONResponse(
        status_code=200, content={"success": False, "platform": platform, "error": message}
    )


@app.post("/api/parse")
def api_parse(req: ParseRequest):
    text = (req.text or "").strip()
    platform = (req.platform or "").strip().lower()
    if platform in ("", "auto", "all"):
        platform = detect_platform(text)

    if platform == "bilibili":
        result = _parse_bilibili(text, req.page)
    elif platform == "tiktok":
        result = _parse_tiktok(text)
    elif platform == "xiaohongshu":
        result = _parse_xiaohongshu(text)
    elif platform == "douyin":
        result = _parse_douyin(text)
    elif re.fullmatch(r"\d{15,25}", text):
        result = _error(
            "这看起来是一个纯数字作品 id，但光凭 id 分不清是哪个平台。"
            "请先把上方横条切到对应平台（TikTok 或 抖音），再粘贴 id。",
            platform,
        )
    else:
        result = _error("没识别出链接所属平台，目前支持抖音、B站、TikTok 与 小红书 链接")

    _remember_media_hosts(result)
    return result


def _parse_douyin(text: str):
    try:
        data = douyin_parse(text)
    except ParseError as exc:
        return _error(str(exc), "douyin")
    except Exception as exc:
        return _error(f"解析异常：{type(exc).__name__}: {exc}", "douyin")

    if not data.get("video_urls") and not data.get("images"):
        return _error("未获取到可下载的视频或图片地址", "douyin")

    return {"success": True, "platform": "douyin", "data": data}


def _parse_bilibili(text: str, page: int = 0):
    try:
        data = bili_parse(text, page=page)
    except BiliError as exc:
        return _error(str(exc), "bilibili")
    except Exception as exc:
        return _error(f"解析异常：{type(exc).__name__}: {exc}", "bilibili")

    if not data.get("qualities"):
        return _error(data.get("hint") or "未获取到可下载的清晰度", "bilibili")

    muxer = dash_muxer.capability()
    data["muxer"] = {
        "available": bool(muxer.get("available")),
        "backend": muxer.get("backend"),
        "reason": muxer.get("reason") or "",
    }
    ffmpeg = find_ffmpeg()
    data["ffmpeg"] = {"available": bool(ffmpeg), "path": ffmpeg}
    if muxer.get("available"):
        for item in data.get("qualities") or []:
            item["muxable"] = dash_muxer.video_codec_supported(item.get("codec"))
    data["cover_proxy"] = "/api/proxy?url=" + quote(data.get("cover") or "", safe="")
    return {"success": True, "platform": "bilibili", "data": data}


def _parse_tiktok(text: str):
    try:
        data = tiktok_parse(text)
    except TikTokError as exc:
        return _error(str(exc), "tiktok")
    except Exception as exc:
        return _error(f"解析异常：{type(exc).__name__}: {exc}", "tiktok")

    if not data.get("qualities") and not data.get("images"):
        return _error(data.get("hint") or "未获取到可下载的清晰度", "tiktok")

    data["cover_proxy"] = "/api/proxy?url=" + quote(data.get("cover") or "", safe="")
    return {"success": True, "platform": "tiktok", "data": data}


def _parse_xiaohongshu(text: str):
    try:
        data = xhs_parse(text)
    except XHSError as exc:
        return _error(str(exc), "xiaohongshu")
    except Exception as exc:
        return _error(f"解析异常：{type(exc).__name__}: {exc}", "xiaohongshu")

    if not data.get("images") and not data.get("video_urls"):
        return _error("未获取到可下载的图片或视频地址", "xiaohongshu")

    if data.get("cover"):
        data["cover_proxy"] = "/api/proxy?url=" + quote(data["cover"], safe="")
    return {"success": True, "platform": "xiaohongshu", "data": data}


# ---------------------------------------------------------------- 用户主页 / 关注列表


class UserParseRequest(BaseModel):
    text: str = ""
    cursor: str = ""
    count: int = 0
    pages: int = 1


class UserMoreRequest(BaseModel):
    sec_uid: str
    platform: str = "douyin"
    cursor: str = ""
    count: int = 0


class FollowRequest(BaseModel):
    user: Dict[str, Any]


class FollowDeleteRequest(BaseModel):
    sec_uid: str


class FollowNoteRequest(BaseModel):
    sec_uid: str
    note: str = ""


class FollowCheckRequest(BaseModel):
    sec_uids: Optional[List[str]] = None
    limit: int = 20


USER_PLATFORM_HINT = {
    "tiktok": "TikTok",
    "xiaohongshu": "小红书",
}


def _user_platform(text: str) -> str:
    platform = detect_platform(text)
    if platform == "bilibili":
        return "bilibili" if bili_parser.looks_like_space(text) else ""
    if platform in USER_PLATFORM_HINT:
        return ""
    if douyin_user.looks_like_user(text):
        return "douyin"
    if bili_parser.looks_like_space(text) and not detect_platform(text):
        return "bilibili"
    return ""


def _user_reject(text: str):
    platform = detect_platform(text)
    if platform in USER_PLATFORM_HINT:
        name = USER_PLATFORM_HINT[platform]
        return _error(
            "用户主页的作品列表目前支持抖音与 B站。%s 的主页列表接口需要额外签名。" % name,
            platform,
        )
    if platform == "bilibili":
        return _error(
            "这是一条 B站 视频链接，不是 UP 主主页。请打开 TA 的个人空间复制地址栏链接"
            "（形如 https://space.bilibili.com/546195）。",
            "bilibili",
        )
    if platform == "douyin":
        return _error(
            "这看起来是单个抖音作品，不是作者主页。请打开作者主页复制地址栏链接"
            "（含 /user/MS4wLjABAAAA...）。",
            "douyin",
        )
    return _error(
        "没认出这是谁的主页。支持两种链接："
        "抖音 https://www.douyin.com/user/MS4wLjABAAAA... 或 "
        "B站 https://space.bilibili.com/546195 。",
        platform,
    )


@app.post("/api/user/parse")
def api_user_parse(req: UserParseRequest):
    text = (req.text or "").strip()
    platform = _user_platform(text)
    if not platform:
        return _user_reject(text)

    try:
        if platform == "bilibili":
            data = bili_parser.parse_space(
                text,
                pn=max(1, int(req.cursor or 1)),
                pages=max(1, int(req.pages or 1)),
            )
        else:
            data = douyin_user.parse_user(
                text,
                cursor=req.cursor,
                count=req.count or douyin_user.PAGE_SIZE,
                pages=max(1, int(req.pages or 1)),
            )
    except (DouyinUserError, BiliError) as exc:
        return _error(str(exc), platform)
    except Exception as exc:
        return _error("解析用户主页异常：%s: %s" % (type(exc).__name__, exc), platform)

    sec_uid = (data.get("user") or {}).get("sec_uid") or ""
    saved = douyin_user.STORE.find(sec_uid) if sec_uid else None
    data["followed"] = bool(saved)
    data["note"] = (saved or {}).get("note", "")

    if saved:
        try:
            if data["posts"]:
                douyin_user.STORE.record_first_post(sec_uid, data["posts"][0]["aweme_id"])
            douyin_user.STORE.mark_checked(sec_uid, data["user"])
        except OSError:
            pass

    result = {"success": True, "platform": platform, "data": data}
    _remember_media_hosts(result)
    return result


@app.post("/api/user/more")
def api_user_more(req: UserMoreRequest):
    sec_uid = (req.sec_uid or "").strip()
    if not sec_uid:
        return _error("缺少用户 ID，无法继续加载")
    platform = (req.platform or "douyin").strip().lower()

    try:
        if platform == "bilibili":
            page = bili_parser.fetch_space_videos(sec_uid, int(req.cursor or 1))
        else:
            page = douyin_user.fetch_posts(
                sec_uid, req.cursor, req.count or douyin_user.PAGE_SIZE
            )
    except (DouyinUserError, BiliError) as exc:
        return _error(str(exc), platform)
    except Exception as exc:
        return _error("加载更多失败：%s: %s" % (type(exc).__name__, exc), platform)

    result = {"success": True, "platform": platform, "data": page}
    _remember_media_hosts(result)
    return result


@app.get("/api/follows")
def api_follows_list():
    return {
        "users": douyin_user.STORE.listing(),
        "limit": douyin_user.FOLLOW_LIMIT,
        "path": douyin_user.STORE.path,
    }


@app.post("/api/follows")
def api_follows_save(req: FollowRequest):
    try:
        record = douyin_user.STORE.upsert(dict(req.user or {}))
    except DouyinUserError as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error("保存关注失败：%s: %s" % (type(exc).__name__, exc))
    return {"success": True, "user": record, "total": len(douyin_user.STORE.listing())}


@app.post("/api/follows/delete")
def api_follows_delete(req: FollowDeleteRequest):
    removed = douyin_user.STORE.remove((req.sec_uid or "").strip())
    return {
        "success": removed,
        "total": len(douyin_user.STORE.listing()),
        "error": "" if removed else "该用户不在关注列表中",
    }


@app.post("/api/follows/note")
def api_follows_note(req: FollowNoteRequest):
    ok = douyin_user.STORE.set_note((req.sec_uid or "").strip(), req.note)
    return {"success": ok, "error": "" if ok else "该用户不在关注列表中"}


def _user_page_ids(platform: str, sec_uid: str) -> List[Dict[str, Any]]:
    if platform == "bilibili":
        page = bili_parser.fetch_space_videos(sec_uid, 1)
    else:
        page = douyin_user.fetch_posts(sec_uid, "0", douyin_user.PAGE_SIZE)
    return [
        {"id": str(p.get("aweme_id") or ""), "title": p.get("title") or ""}
        for p in (page.get("posts") or [])
        if p.get("aweme_id")
    ]


@app.post("/api/follows/check")
def api_follows_check(req: FollowCheckRequest):
    users = douyin_user.STORE.listing()
    if req.sec_uids:
        wanted = {str(x) for x in req.sec_uids}
        users = [u for u in users if u.get("sec_uid") in wanted]
    limit = max(1, min(int(req.limit or 20), 50))
    users = users[:limit]

    updates: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    for user in users:
        sec_uid = user.get("sec_uid") or ""
        if not sec_uid:
            continue
        platform = (user.get("platform") or "douyin").strip().lower()
        try:
            items = _user_page_ids(platform, sec_uid)
        except Exception as exc:
            errors.append({
                "sec_uid": sec_uid,
                "nickname": user.get("nickname") or "",
                "error": str(exc),
            })
            continue

        ids = [item["id"] for item in items]
        last = (user.get("last_aweme_id") or "").strip()
        overflow = False
        if not last:
            new_count = 0
        elif last in ids:
            new_count = ids.index(last)
        else:
            new_count = len(ids)
            overflow = True

        try:
            douyin_user.STORE.set_new_count(sec_uid, new_count)
        except OSError:
            pass

        updates.append({
            "sec_uid": sec_uid,
            "nickname": user.get("nickname") or "",
            "new_count": new_count,
            "overflow": overflow,
            "total_seen": len(items),
            "latest": items[0]["title"] if items else "",
        })

    return {
        "success": True,
        "updates": updates,
        "errors": errors,
        "checked": len(users),
    }


def _upstream_detail(
    url: str, platform: str, status: int, trace: Optional[List[str]] = None
) -> str:
    text = "资源服务器返回 HTTP %d（%s）" % (status, _describe(url, platform))
    if trace and len(trace) > 1:
        text += "。依次试过的直链：%s" % "；".join(trace)
    if status >= 500 and _platform_of(url, platform) == "tiktok":
        text += (
            "。TikTok 这条是经代理取的，代理软件转发失败时自己也会回 502："
            "请确认它的分流规则覆盖了 TikTok 的 CDN 域名，或把模式切到「全局」。"
        )
    elif status in REJECT_CODES and _platform_of(url, platform) == "tiktok":
        text += "。该主机被 TikTok 边缘节点拒绝，请换节点或重新解析。"
    return text


NON_MEDIA_TYPES = (
    "text/html",
    "text/plain",
    "text/xml",
    "text/javascript",
    "application/json",
    "application/xml",
)


def _upstream_payload_problem(content_type: str, first: bytes) -> str:
    if not first:
        return "上游返回了空内容 —— 直链可能已失效，请重新解析一次再下载"
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in NON_MEDIA_TYPES:
        return "上游返回的不是媒体文件（Content-Type: %s）" % ctype
    if first[:1] in (b"<", b"{"):
        return "上游返回的是网页/JSON 而不是媒体文件"
    return ""


@app.get("/api/download")
def api_download(
    url: str = Query(..., description="媒体直链"),
    name: str = Query("douyin"),
    platform: str = Query("", description="平台"),
):
    _assert_allowed(url)

    trace: List[str] = []
    try:
        upstream = _open_url(url, platform, stream=True, timeout=60, trace=trace)
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="拉取资源失败（%s）：%s" % (_describe(url, platform), exc),
        )

    if upstream.status_code >= 400:
        code = upstream.status_code
        upstream.close()
        raise HTTPException(
            status_code=502, detail=_upstream_detail(url, platform, code, trace)
        )

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    length = upstream.headers.get("Content-Length")

    stream = upstream.iter_content(chunk_size=65536)
    try:
        first = next(stream, b"")
    except requests.RequestException as exc:
        upstream.close()
        raise HTTPException(
            status_code=502,
            detail="读取资源失败（%s）：%s" % (_describe(url, platform), exc),
        )

    reason = _upstream_payload_problem(content_type, first)
    if reason:
        upstream.close()
        raise HTTPException(
            status_code=502, detail="%s（%s）" % (reason, _describe(url, platform))
        )

    headers = {
        "Content-Disposition": _content_disposition(name),
        "Cache-Control": "no-cache",
    }
    if length:
        headers["Content-Length"] = length

    return StreamingResponse(
        chain([first], stream),
        media_type=content_type,
        headers=headers,
        background=BackgroundTask(upstream.close),
    )


MAX_ZIP_ITEMS = 300
ZIP_FETCH_WORKERS = 8
_EXT_WHITELIST = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov", ".mp3", ".m4a")


def _media_ext(url: str, content_type: Optional[str], hint: str = "") -> str:
    hinted = os.path.splitext(hint or "")[1].lower()
    if hinted in _EXT_WHITELIST:
        return ".jpg" if hinted == ".jpeg" else hinted
    ctype = (content_type or "").lower()
    if "mp4" in ctype or "video/" in ctype:
        return ".mp4"
    if "mpeg" in ctype or "mp3" in ctype or "audio/" in ctype:
        return ".mp3"
    if "jpeg" in ctype or "jpg" in ctype:
        return ".jpg"
    if "webp" in ctype:
        return ".webp"
    if "png" in ctype:
        return ".png"
    path = urlparse(url).path.lower()
    for ext in (".jpeg", ".jpg", ".webp", ".png", ".mp4", ".mov", ".mp3", ".m4a"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def _fetch_bytes(url: str, platform: str = "") -> Optional[tuple]:
    try:
        _assert_allowed(url)
        resp = _open_url(url, platform, stream=False, timeout=60)
    except (HTTPException, requests.RequestException):
        return None
    if resp.status_code >= 400 or not resp.content:
        return None
    return resp.content, resp.headers.get("Content-Type")


def _zip_entries(req: ZipRequest) -> List[tuple]:
    entries: List[tuple] = []
    if req.items:
        for it in req.items:
            url = (it.url or "").strip()
            if url.startswith("http"):
                entries.append((url, (it.name or "").strip()))
    elif req.urls:
        for url in req.urls:
            if isinstance(url, str) and url.startswith("http"):
                entries.append((url, ""))
    return entries[:MAX_ZIP_ITEMS]


def _build_zip_spool(entries, base: str):
    spool = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
    saved = 0
    try:
        with zipfile.ZipFile(spool, "w", zipfile.ZIP_STORED) as archive:
            for start in range(0, len(entries), ZIP_FETCH_WORKERS):
                batch = entries[start : start + ZIP_FETCH_WORKERS]
                with ThreadPoolExecutor(max_workers=ZIP_FETCH_WORKERS) as pool:
                    results = list(pool.map(lambda e: _fetch_bytes(e[0]), batch))
                for offset, item in enumerate(results):
                    if not item:
                        continue
                    content, ctype = item
                    url, hint = batch[offset]
                    index = start + offset + 1
                    if hint:
                        name = re.sub(r'[\\/:*?"<>|]', "_", hint)
                    else:
                        name = f"{base}_{index:03d}{_media_ext(url, ctype)}"
                    archive.writestr(name, content)
                    saved += 1
        spool.seek(0)
    except Exception:
        spool.close()
        raise
    return spool, saved


@app.post("/api/zip")
def api_zip(req: ZipRequest):
    entries = _zip_entries(req)
    if not entries:
        raise HTTPException(status_code=400, detail="没有可打包的资源地址")

    base = _safe_filename(req.name)
    spool, saved = _build_zip_spool(entries, base)

    if not saved:
        spool.close()
        raise HTTPException(status_code=502, detail="所有资源均下载失败，请稍后重试")

    headers = {
        "Content-Disposition": _content_disposition(f"{base}_打包_{saved}个文件.zip"),
        "Cache-Control": "no-cache",
    }
    return StreamingResponse(
        iter(lambda: spool.read(1024 * 1024), b""),
        media_type="application/zip",
        headers=headers,
    )


ZIP_TASK_TTL = 10 * 60
_zip_tasks: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_zip_tasks_lock = threading.Lock()


def _zip_tasks_gc() -> None:
    now = time.time()
    with _zip_tasks_lock:
        stale = [k for k, (stamp, _) in _zip_tasks.items() if now - stamp > ZIP_TASK_TTL]
        for key in stale:
            _zip_tasks.pop(key, None)


@app.post("/api/zip/prepare")
def api_zip_prepare(req: ZipRequest):
    entries = _zip_entries(req)
    if not entries:
        raise HTTPException(status_code=400, detail="没有可打包的资源地址")

    _zip_tasks_gc()
    base = _safe_filename(req.name)
    token = secrets.token_urlsafe(18)
    with _zip_tasks_lock:
        _zip_tasks[token] = (time.time(), {"entries": entries, "base": base})
    return {
        "token": token,
        "filename": f"{base}_打包.zip",
        "count": len(entries),
    }


@app.get("/api/zip/get")
def api_zip_get(token: str = Query("")):
    with _zip_tasks_lock:
        item = _zip_tasks.pop(token, None)
    if not item:
        raise HTTPException(
            status_code=404,
            detail="打包任务不存在或已过期，请回到页面重新点击「打包下载」",
        )

    payload = item[1]
    spool, saved = _build_zip_spool(payload["entries"], payload["base"])
    if not saved:
        spool.close()
        raise HTTPException(status_code=502, detail="所有资源均下载失败，请稍后重试")

    headers = {
        "Content-Disposition": _content_disposition(
            f"{payload['base']}_打包_{saved}个文件.zip"
        ),
        "Cache-Control": "no-cache",
    }
    return StreamingResponse(
        iter(lambda: spool.read(1024 * 1024), b""),
        media_type="application/zip",
        headers=headers,
        background=BackgroundTask(spool.close),
    )


# ---------------------------------------------------------------- 保存到本机


class SaveRequest(BaseModel):
    kind: str = "url"
    source: Optional[str] = None
    items: Optional[List[ZipItem]] = None
    name: Optional[str] = None
    mime: Optional[str] = None
    target_dir: Optional[str] = None


class SaveCancelRequest(BaseModel):
    id: str


_saver = disk_saver.SaveManager()
_LOOPBACK = requests.Session()
_LOOPBACK.trust_env = False


def _on_save_complete(task: disk_saver.SaveTask, payload: Dict[str, Any], location: str) -> None:
    video_key = (task.meta or {}).get("video_key") or ""
    if video_key:
        workbench_store.VIDEOS.mark_downloaded(video_key, location)


_saver.set_on_complete(_on_save_complete)


def _save_local_url(source: str) -> str:
    if not source.startswith("/api/"):
        raise disk_saver.SaveError("只能把本机 /api/ 接口作为下载源：%s" % source)
    if source == "/api/save" or source.startswith("/api/save?") or source.startswith("/api/save/"):
        raise disk_saver.SaveError("不能把 /api/save 自己作为下载源")
    return "http://127.0.0.1:%d%s" % (ACTUAL_PORT, source)


def _name_from_source(source: str) -> str:
    if source.startswith("/"):
        values = parse_qs(urlparse(source).query).get("name") or []
        return values[0].strip() if values else ""
    base = unquote(os.path.basename(urlparse(source).path or ""))
    return base.strip().strip(".")[:100]


def _open_save_stream(payload, task, sink) -> disk_saver.Stream:
    source = (payload.get("source") or "").strip()
    trace: List[str] = []
    if source.startswith("/"):
        resp = _LOOPBACK.get(_save_local_url(source), stream=True, timeout=(10, 900))
    else:
        _assert_allowed(source)
        resp = _open_url(
            source,
            payload.get("platform") or "",
            stream=True,
            timeout=(15, 120),
            trace=trace,
        )
    if resp.status_code >= 400:
        code = resp.status_code
        detail = _reason_from(resp)
        if not detail and trace:
            detail = _upstream_detail(source, payload.get("platform") or "", code, trace)
        resp.close()
        raise disk_saver.SaveError(detail or "资源服务器返回 HTTP %d" % code)
    total = int(resp.headers.get("Content-Length") or 0)
    return disk_saver.Stream(total, resp.iter_content(disk_saver.CHUNK), resp.close)


def _open_save_zip(payload, task, sink) -> disk_saver.Stream:
    entries = _zip_entries(
        ZipRequest(items=payload.get("items"), name=payload.get("name") or "")
    )
    if not entries:
        raise disk_saver.SaveError("没有可打包的资源地址")
    base = _safe_filename(payload.get("name") or "download")

    def chunks():
        disk_saver.write_zip_into(
            sink, entries, _fetch_bytes, task, base, _media_ext, _safe_filename
        )
        return
        yield

    return disk_saver.Stream(0, chunks())


# ---- 工作台专用保存处理器 ----


def _try_open_douyin_media(url: str) -> Tuple[Optional[Any], bytes, str]:
    """尝试打开抖音直链并读取首块做媒体有效性校验。"""
    trace: List[str] = []
    try:
        _assert_allowed(url)
        resp = _open_url(url, "douyin", stream=True, timeout=(15, 120), trace=trace)
    except Exception as exc:
        return None, b"", str(exc)

    if resp.status_code >= 400:
        code = resp.status_code
        resp.close()
        return None, b"", "HTTP %d" % code

    content_type = resp.headers.get("Content-Type", "application/octet-stream")
    it = resp.iter_content(chunk_size=disk_saver.CHUNK)
    try:
        first = next(it, b"")
    except requests.RequestException as exc:
        resp.close()
        return None, b"", str(exc)

    problem = _upstream_payload_problem(content_type, first)
    if problem:
        resp.close()
        return None, b"", problem

    return (resp, it), first, ""


def _open_wb_douyin_video(payload: Dict[str, Any], task: disk_saver.SaveTask, sink) -> disk_saver.Stream:
    """工作台抖音视频下载：直链过期或失败时自动通过 douyin_parse 刷新。"""
    video_key = payload.get("video_key") or ""
    share_url = (payload.get("share_url") or "").strip()
    video_urls = list(payload.get("video_urls") or [])
    last_synced = int(payload.get("last_synced_at") or 0)
    stale = (time.time() - last_synced) > 1500  # 超过 25 分钟先尝试刷新或失效兜底

    opened = None
    first = b""
    last_err = ""

    if video_urls and not stale:
        for candidate in video_urls:
            opened, first, last_err = _try_open_douyin_media(candidate)
            if opened is not None:
                break

    if opened is None and share_url:
        task.running("直链已刷新，正在重新解析高清地址…")
        try:
            fresh = douyin_parse(share_url)
            _remember_media_hosts(fresh)
            fresh_urls = list(fresh.get("video_urls") or [])
            if video_key:
                workbench_store.VIDEOS.update_video_detail(
                    video_key,
                    {
                        "video_urls": fresh_urls,
                        "qualities": fresh.get("qualities") or [],
                        "stats": fresh.get("stats") or {},
                        "duration": fresh.get("duration") or 0,
                        "cover": fresh.get("cover") or "",
                    },
                )
            for candidate in fresh_urls:
                opened, first, last_err = _try_open_douyin_media(candidate)
                if opened is not None:
                    break
        except Exception as exc:
            last_err = str(exc)

    # 若 stale 标记导致跳过旧链接且刷新也失败，再最后尝试一次旧链接
    if opened is None and video_urls and stale:
        for candidate in video_urls:
            opened, first, last_err = _try_open_douyin_media(candidate)
            if opened is not None:
                break

    if opened is None:
        raise disk_saver.SaveError("抖音视频取流失败：%s" % (last_err or "未获取到有效直链"))

    resp, it = opened
    total = int(resp.headers.get("Content-Length") or 0)
    return disk_saver.Stream(total, chain([first], it), resp.close)


def _open_wb_douyin_images(payload: Dict[str, Any], task: disk_saver.SaveTask, sink) -> disk_saver.Stream:
    """工作台抖音图集打包下载：无直链或过期时自动通过 douyin_parse 刷新。"""
    video_key = payload.get("video_key") or ""
    share_url = (payload.get("share_url") or "").strip()
    images = list(payload.get("images") or [])
    last_synced = int(payload.get("last_synced_at") or 0)

    if (not images or (time.time() - last_synced) > 1500) and share_url:
        task.running("正在获取高清图集地址…")
        try:
            fresh = douyin_parse(share_url)
            _remember_media_hosts(fresh)
            if fresh.get("images"):
                images = list(fresh["images"])
                if video_key:
                    workbench_store.VIDEOS.update_video_detail(
                        video_key,
                        {"images": images, "stats": fresh.get("stats") or {}},
                    )
        except Exception:
            if not images:
                raise

    entries = [(u, "") for u in images if isinstance(u, str) and u.startswith("http")]
    if not entries:
        raise disk_saver.SaveError("该图集没有可下载的图片地址")

    base = _safe_filename(payload.get("base_name") or "douyin_images")

    def chunks():
        disk_saver.write_zip_into(
            sink, entries, _fetch_bytes, task, base, _media_ext, _safe_filename
        )
        return
        yield

    return disk_saver.Stream(0, chunks())


def _open_wb_bili_video(payload: Dict[str, Any], task: disk_saver.SaveTask, sink) -> disk_saver.Stream:
    """工作台 B站 视频下载：解析最高可用档位 + ffmpeg 合流 + 顺带回填点赞量。"""
    video_key = payload.get("video_key") or ""
    bvid = (payload.get("bvid") or payload.get("aweme_id") or "").strip()
    if not bvid:
        raise disk_saver.SaveError("缺少 B站 BV 号")

    task.running("正在解析 B站 最高画质…")
    try:
        data = bili_parse(bvid)
        _remember_media_hosts(data)
    except BiliError as exc:
        raise disk_saver.SaveError(str(exc)) from exc
    except Exception as exc:
        raise disk_saver.SaveError("解析 B站 视频失败：%s" % exc) from exc

    cid = int(data.get("cid") or 0)
    if not cid:
        raise disk_saver.SaveError("未拿到 B站 视频分P编号（cid）")

    # 顺带把真实点赞量 / 播放量 / 时长回填到本地视频库
    if video_key:
        bili_stats = data.get("stats") or {}
        workbench_store.VIDEOS.update_video_detail(
            video_key,
            {
                "cid": cid,
                "duration": data.get("duration") or 0,
                "cover": data.get("cover") or "",
                "stats": {
                    "digg": bili_stats.get("like") or 0,
                    "play": bili_stats.get("view") or 0,
                    "comment": bili_stats.get("reply") or 0,
                    "share": bili_stats.get("share") or 0,
                    "collect": bili_stats.get("favorite") or 0,
                    "danmaku": bili_stats.get("danmaku") or 0,
                },
            },
        )

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise disk_saver.SaveError(
            "未找到 ffmpeg，无法合流 B站 音视频。请检查环境或配置 FFMPEG_PATH。"
        )

    play = _bili_play(bvid, cid)
    tracks = bili_parser.extract_tracks(play)
    video_map = tracks["video"]
    if not video_map:
        raise disk_saver.SaveError("该 B站 视频没有可用的视频轨")
    target = max(video_map)
    video_url = bili_parser.track_url(video_map[target])
    audio = tracks["audio"]
    audio_url = bili_parser.track_url(audio) if audio else None
    if not video_url:
        raise disk_saver.SaveError("B站 视频轨地址为空")

    task.running("正在下载并无损合流 B站 音视频…")
    workdir = tempfile.mkdtemp(prefix="wb_bili_")
    out_path = os.path.join(workdir, "merged.mp4")
    header_arg = _ffmpeg_header_arg()
    args = ["-headers", header_arg, "-i", video_url]
    if audio_url:
        args += ["-headers", header_arg, "-i", audio_url, "-map", "0:v:0", "-map", "1:a:0"]
    args += ["-c", "copy", "-movflags", "+faststart", "-y", out_path]

    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", *args],
            capture_output=True,
            timeout=FFMPEG_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise disk_saver.SaveError("B站 合流超时（视频过大或网络过慢）") from exc
    except Exception as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise disk_saver.SaveError("调用 ffmpeg 失败：%s" % exc) from exc

    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        err_tail = _tail(proc.stderr)
        shutil.rmtree(workdir, ignore_errors=True)
        raise disk_saver.SaveError("B站 合流失败：%s" % err_tail)

    file_size = os.path.getsize(out_path)
    fp = open(out_path, "rb")

    def _chunks():
        while True:
            buf = fp.read(disk_saver.CHUNK)
            if not buf:
                break
            yield buf

    def _cleanup():
        try:
            fp.close()
        except Exception:
            pass
        shutil.rmtree(workdir, ignore_errors=True)

    return disk_saver.Stream(file_size, _chunks(), _cleanup)


_saver.register("url", _open_save_stream)
_saver.register("zip", _open_save_zip)
_saver.register("wb_douyin_video", _open_wb_douyin_video)
_saver.register("wb_douyin_images", _open_wb_douyin_images)
_saver.register("wb_bili_video", _open_wb_bili_video)


@app.post("/api/save")
def api_save(req: SaveRequest):
    kind = (req.kind or "url").strip().lower()
    target_dir = (req.target_dir or "").strip() or workbench_store.SETTINGS.get().get("download_dir")

    if kind == "zip":
        items = [it for it in (req.items or []) if (it.url or "").startswith("http")]
        if not items:
            raise HTTPException(status_code=400, detail="没有可打包的资源地址")
        base_name = (req.name or "").strip() or "download"
        payload = {"items": items, "name": base_name}
        name = "%s_打包.zip" % _safe_filename(base_name)
        mime = "application/zip"
    elif kind == "url":
        source = (req.source or "").strip()
        if not source:
            raise HTTPException(status_code=400, detail="缺少下载地址")
        if source.startswith("/"):
            try:
                _save_local_url(source)
            except disk_saver.SaveError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        elif source.startswith("http"):
            _assert_allowed(source)
        else:
            raise HTTPException(status_code=400, detail="不支持的下载地址")
        payload = {"source": source}
        name = (req.name or "").strip() or _name_from_source(source) or "download"
        mime = req.mime or ""
    else:
        raise HTTPException(status_code=400, detail="不支持的保存类型：%s" % kind)

    task = _saver.start(kind, payload, name, mime, target_dir=target_dir)
    return task.snapshot()


@app.get("/api/save/status")
def api_save_status(id: str = Query("")):
    task = _saver.get(id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return task.snapshot()


@app.get("/api/save/list")
def api_save_list(limit: int = Query(30, ge=1, le=100)):
    return {"tasks": _saver.listing(limit)}


@app.post("/api/save/cancel")
def api_save_cancel(req: SaveCancelRequest):
    return {"success": _saver.cancel(req.id)}


# ---------------------------------------------------------------- 工作台核心接口

_sync_mgr = workbench_sync.SyncManager(on_media=_remember_media_hosts)

# 启动时把本地视频库里已缓存的媒体域名放进代理白名单，保证封面立即可显示
_remember_media_hosts(workbench_store.VIDEOS.all_media_urls())


class WorkbenchStatusRequest(BaseModel):
    video_keys: List[str]
    status: str = ""  # "", "todo", "skip", "done"


class WorkbenchSyncRequest(BaseModel):
    sec_uids: Optional[List[str]] = None
    pages: Optional[int] = None
    trigger: str = "manual"
    force: bool = False


class WorkbenchAuthorAddRequest(BaseModel):
    text: str


class WorkbenchAuthorMoreRequest(BaseModel):
    sec_uid: str
    cursor: str = ""


class WorkbenchAuthorDeleteRequest(BaseModel):
    sec_uid: str
    keep_collected: bool = True


class WorkbenchSettingsRequest(BaseModel):
    download_dir: Optional[str] = None
    organize_by_author: Optional[bool] = None
    auto_sync_on_open: Optional[bool] = None
    sync_pages: Optional[int] = None


class WorkbenchOpenFolderRequest(BaseModel):
    path: Optional[str] = None
    select_file: Optional[str] = None


class WorkbenchDownloadRequest(BaseModel):
    video_keys: List[str]


class WorkbenchPreviewRequest(BaseModel):
    video_key: str


def _enriched_authors() -> List[Dict[str, Any]]:
    users = douyin_user.STORE.listing()
    followed_uids = [u.get("sec_uid") or "" for u in users if u.get("sec_uid")]
    counts = workbench_store.VIDEOS.counts(followed_uids)
    by_author = counts.get("by_author") or {}
    sync_snap = _sync_mgr.snapshot()
    sync_results = sync_snap.get("authors_result") or {}

    enriched: List[Dict[str, Any]] = []
    for u in users:
        uid = u.get("sec_uid") or ""
        stat = by_author.get(
            uid,
            {
                "visible": 0,
                "unclassified": 0,
                "todo": 0,
                "done": 0,
                "skip": 0,
                "hidden": 0,
                "total": 0,
                "downloaded": 0,
                "latest_time": 0,
            },
        )
        item = dict(u)
        item["counts"] = stat
        item["sync"] = sync_results.get(uid) or {}
        enriched.append(item)
    return enriched


def _workbench_counts() -> Dict[str, Any]:
    users = douyin_user.STORE.listing()
    followed_uids = [u.get("sec_uid") or "" for u in users if u.get("sec_uid")]
    return workbench_store.VIDEOS.counts(followed_uids)


@app.get("/api/workbench/bootstrap")
def api_workbench_bootstrap(
    view: str = Query("all"),
    sec_uid: str = Query(""),
    sub_filter: str = Query("all"),
    sort_by: str = Query("create_time"),
    order: str = Query("desc"),
    keyword: str = Query(""),
    pin_top: bool = Query(False),
):
    users = douyin_user.STORE.listing()
    followed_set = {u.get("sec_uid") or "" for u in users if u.get("sec_uid")}
    videos = workbench_store.VIDEOS.query(
        view=view,
        sec_uid=sec_uid,
        sub_filter=sub_filter,
        sort_by=sort_by,
        order=order,
        keyword=keyword,
        followed_uids=followed_set,
        pin_top=pin_top,
    )
    return {
        "success": True,
        "settings": workbench_store.SETTINGS.get(),
        "authors": _enriched_authors(),
        "counts": workbench_store.VIDEOS.counts(followed_set),
        "sync": _sync_mgr.snapshot(),
        "videos": videos,
        "tasks": _saver.listing(30),
        "ffmpeg_available": bool(find_ffmpeg()),
        "douyin_cookie": douyin_hd.cookie_status(),
    }


@app.get("/api/workbench/videos")
def api_workbench_videos(
    view: str = Query("all"),
    sec_uid: str = Query(""),
    sub_filter: str = Query("all"),
    sort_by: str = Query("create_time"),
    order: str = Query("desc"),
    keyword: str = Query(""),
    pin_top: bool = Query(False),
):
    users = douyin_user.STORE.listing()
    followed_set = {u.get("sec_uid") or "" for u in users if u.get("sec_uid")}
    videos = workbench_store.VIDEOS.query(
        view=view,
        sec_uid=sec_uid,
        sub_filter=sub_filter,
        sort_by=sort_by,
        order=order,
        keyword=keyword,
        followed_uids=followed_set,
        pin_top=pin_top,
    )
    return {
        "success": True,
        "videos": videos,
        "counts": workbench_store.VIDEOS.counts(followed_set),
        "authors": _enriched_authors(),
    }


@app.post("/api/workbench/video/status")
def api_workbench_video_status(req: WorkbenchStatusRequest):
    keys = [str(k).strip() for k in (req.video_keys or []) if str(k).strip()]
    if not keys:
        return _error("请选择至少一条视频")
    try:
        changed = workbench_store.VIDEOS.set_status(keys, req.status)
    except WorkbenchError as exc:
        return _error(str(exc))
    return {
        "success": True,
        "updated": len(changed),
        "items": changed,
        "counts": _workbench_counts(),
        "authors": _enriched_authors(),
    }


@app.post("/api/workbench/video/preview")
def api_workbench_video_preview(req: WorkbenchPreviewRequest):
    """预览视频时按需刷新详情：抖音刷新防盗链直链，B站回填点赞量与封面信息。"""
    item = workbench_store.VIDEOS.get(req.video_key)
    if not item:
        return _error("未找到该视频记录")

    platform = (item.get("platform") or "douyin").lower()
    share_url = item.get("share_url") or ""
    last_synced = int(item.get("last_synced_at") or 0)
    need_refresh = (
        (platform == "bilibili" and int((item.get("stats") or {}).get("digg") or 0) == 0)
        or (platform == "douyin" and item.get("type") == "video" and (time.time() - last_synced > 1500 or not item.get("video_urls")))
        or (platform == "douyin" and item.get("type") == "images" and not item.get("images"))
    )

    if need_refresh and share_url:
        try:
            if platform == "bilibili":
                fresh = bili_parse(item.get("bvid") or item.get("aweme_id") or share_url)
                _remember_media_hosts(fresh)
                bstats = fresh.get("stats") or {}
                updated = workbench_store.VIDEOS.update_video_detail(
                    req.video_key,
                    {
                        "cid": fresh.get("cid") or 0,
                        "duration": fresh.get("duration") or 0,
                        "cover": fresh.get("cover") or "",
                        "stats": {
                            "digg": bstats.get("like") or 0,
                            "play": bstats.get("view") or 0,
                            "comment": bstats.get("reply") or 0,
                            "share": bstats.get("share") or 0,
                            "collect": bstats.get("favorite") or 0,
                            "danmaku": bstats.get("danmaku") or 0,
                        },
                    },
                )
                if updated:
                    item = updated
            else:
                fresh = douyin_parse(share_url)
                _remember_media_hosts(fresh)
                updated = workbench_store.VIDEOS.update_video_detail(
                    req.video_key,
                    {
                        "video_urls": fresh.get("video_urls") or [],
                        "images": fresh.get("images") or [],
                        "qualities": fresh.get("qualities") or [],
                        "stats": fresh.get("stats") or {},
                        "duration": fresh.get("duration") or 0,
                        "cover": fresh.get("cover") or "",
                    },
                )
                if updated:
                    item = updated
        except Exception:
            # 刷新失败时沿用本地缓存字段，不阻断弹窗打开
            pass

    return {"success": True, "video": item}


@app.post("/api/workbench/sync")
def api_workbench_sync(req: WorkbenchSyncRequest):
    snap = _sync_mgr.start_sync(
        sec_uids=req.sec_uids,
        pages=req.pages,
        trigger=req.trigger or "manual",
        force=req.force,
    )
    return {"success": True, "sync": snap}


@app.get("/api/workbench/sync/status")
def api_workbench_sync_status():
    return {
        "success": True,
        "sync": _sync_mgr.snapshot(),
        "counts": _workbench_counts(),
        "authors": _enriched_authors(),
    }


def _fallback_douyin_profile(sec_uid: str, work: Dict[str, Any]) -> Dict[str, Any]:
    au = work.get("author") if isinstance(work.get("author"), dict) else {}
    avatars = au.get("avatar") or []
    avatar = (
        work.get("author_avatar")
        or (avatars[0] if isinstance(avatars, list) and avatars else "")
        or ""
    )
    return {
        "platform": "douyin",
        "sec_uid": sec_uid,
        "uid": str(au.get("uid") or ""),
        "nickname": (au.get("nickname") or "").strip() or "抖音作者",
        "unique_id": "",
        "signature": "",
        "avatar": avatar,
        "follower_count": 0,
        "following_count": 0,
        "total_favorited": 0,
        "aweme_count": 0,
        "url": "https://www.douyin.com/user/%s" % sec_uid,
    }


def _fallback_bili_profile(mid: str, work: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "platform": "bilibili",
        "sec_uid": mid,
        "uid": mid,
        "nickname": (work.get("author") or "").strip() or "B站 UP主",
        "unique_id": "",
        "signature": "",
        "avatar": work.get("author_avatar") or "",
        "follower_count": 0,
        "following_count": 0,
        "total_favorited": 0,
        "aweme_count": 0,
        "url": "https://space.bilibili.com/%s" % mid,
    }


@app.post("/api/workbench/author/add")
def api_workbench_author_add(req: WorkbenchAuthorAddRequest):
    """添加关注作者：支持主页长短链、纯 sec_uid/mid，以及直接粘贴该作者的一条视频链接或分享文案。"""
    text = (req.text or "").strip()
    if not text:
        return _error("请粘贴作者主页链接或一条作者的视频链接")

    platform = _user_platform(text)
    profile: Optional[Dict[str, Any]] = None

    try:
        if platform == "bilibili":
            mid = bili_parser.extract_mid(text)
            if not mid:
                raise BiliError("未能识别 B站 UP 主 ID")
            profile = bili_parser.fetch_space_profile(mid)
        elif platform == "douyin":
            sec_uid = douyin_user.extract_sec_uid(text)
            profile = douyin_user.fetch_profile(sec_uid)
        else:
            detected = detect_platform(text)
            if detected == "douyin":
                platform = "douyin"
                try:
                    work = douyin_parse(text)
                    sec_uid = ((work.get("author") or {}).get("sec_uid") or "").strip()
                    if not sec_uid:
                        raise DouyinUserError("这条抖音作品里没有返回作者主页 ID，请直接粘贴作者主页链接")
                    try:
                        profile = douyin_user.fetch_profile(sec_uid)
                    except Exception:
                        profile = _fallback_douyin_profile(sec_uid, work)
                except ParseError as parse_exc:
                    # 可能是抖音主页短链（v.douyin.com/xxx -> /share/user/...），尝试按主页解析兜底
                    try:
                        sec_uid = douyin_user.extract_sec_uid(text)
                        profile = douyin_user.fetch_profile(sec_uid)
                    except DouyinUserError:
                        raise parse_exc
            elif detected == "bilibili":
                platform = "bilibili"
                try:
                    work = bili_parse(text)
                    mid = str(work.get("author_mid") or "").strip()
                    if not mid:
                        raise BiliError("这条 B站 视频里没有返回 UP 主 ID")
                    try:
                        profile = bili_parser.fetch_space_profile(mid)
                    except Exception:
                        profile = _fallback_bili_profile(mid, work)
                except BiliError as bili_exc:
                    # 可能是 b23.tv 短链指向 UP 主空间
                    resolved = bili_parser.resolve_short_link(text)
                    mid = bili_parser.extract_mid(resolved)
                    if not mid:
                        raise bili_exc
                    profile = bili_parser.fetch_space_profile(mid)
            else:
                return _user_reject(text)
    except (DouyinUserError, BiliError, ParseError) as exc:
        return _error(str(exc), platform)
    except Exception as exc:
        return _error("添加作者失败：%s: %s" % (type(exc).__name__, exc), platform)

    try:
        saved = douyin_user.STORE.upsert(profile)
    except DouyinUserError as exc:
        return _error(str(exc), platform)

    _remember_media_hosts(saved)
    snap = _sync_mgr.start_sync(sec_uids=[saved["sec_uid"]], trigger="author", force=True)
    return {
        "success": True,
        "author": saved,
        "authors": _enriched_authors(),
        "counts": _workbench_counts(),
        "sync": snap,
    }


@app.post("/api/workbench/author/more")
def api_workbench_author_more(req: WorkbenchAuthorMoreRequest):
    sec_uid = (req.sec_uid or "").strip()
    if not sec_uid:
        return _error("缺少作者 ID")
    try:
        result = _sync_mgr.load_more_author(sec_uid, cursor=req.cursor)
    except (WorkbenchError, DouyinUserError, BiliError) as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error("加载历史作品失败：%s: %s" % (type(exc).__name__, exc))

    return {
        "success": True,
        "result": result,
        "authors": _enriched_authors(),
        "counts": _workbench_counts(),
    }


@app.post("/api/workbench/author/delete")
def api_workbench_author_delete(req: WorkbenchAuthorDeleteRequest):
    sec_uid = (req.sec_uid or "").strip()
    removed = douyin_user.STORE.remove(sec_uid)
    if not removed:
        return _error("该作者不在关注列表中")
    _sync_mgr.clear_author(sec_uid)
    workbench_store.VIDEOS.remove_unclassified_by_author(sec_uid, keep_collected=req.keep_collected)
    return {
        "success": True,
        "authors": _enriched_authors(),
        "counts": _workbench_counts(),
    }


@app.get("/api/workbench/settings")
def api_workbench_settings_get():
    return {
        "success": True,
        "settings": workbench_store.SETTINGS.get(),
        "default_download_dir": workbench_store.SettingsStore.default_download_dir(),
    }


@app.post("/api/workbench/settings")
def api_workbench_settings_save(req: WorkbenchSettingsRequest):
    patch = req.model_dump(exclude_unset=True)
    try:
        updated = workbench_store.SETTINGS.update(patch)
    except WorkbenchError as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error("保存设置失败：%s" % exc)
    return {"success": True, "settings": updated}


@app.post("/api/workbench/pick-folder")
def api_workbench_pick_folder():
    """弹出 Windows 原生文件夹选择器（无需 tkinter）。"""
    if sys.platform != "win32":
        return _error("当前操作系统不支持原生文件夹弹窗，请手动输入完整路径")

    current = workbench_store.SETTINGS.get().get("download_dir") or ""
    escaped = current.replace("'", "''")
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; "
        "$owner.StartPosition = 'Manual'; "
        "$owner.Location = New-Object System.Drawing.Point(-32000, -32000); "
        "$owner.ShowInTaskbar = $false; "
        "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$dlg.Description = '选择视频保存文件夹'; "
        "$dlg.ShowNewFolderButton = $true; "
        f"$init = '{escaped}'; "
        "if ($init -and (Test-Path -LiteralPath $init)) { $dlg.SelectedPath = $init }; "
        "$res = $dlg.ShowDialog($owner); "
        "$owner.Dispose(); "
        "if ($res -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return _error("等待选择文件夹超时，请重新点击选择或直接粘贴路径")
    except Exception as exc:
        return _error("打开系统文件夹选择器失败：%s" % exc)

    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        return _error("文件夹选择器异常：%s" % (err or "未知错误"))

    chosen = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if not chosen:
        return {"success": True, "cancelled": True, "path": ""}
    return {"success": True, "cancelled": False, "path": chosen}


@app.post("/api/workbench/open-folder")
def api_workbench_open_folder(req: WorkbenchOpenFolderRequest):
    if sys.platform != "win32":
        return _error("仅 Windows 桌面支持直接唤起文件管理器")

    select_file = (req.select_file or "").strip()
    if select_file and os.path.isfile(select_file):
        try:
            subprocess.Popen(["explorer", "/select," + os.path.normpath(select_file)])
            return {"success": True, "opened": select_file}
        except Exception as exc:
            return _error("打开文件所在位置失败：%s" % exc)

    folder = (req.path or "").strip() or workbench_store.SETTINGS.get().get("download_dir") or ""
    if not folder:
        return _error("未设置下载路径")
    try:
        os.makedirs(folder, exist_ok=True)
        os.startfile(os.path.normpath(folder))
        return {"success": True, "opened": folder}
    except Exception as exc:
        return _error("打开下载文件夹失败：%s" % exc)


@app.post("/api/workbench/download")
def api_workbench_download(req: WorkbenchDownloadRequest):
    """提交一个或多个视频到工作台下载队列（直接落盘到用户设置的下载目录）。"""
    keys = [str(k).strip() for k in (req.video_keys or []) if str(k).strip()]
    if not keys:
        return _error("请选择要下载的视频")

    tasks: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []

    for vkey in keys:
        item = workbench_store.VIDEOS.get(vkey)
        if not item:
            errors.append({"video_key": vkey, "error": "本地记录不存在，请先同步作者视频"})
            continue

        platform = (item.get("platform") or "douyin").lower()
        author_name = item.get("author_name") or ""
        try:
            target_dir = workbench_store.SETTINGS.resolve_target_dir(author_name)
        except Exception:
            target_dir = workbench_store.SETTINGS.get()["download_dir"]

        base_name = _safe_filename(item.get("filename") or item.get("title") or item.get("aweme_id") or "video")
        if author_name and not workbench_store.SETTINGS.get().get("organize_by_author"):
            file_stem = _safe_filename(f"{base_name}_{author_name}")
        else:
            file_stem = base_name

        meta = {
            "video_key": vkey,
            "platform": platform,
            "author_name": author_name,
            "title": item.get("title") or "",
        }

        try:
            if platform == "bilibili":
                task = _saver.start(
                    "wb_bili_video",
                    {
                        "video_key": vkey,
                        "bvid": item.get("bvid") or item.get("aweme_id") or "",
                    },
                    name=f"{file_stem}.mp4",
                    mime="video/mp4",
                    target_dir=target_dir,
                    meta=meta,
                )
            elif item.get("type") == "images":
                task = _saver.start(
                    "wb_douyin_images",
                    {
                        "video_key": vkey,
                        "share_url": item.get("share_url") or "",
                        "images": item.get("images") or [],
                        "base_name": file_stem,
                        "last_synced_at": item.get("last_synced_at") or 0,
                    },
                    name=f"{file_stem}_图集.zip",
                    mime="application/zip",
                    target_dir=target_dir,
                    meta=meta,
                )
            else:
                task = _saver.start(
                    "wb_douyin_video",
                    {
                        "video_key": vkey,
                        "share_url": item.get("share_url") or "",
                        "video_urls": item.get("video_urls") or [],
                        "last_synced_at": item.get("last_synced_at") or 0,
                    },
                    name=f"{file_stem}.mp4",
                    mime="video/mp4",
                    target_dir=target_dir,
                    meta=meta,
                )
            tasks.append(task.snapshot())
        except Exception as exc:
            errors.append({"video_key": vkey, "error": str(exc)})

    if not tasks and errors:
        return _error(errors[0]["error"])

    return {
        "success": True,
        "tasks": tasks,
        "errors": errors,
    }


@app.get("/api/proxy")
def api_proxy(
    request: Request,
    url: str = Query(...),
    platform: str = Query(""),
):
    _assert_allowed(url)
    return _proxy_response(url, request.headers.get("Range"), platform)


def _proxy_response(url: str, range_header: Optional[str], platform: str = ""):
    headers = _headers_for(url, platform)
    if range_header:
        headers["Range"] = range_header

    try:
        upstream = _open_url(url, platform, headers=headers, stream=True, timeout=60)
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="代理请求失败（%s）：%s" % (_describe(url, platform), exc),
        )

    if upstream.url and upstream.url != url:
        try:
            _assert_allowed(upstream.url)
        except HTTPException:
            upstream.close()
            raise

    resp_headers = {
        "Cache-Control": "public, max-age=3600",
        "Accept-Ranges": "bytes",
    }
    for key in ("Content-Type", "Content-Length", "Content-Range", "ETag", "Last-Modified"):
        if key in upstream.headers:
            resp_headers[key] = upstream.headers[key]

    return StreamingResponse(
        upstream.iter_content(chunk_size=65536),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("Content-Type", "application/octet-stream"),
        headers=resp_headers,
    )


# ---------------------------------------------------------------- B站 专用接口

FFMPEG_TIMEOUT = 1800


def _ffmpeg_header_arg() -> str:
    return "".join(f"{key}: {value}\r\n" for key, value in BILI_HEADERS.items())


def _tail(raw: Optional[bytes], limit: int = 400) -> str:
    text = (raw or b"").decode("utf-8", "replace").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (" | ".join(lines[-4:]) or "未知错误")[:limit]


def _run_ffmpeg(args: List[str]) -> subprocess.CompletedProcess:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise HTTPException(
            status_code=503,
            detail="未找到 ffmpeg，无法合流 B站 高清（DASH 音视频分离）。",
        )
    try:
        return subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", *args],
            capture_output=True,
            timeout=FFMPEG_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="合流超时（视频过大或网络过慢）")


def _bili_play(bvid: str, cid: int) -> Dict[str, Any]:
    try:
        return bili_parser.get_client().playurl(bvid, cid)
    except BiliError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"请求 B站 接口失败：{exc}")


def _with_ext(name: str, ext: str) -> str:
    filename = _safe_filename(name)
    if not filename.lower().endswith(ext):
        filename += ext
    return filename


@app.get("/api/bili/tracks")
def api_bili_tracks(bvid: str = Query(...), cid: int = Query(...), duration: int = Query(0)):
    play = _bili_play(bvid, cid)
    qualities = bili_parser.build_qualities(play, duration)
    return {
        "success": True,
        "platform": "bilibili",
        "qualities": qualities,
        "audio": bili_parser.audio_info(play),
    }


@app.get("/api/bili/download")
def api_bili_download(
    bvid: str = Query(...),
    cid: int = Query(...),
    qn: int = Query(0),
    name: str = Query("bilibili"),
):
    play = _bili_play(bvid, cid)
    tracks = bili_parser.extract_tracks(play)
    video_map = tracks["video"]
    if not video_map:
        raise HTTPException(status_code=502, detail="该视频没有可用的视频轨")

    target = qn if qn in video_map else max(video_map)
    video_url = bili_parser.track_url(video_map[target])
    audio = tracks["audio"]
    audio_url = bili_parser.track_url(audio) if audio else None
    if not video_url:
        raise HTTPException(status_code=502, detail="视频轨地址为空")

    workdir = tempfile.mkdtemp(prefix="bili_")
    out_path = os.path.join(workdir, "merged.mp4")
    header_arg = _ffmpeg_header_arg()
    args = ["-headers", header_arg, "-i", video_url]
    if audio_url:
        args += ["-headers", header_arg, "-i", audio_url, "-map", "0:v:0", "-map", "1:a:0"]
    args += ["-c", "copy", "-movflags", "+faststart", "-y", out_path]

    proc = _run_ffmpeg(args)
    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=502, detail=f"ffmpeg 合流失败：{_tail(proc.stderr)}")

    headers = {
        "Content-Disposition": _content_disposition(_with_ext(name, ".mp4")),
        "Cache-Control": "no-cache",
    }
    return FileResponse(
        out_path,
        media_type="video/mp4",
        headers=headers,
        background=BackgroundTask(shutil.rmtree, workdir, True),
    )


@app.get("/api/bili/audio")
def api_bili_audio(bvid: str = Query(...), cid: int = Query(...), name: str = Query("bilibili")):
    play = _bili_play(bvid, cid)
    audio = bili_parser.extract_tracks(play)["audio"]
    audio_url = bili_parser.track_url(audio) if audio else None
    if not audio_url:
        raise HTTPException(status_code=502, detail="该视频没有独立音频轨")

    workdir = tempfile.mkdtemp(prefix="biliau_")
    out_path = os.path.join(workdir, "audio.mp3")
    args = [
        "-headers",
        _ffmpeg_header_arg(),
        "-i",
        audio_url,
        "-vn",
        "-c:a",
        "libmp3lame",
        "-q:a",
        "0",
        "-y",
        out_path,
    ]
    proc = _run_ffmpeg(args)
    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=502, detail=f"音频转换失败：{_tail(proc.stderr)}")

    headers = {
        "Content-Disposition": _content_disposition(_with_ext(name, ".mp3")),
        "Cache-Control": "no-cache",
    }
    return FileResponse(
        out_path,
        media_type="audio/mpeg",
        headers=headers,
        background=BackgroundTask(shutil.rmtree, workdir, True),
    )


@app.get("/api/bili/danmaku")
def api_bili_danmaku(bvid: str = Query(...), cid: int = Query(0), name: str = Query("danmaku")):
    client = bili_parser.get_client()
    try:
        target = cid or (client.view(bvid=bvid) or {}).get("cid")
        if not target:
            raise BiliError("没能确定该分P的弹幕编号（cid）")
        xml = client.danmaku(target)
    except BiliError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"弹幕拉取失败：{exc}")

    if not xml:
        raise HTTPException(status_code=502, detail="该视频没有弹幕")

    return Response(
        content=xml,
        media_type="application/xml; charset=utf-8",
        headers={"Content-Disposition": _content_disposition(_with_ext(name, ".xml"))},
    )


# ---------- B站 账号配置 ----------


def _bili_config_snapshot(probe: bool = True) -> Dict[str, Any]:
    status = bili_parser.cookie_status()
    account: Dict[str, Any] = {
        "logged_in": False,
        "vip": False,
        "uname": "",
        "checked": False,
        "error": "",
    }
    if probe and status.get("configured"):
        try:
            info = bili_parser.check_account()
            account.update({"logged_in": info["logged_in"], "vip": info["vip"], "uname": info["uname"]})
            account["checked"] = True
        except BiliError as exc:
            account["error"] = str(exc)
        except requests.RequestException as exc:
            account["error"] = f"网络异常，未能校验登录态：{exc}"
    return {"status": status, "account": account, "ffmpeg_available": bool(find_ffmpeg())}


@app.get("/api/bili/config")
def api_bili_config_get():
    payload = _bili_config_snapshot()
    payload.update({"success": True, "platform": "bilibili"})
    return payload


@app.post("/api/bili/config")
def api_bili_config_save(req: BiliConfigRequest):
    cookies = bili_parser.parse_cookie_input(req.text or "")
    if not cookies.get("SESSDATA"):
        return _error(
            "粘贴内容里没找到 SESSDATA。请确认复制的是 B站（bilibili.com）的 Cookie。",
            "bilibili",
        )

    verdict, detail = "unknown", ""
    try:
        info = bili_parser.check_account(cookies)
        if info["logged_in"]:
            verdict = "ok"
            detail = info.get("uname") or ""
        else:
            verdict = "invalid"
    except BiliError as exc:
        detail = str(exc)
    except requests.RequestException as exc:
        detail = f"网络异常：{exc}"

    parsed = {
        "cookie_names": sorted(cookies.keys()),
        "sessdata_length": len(cookies.get("SESSDATA") or ""),
    }

    if verdict == "invalid" and not req.force:
        return JSONResponse(
            status_code=200,
            content={
                "success": False,
                "platform": "bilibili",
                "verified": verdict,
                "parsed": parsed,
                "error": "这份 Cookie 没通过 B站 登录校验"
                + (f"（{detail}）" if detail else "（B站 返回未登录）"),
            },
        )

    bili_parser.write_config_file(cookies)
    bili_parser.reset_clients()

    payload = _bili_config_snapshot()
    payload.update(
        {
            "success": True,
            "platform": "bilibili",
            "verified": verdict,
            "parsed": parsed,
            "saved": True,
            "warning": (
                f"已验证登录成功（{detail}）"
                if verdict == "ok"
                else "已保存 Cookie"
            ),
        }
    )
    return payload


@app.delete("/api/bili/config")
def api_bili_config_clear():
    bili_parser.write_config_file({})
    bili_parser.reset_clients()
    payload = _bili_config_snapshot(probe=False)
    payload.update({"success": True, "platform": "bilibili", "cleared": True})
    payload["warning"] = "已清除本地保存的 Cookie，当前回到未登录状态"
    return payload


# ---------- 抖音 登录 Cookie 配置 ----------


class DouyinConfigRequest(BaseModel):
    text: str = ""


@app.get("/api/douyin/config")
def api_douyin_config_get():
    return {
        "success": True,
        "platform": "douyin",
        "status": douyin_hd.cookie_status(),
    }


@app.post("/api/douyin/config")
def api_douyin_config_save(req: DouyinConfigRequest):
    cookie_str = douyin_hd.parse_cookie_input(req.text or "")
    if not cookie_str:
        return _error(
            "未能从粘贴内容中解析出有效的 Cookie。请从浏览器 F12 网络请求头复制 Cookie 值，"
            "或粘贴插件导出的 cookies.txt / JSON。",
            "douyin",
        )
    douyin_hd.write_cookie_config(cookie_str)
    douyin_user.reset_client()
    st = douyin_hd.cookie_status()
    warning = (
        f"已保存抖音 Cookie（含 {st['key_count']} 个字段，已含 sessionid 登录态），正在重新同步时即可拉取最新与历史视频"
        if st.get("has_sessionid")
        else f"已保存抖音 Cookie（含 {st['key_count']} 个字段），但未检测到 sessionid，可能仍为游客态"
    )
    return {
        "success": True,
        "platform": "douyin",
        "saved": True,
        "status": st,
        "warning": warning,
    }


@app.delete("/api/douyin/config")
def api_douyin_config_clear():
    douyin_hd.write_cookie_config("")
    douyin_user.reset_client()
    return {
        "success": True,
        "platform": "douyin",
        "cleared": True,
        "status": douyin_hd.cookie_status(),
        "warning": "已清除本地保存的抖音 Cookie，当前回到未登录游客态",
    }


# ---------- TikTok 代理配置 ----------


@app.get("/api/tiktok/config")
def api_tiktok_config_get():
    return {
        "success": True,
        "platform": "tiktok",
        "proxy": tiktok_parser.proxy_status(probe=True),
        "config_file": os.path.basename(tiktok_parser.CONFIG_PATH),
    }


@app.post("/api/tiktok/config")
def api_tiktok_config_save(req: TikTokConfigRequest):
    proxy = tiktok_parser._normalize_proxy(req.proxy or "")
    if proxy and not proxy.lower().startswith(("http://", "https://", "socks")):
        return _error("代理地址要以 http:// 或 socks5:// 开头", "tiktok")
    tiktok_parser.write_config({"proxy": proxy})
    tiktok_parser.reset_session()
    reachable, detail = (False, "未配置代理")
    if proxy:
        reachable, detail = tiktok_parser._proxy_reaches_tiktok(proxy)
    return {
        "success": True,
        "platform": "tiktok",
        "saved": True,
        "verified": "ok" if reachable else "unreachable",
        "proxy": tiktok_parser.proxy_status(probe=not proxy),
        "warning": (
            "已清空代理配置"
            if not proxy
            else (f"代理已保存且实测可用（{proxy}）" if reachable else f"代理已保存但实测不可达：{detail}")
        ),
    }


@app.delete("/api/tiktok/config")
def api_tiktok_config_clear():
    tiktok_parser.write_config({"proxy": ""})
    tiktok_parser.reset_session()
    return {
        "success": True,
        "platform": "tiktok",
        "cleared": True,
        "proxy": tiktok_parser.proxy_status(probe=True),
        "warning": "已清除代理配置，改为自动探测常见本地端口",
    }


def _safe_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", (name or "").strip())
    return (name[:80].strip(" .")) or "douyin"


def _content_disposition(name: str, fallback: str = "download") -> str:
    filename = _safe_filename(name)
    root, ext = os.path.splitext(filename)
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", ext):
        root, ext = filename, ""
    ascii_root = re.sub(r"[^A-Za-z0-9._-]", "_", root).strip("_.") or fallback
    max_root = max(1, 60 - len(ext))
    ascii_name = ascii_root[:max_root].rstrip("_.") or fallback
    ascii_name = ascii_name + ext
    return (
        f"attachment; filename=\"{ascii_name}\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )


SERVICE_PORT_PLACEHOLDER = "__SERVICE_PORT__"


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index_page():
    path = os.path.join(STATIC_DIR, "index.html")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            html = handle.read()
    except OSError:
        raise HTTPException(
            status_code=500,
            detail=f"前端文件缺失：{path}",
        )
    html = html.replace(SERVICE_PORT_PLACEHOLDER, str(ACTUAL_PORT))
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


def _probe_existing_workbench(port: int) -> bool:
    """探测默认端口是否已经在运行本工作台，避免重复双击快捷方式起多份服务。"""
    if _port_available(port):
        return False
    try:
        resp = _LOOPBACK.get(f"http://127.0.0.1:{port}/api/workbench/settings", timeout=0.6)
        if resp.status_code == 200:
            data = resp.json()
            return bool(isinstance(data, dict) and data.get("success") and "settings" in data)
    except Exception:
        pass
    return False


def main():
    global ACTUAL_PORT
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass

    display_host = "127.0.0.1" if HOST in ("0.0.0.0", "::") else HOST
    if "--no-browser" not in sys.argv and _probe_existing_workbench(PORT):
        existing_url = f"http://{display_host}:{PORT}"
        print(f"视频下载工作台已在运行：{existing_url}，正在为您打开浏览器…")
        try:
            webbrowser.open(existing_url)
        except Exception:
            pass
        return

    ACTUAL_PORT = pick_port(PORT)
    url = f"http://{display_host}:{ACTUAL_PORT}"

    ffmpeg = find_ffmpeg()
    cfg = workbench_store.SETTINGS.get()
    print("=" * 64)
    print("  视频下载工作台（抖音 / B站 · 自动同步 · 分类筛选 · 批量下载）")
    print(f"  访问地址：{url}")
    if ACTUAL_PORT != PORT:
        print(f"  注意：默认端口 {PORT} 被占用，已自动改用 {ACTUAL_PORT}")
    print(f"  当前下载目录：{cfg['download_dir']}")
    print("  B站 高清合流（ffmpeg）：" + (ffmpeg if ffmpeg else "未找到，B站视频将无法合流"))
    print("=" * 64)

    if "--no-browser" not in sys.argv:
        def _open_browser() -> None:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        timer = threading.Timer(1.2, _open_browser)
        timer.daemon = True
        timer.start()
    uvicorn.run(app, host=HOST, port=ACTUAL_PORT, log_level="warning")


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    main()
