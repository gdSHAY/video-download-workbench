# -*- coding: utf-8 -*-
"""
视频下载工作台 · 本地状态与设置持久化。

包含两个原子 JSON 存储：
  1. SettingsStore (`workbench_settings.json`): 下载目录、按作者分目录、启动自动同步等设置；
  2. VideoStore    (`workbench_videos.json`):   已同步的作者视频、收藏分类（todo/skip/done）与下载记录。

遵循与 `douyin_user.FollowStore` 相同的「单锁 + 临时文件 + os.replace」原子写入模式，
避免断电/异常退出留下半截 JSON；文件损坏时自动退化为安全默认值。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import runtime_paths

VALID_STATUSES = ("", "todo", "skip", "done")
HIDDEN_IN_AUTHOR_VIEW = ("done", "skip")


class WorkbenchError(Exception):
    """工作台配置或操作失败，携带面向用户的中文提示。"""


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _probe_writable(directory: str) -> None:
    """校验目录是否存在或可创建且具备写入权限。"""
    if not directory:
        raise WorkbenchError("下载路径不能为空")
    if not os.path.isabs(directory):
        raise WorkbenchError("请填写完整的绝对路径（例如 D:\\Videos\\Douyin）")
    if os.path.exists(directory) and not os.path.isdir(directory):
        raise WorkbenchError("该路径已存在且不是文件夹：%s" % directory)
    try:
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, ".wb_write_probe")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.remove(probe)
    except OSError as exc:
        raise WorkbenchError("下载路径不可写（%s）：%s" % (directory, exc)) from exc


def safe_folder_name(name: str, fallback: str = "未命名作者") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", (name or "").strip()).strip(" .")
    return cleaned[:60] or fallback


class SettingsStore:
    """工作台全局设置持久化。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path or runtime_paths.config_path("workbench_settings.json")
        self._lock = threading.Lock()

    @property
    def path(self) -> str:
        return self._path

    @staticmethod
    def default_download_dir() -> str:
        return os.path.join(runtime_paths.app_dir(), "downloads")

    def _defaults(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "download_dir": self.default_download_dir(),
            "organize_by_author": False,
            "auto_sync_on_open": True,
            "sync_pages": 2,
            "updated_at": 0,
        }

    def _read_unlocked(self) -> Dict[str, Any]:
        defaults = self._defaults()
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        merged = dict(defaults)
        if isinstance(raw.get("download_dir"), str) and raw.get("download_dir").strip():
            merged["download_dir"] = os.path.abspath(raw["download_dir"].strip())
        merged["organize_by_author"] = bool(raw.get("organize_by_author", defaults["organize_by_author"]))
        merged["auto_sync_on_open"] = bool(raw.get("auto_sync_on_open", defaults["auto_sync_on_open"]))
        pages = _int(raw.get("sync_pages"), defaults["sync_pages"])
        merged["sync_pages"] = max(1, min(pages, 5))
        merged["updated_at"] = _int(raw.get("updated_at"), 0)
        return merged

    def get(self) -> Dict[str, Any]:
        with self._lock:
            return self._read_unlocked()

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            current = self._read_unlocked()
            if "download_dir" in patch and patch["download_dir"] is not None:
                raw_dir = str(patch["download_dir"]).strip().strip('"')
                if not raw_dir:
                    raw_dir = self.default_download_dir()
                elif not os.path.isabs(raw_dir):
                    raise WorkbenchError("请填写完整的绝对路径（例如 D:\\Videos\\Douyin）")
                normalized = os.path.abspath(raw_dir)
                _probe_writable(normalized)
                current["download_dir"] = normalized
            if "organize_by_author" in patch and patch["organize_by_author"] is not None:
                current["organize_by_author"] = bool(patch["organize_by_author"])
            if "auto_sync_on_open" in patch and patch["auto_sync_on_open"] is not None:
                current["auto_sync_on_open"] = bool(patch["auto_sync_on_open"])
            if "sync_pages" in patch and patch["sync_pages"] is not None:
                pages = _int(patch["sync_pages"], current["sync_pages"])
                current["sync_pages"] = max(1, min(pages, 5))
            current["updated_at"] = int(time.time())
            _atomic_write_json(self._path, current)
            return dict(current)

    def resolve_target_dir(self, author_name: str = "") -> str:
        cfg = self.get()
        base = cfg["download_dir"]
        if cfg.get("organize_by_author") and author_name:
            return os.path.join(base, safe_folder_name(author_name))
        return base


def make_video_key(platform: str, aweme_id: str) -> str:
    plat = (platform or "douyin").strip().lower() or "douyin"
    aid = str(aweme_id or "").strip()
    return "%s:%s" % (plat, aid)


def _normalize_stats(stats: Optional[Dict[str, Any]]) -> Dict[str, int]:
    src = stats if isinstance(stats, dict) else {}
    return {
        "digg": max(0, _int(src.get("digg"))),
        "play": max(0, _int(src.get("play"))),
        "comment": max(0, _int(src.get("comment"))),
        "share": max(0, _int(src.get("share"))),
        "collect": max(0, _int(src.get("collect"))),
        "danmaku": max(0, _int(src.get("danmaku"))),
    }


def _compact_qualities(qualities: Any) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    if not isinstance(qualities, list):
        return result
    for q in qualities[:6]:
        if not isinstance(q, dict):
            continue
        url = (q.get("url") or "").strip()
        urls = [str(u) for u in (q.get("urls") or []) if isinstance(u, str) and u.startswith("http")]
        if not url and urls:
            url = urls[0]
        if not url:
            continue
        result.append({
            "name": str(q.get("name") or ""),
            "label": str(q.get("label") or ""),
            "bit_rate": _int(q.get("bit_rate")),
            "resolution": _int(q.get("resolution")),
            "url": url,
            "urls": urls[:4] if urls else [url],
            "codec": str(q.get("codec") or "h264"),
            "is_h265": bool(q.get("is_h265")),
        })
    return result


class VideoStore:
    """关注作者视频库 + 收藏分类（待做 / 不做 / 已做）+ 下载记录。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path or runtime_paths.config_path("workbench_videos.json")
        self._lock = threading.Lock()

    @property
    def path(self) -> str:
        return self._path

    def _read_unlocked(self) -> Dict[str, Any]:
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {"version": 1, "videos": {}}
        if not isinstance(data, dict):
            return {"version": 1, "videos": {}}
        videos = data.get("videos")
        if not isinstance(videos, dict):
            videos = {}
        clean: Dict[str, Dict[str, Any]] = {}
        for key, item in videos.items():
            if not isinstance(item, dict) or not item.get("aweme_id"):
                continue
            vkey = str(item.get("video_key") or key)
            if item.get("status") not in VALID_STATUSES:
                item["status"] = ""
            clean[vkey] = item
        return {"version": 1, "videos": clean}

    def _write_unlocked(self, data: Dict[str, Any]) -> None:
        _atomic_write_json(self._path, data)

    def get(self, video_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._read_unlocked()["videos"].get(video_key)
            return dict(item) if item else None

    def all_media_urls(self) -> List[str]:
        """收集缓存中所有的媒体 URL，供服务启动时预登记进 _MEDIA_HOSTS。"""
        urls: List[str] = []
        with self._lock:
            videos = self._read_unlocked()["videos"]
            for item in videos.values():
                for field in ("cover", "author_avatar"):
                    val = item.get(field)
                    if isinstance(val, str) and val.startswith("http"):
                        urls.append(val)
                for field in ("video_urls", "images"):
                    vals = item.get(field) or []
                    if isinstance(vals, list):
                        for u in vals:
                            if isinstance(u, str) and u.startswith("http"):
                                urls.append(u)
                for q in item.get("qualities") or []:
                    if isinstance(q, dict) and isinstance(q.get("url"), str) and q["url"].startswith("http"):
                        urls.append(q["url"])
        return urls

    def upsert_author_posts(self, author: Dict[str, Any], posts: List[Dict[str, Any]]) -> Dict[str, Any]:
        """把某位作者拉取到的作品并入本地库。

        保留已有的用户状态（status / status_updated_at / downloaded / download_path /
        downloaded_at / first_seen_at），只刷新最新元数据、点赞/播放数与直链。
        """
        sec_uid = str(author.get("sec_uid") or "").strip()
        default_plat = (author.get("platform") or "douyin").strip().lower() or "douyin"
        author_name = (author.get("nickname") or "").strip()
        author_avatar = (author.get("avatar") or "").strip()
        now = int(time.time())

        added = 0
        updated = 0
        new_keys: List[str] = []

        with self._lock:
            data = self._read_unlocked()
            videos = data["videos"]

            for post in posts or []:
                if not isinstance(post, dict):
                    continue
                aweme_id = str(post.get("aweme_id") or post.get("bvid") or "").strip()
                if not aweme_id:
                    continue
                platform = (post.get("platform") or default_plat).strip().lower() or default_plat
                vkey = make_video_key(platform, aweme_id)

                post_author = post.get("author") if isinstance(post.get("author"), dict) else {}
                post_sec_uid = str(post_author.get("sec_uid") or sec_uid or "").strip()
                post_author_name = (post_author.get("nickname") or author_name or "").strip()
                post_avatar_list = post_author.get("avatar") or []
                post_avatar = (
                    post_avatar_list[0]
                    if isinstance(post_avatar_list, list) and post_avatar_list
                    else author_avatar
                )

                new_stats = _normalize_stats(post.get("stats"))
                old = videos.get(vkey)

                if old is not None:
                    # 列表接口（如 B 站 space）digg=0 时，不覆盖此前通过详情接口回填的真实点赞数
                    old_stats = _normalize_stats(old.get("stats"))
                    if platform == "bilibili" and new_stats["digg"] == 0 and old_stats["digg"] > 0:
                        new_stats["digg"] = old_stats["digg"]

                    merged = dict(old)
                    merged.update({
                        "video_key": vkey,
                        "platform": platform,
                        "aweme_id": aweme_id,
                        "sec_uid": post_sec_uid or old.get("sec_uid") or "",
                        "author_name": post_author_name or old.get("author_name") or "",
                        "author_avatar": post_avatar or old.get("author_avatar") or "",
                        "type": post.get("type") or old.get("type") or "video",
                        "title": (post.get("title") or old.get("title") or "").strip(),
                        "filename": (post.get("filename") or old.get("filename") or aweme_id).strip(),
                        "desc": (post.get("desc") if post.get("desc") is not None else old.get("desc") or "").strip(),
                        "cover": post.get("cover") or old.get("cover") or "",
                        "duration": _float(post.get("duration"), _float(old.get("duration"))),
                        "create_time": _int(post.get("create_time"), _int(old.get("create_time"))),
                        "share_url": post.get("share_url") or old.get("share_url") or "",
                        "is_top": bool(post.get("is_top", old.get("is_top"))),
                        "stats": new_stats,
                        "bvid": post.get("bvid") or old.get("bvid") or "",
                        "cid": _int(post.get("cid"), _int(old.get("cid"))),
                        "last_synced_at": now,
                    })
                    new_urls = [u for u in (post.get("video_urls") or []) if isinstance(u, str) and u.startswith("http")]
                    if new_urls:
                        merged["video_urls"] = new_urls[:5]
                    elif merged["type"] == "images":
                        merged["video_urls"] = []

                    new_imgs = [u for u in (post.get("images") or []) if isinstance(u, str) and u.startswith("http")]
                    if new_imgs:
                        merged["images"] = new_imgs

                    new_qualities = _compact_qualities(post.get("qualities"))
                    if new_qualities:
                        merged["qualities"] = new_qualities
                    elif merged["type"] == "images":
                        merged["qualities"] = []

                    videos[vkey] = merged
                    updated += 1
                else:
                    vtype = post.get("type") or "video"
                    record = {
                        "video_key": vkey,
                        "platform": platform,
                        "aweme_id": aweme_id,
                        "sec_uid": post_sec_uid,
                        "author_name": post_author_name,
                        "author_avatar": post_avatar or "",
                        "type": vtype,
                        "title": (post.get("title") or aweme_id).strip(),
                        "filename": (post.get("filename") or aweme_id).strip(),
                        "desc": (post.get("desc") or "").strip(),
                        "cover": post.get("cover") or "",
                        "duration": _float(post.get("duration")),
                        "create_time": _int(post.get("create_time")),
                        "share_url": post.get("share_url") or "",
                        "is_top": bool(post.get("is_top")),
                        "stats": new_stats,
                        "video_urls": [] if vtype == "images" else [
                            u for u in (post.get("video_urls") or []) if isinstance(u, str) and u.startswith("http")
                        ][:5],
                        "images": [
                            u for u in (post.get("images") or []) if isinstance(u, str) and u.startswith("http")
                        ],
                        "qualities": [] if vtype == "images" else _compact_qualities(post.get("qualities")),
                        "bvid": post.get("bvid") or "",
                        "cid": _int(post.get("cid")),
                        "status": "",
                        "status_updated_at": 0,
                        "downloaded": False,
                        "download_path": "",
                        "downloaded_at": 0,
                        "first_seen_at": now,
                        "last_synced_at": now,
                    }
                    videos[vkey] = record
                    added += 1
                    new_keys.append(vkey)

            self._write_unlocked(data)

        return {
            "added": added,
            "updated": updated,
            "total_fetched": len(posts or []),
            "new_keys": new_keys,
        }

    def set_status(self, video_keys: Iterable[str], status: str) -> List[Dict[str, Any]]:
        status_val = (status or "").strip().lower()
        if status_val not in VALID_STATUSES:
            raise WorkbenchError("不支持的收藏分类：%s" % status)

        now = int(time.time())
        changed: List[Dict[str, Any]] = []
        with self._lock:
            data = self._read_unlocked()
            videos = data["videos"]
            for key in video_keys:
                item = videos.get(key)
                if not item:
                    continue
                item["status"] = status_val
                item["status_updated_at"] = now
                videos[key] = item
                changed.append(dict(item))
            if changed:
                self._write_unlocked(data)
        return changed

    def mark_downloaded(self, video_key: str, path: str) -> Optional[Dict[str, Any]]:
        if not video_key:
            return None
        now = int(time.time())
        with self._lock:
            data = self._read_unlocked()
            item = data["videos"].get(video_key)
            if not item:
                return None
            item["downloaded"] = True
            item["download_path"] = path
            item["downloaded_at"] = now
            data["videos"][video_key] = item
            self._write_unlocked(data)
            return dict(item)

    def update_video_detail(self, video_key: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """在下载或预览触发详情解析后，回填最新的清晰度直链、点赞数、cid 等字段。"""
        if not video_key:
            return None
        now = int(time.time())
        with self._lock:
            data = self._read_unlocked()
            item = data["videos"].get(video_key)
            if not item:
                return None
            if isinstance(patch.get("stats"), dict):
                merged_stats = _normalize_stats(item.get("stats"))
                incoming = _normalize_stats(patch["stats"])
                for k, v in incoming.items():
                    if v > 0:
                        merged_stats[k] = v
                item["stats"] = merged_stats
            if isinstance(patch.get("video_urls"), list) and patch["video_urls"]:
                item["video_urls"] = [u for u in patch["video_urls"] if isinstance(u, str) and u.startswith("http")][:5]
            if isinstance(patch.get("images"), list) and patch["images"]:
                item["images"] = [u for u in patch["images"] if isinstance(u, str) and u.startswith("http")]
            if isinstance(patch.get("qualities"), list) and patch["qualities"]:
                item["qualities"] = _compact_qualities(patch["qualities"])
            if patch.get("cid"):
                item["cid"] = _int(patch["cid"])
            if patch.get("duration"):
                item["duration"] = _float(patch["duration"], _float(item.get("duration")))
            if patch.get("cover"):
                item["cover"] = patch["cover"]
            item["last_synced_at"] = now
            data["videos"][video_key] = item
            self._write_unlocked(data)
            return dict(item)

    def remove_unclassified_by_author(self, sec_uid: str, keep_collected: bool = True) -> int:
        """取消关注作者时清理缓存：默认保留待做/已做记录，只清掉未分类与不做。"""
        if not sec_uid:
            return 0
        removed = 0
        with self._lock:
            data = self._read_unlocked()
            videos = data["videos"]
            for key in list(videos.keys()):
                item = videos[key]
                if item.get("sec_uid") != sec_uid:
                    continue
                if keep_collected and item.get("status") in ("todo", "done"):
                    continue
                videos.pop(key, None)
                removed += 1
            if removed:
                self._write_unlocked(data)
        return removed

    def query(
        self,
        view: str = "all",
        sec_uid: str = "",
        sub_filter: str = "all",
        sort_by: str = "create_time",
        order: str = "desc",
        keyword: str = "",
        followed_uids: Optional[Set[str]] = None,
        pin_top: bool = False,
    ) -> List[Dict[str, Any]]:
        """按工作台视图、作者、分类、关键字和排序返回视频列表。

        核心业务规则：
          · 在 `all` 或 `author` 视图下，**严格隐藏** `status in ("done", "skip")` 的视频
            （实现「已做和不做的从作者页面去掉，不显示」）；
          · `todo` / `done` / `skip` 视图分别只展示对应分类的视频。
        """
        view = (view or "all").strip().lower()
        sub_filter = (sub_filter or "all").strip().lower()
        sort_by = (sort_by or "create_time").strip().lower()
        reverse = (order or "desc").strip().lower() != "asc"
        kw = (keyword or "").strip().lower()

        with self._lock:
            all_items = [dict(v) for v in self._read_unlocked()["videos"].values()]

        filtered: List[Dict[str, Any]] = []
        for item in all_items:
            status = item.get("status") or ""
            item_uid = item.get("sec_uid") or ""

            if view == "author":
                if sec_uid and item_uid != sec_uid:
                    continue
                if status in HIDDEN_IN_AUTHOR_VIEW:
                    continue
                if sub_filter == "unclassified" and status != "":
                    continue
                if sub_filter == "todo" and status != "todo":
                    continue
            elif view == "all":
                if followed_uids is not None and item_uid not in followed_uids:
                    continue
                if status in HIDDEN_IN_AUTHOR_VIEW:
                    continue
                if sub_filter == "unclassified" and status != "":
                    continue
                if sub_filter == "todo" and status != "todo":
                    continue
            elif view in ("todo", "done", "skip"):
                if status != view:
                    continue
                if sec_uid and item_uid != sec_uid:
                    continue
            else:
                if status in HIDDEN_IN_AUTHOR_VIEW:
                    continue

            if kw:
                hay = "%s %s %s" % (
                    item.get("title") or "",
                    item.get("author_name") or "",
                    item.get("desc") or "",
                )
                if kw not in hay.lower():
                    continue

            filtered.append(item)

        def _sort_key(it: Dict[str, Any]) -> Tuple[Any, ...]:
            stats = it.get("stats") or {}
            digg = _int(stats.get("digg"))
            play = _int(stats.get("play"))
            ctime = _int(it.get("create_time"))
            seen = _int(it.get("first_seen_at"))
            supd = _int(it.get("status_updated_at"))
            if sort_by == "digg":
                return (digg, play, ctime, seen)
            if sort_by == "play":
                return (play, digg, ctime, seen)
            if sort_by == "status_updated_at":
                return (supd, ctime, seen)
            return (ctime, seen, digg)

        filtered.sort(key=_sort_key, reverse=reverse)
        if pin_top and view == "author":
            filtered = [x for x in filtered if x.get("is_top")] + [
                x for x in filtered if not x.get("is_top")
            ]
        return filtered

    def counts(self, followed_uids: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """汇总各全局视图数量与每位作者统计。"""
        followed_set = set(followed_uids) if followed_uids is not None else None
        with self._lock:
            videos = list(self._read_unlocked()["videos"].values())

        all_visible = 0
        todo_total = 0
        done_total = 0
        skip_total = 0
        by_author: Dict[str, Dict[str, int]] = {}

        for item in videos:
            uid = item.get("sec_uid") or ""
            status = item.get("status") or ""
            ctime = _int(item.get("create_time"))

            if status == "todo":
                todo_total += 1
            elif status == "done":
                done_total += 1
            elif status == "skip":
                skip_total += 1

            in_followed = followed_set is None or uid in followed_set
            if in_followed and status not in HIDDEN_IN_AUTHOR_VIEW:
                all_visible += 1

            bucket = by_author.setdefault(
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
            bucket["total"] += 1
            if ctime > bucket["latest_time"]:
                bucket["latest_time"] = ctime
            if item.get("downloaded"):
                bucket["downloaded"] += 1

            if status == "todo":
                bucket["todo"] += 1
                bucket["visible"] += 1
            elif status == "done":
                bucket["done"] += 1
                bucket["hidden"] += 1
            elif status == "skip":
                bucket["skip"] += 1
                bucket["hidden"] += 1
            else:
                bucket["unclassified"] += 1
                bucket["visible"] += 1

        return {
            "all_visible": all_visible,
            "todo": todo_total,
            "done": done_total,
            "skip": skip_total,
            "by_author": by_author,
        }


SETTINGS = SettingsStore()
VIDEOS = VideoStore()
