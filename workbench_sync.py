# -*- coding: utf-8 -*-
"""
视频下载工作台 · 后台同步引擎。

负责：
  1. 页面每次打开时自动更新同步所有关注作者的最新视频（带节流保护，避免连刷 F5 撞风控）；
  2. 手动触发「全部同步」或「单作者同步」；
  3. 某位作者页面手动「加载更多历史作品」并持久化到 VideoStore；
  4. 线程安全的进度快照供前端 800ms 轮询。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional

import bili_parser
import douyin_user
import workbench_store

#: 自动打开触发的最小冷却间隔（秒）：避免用户在 30 秒内连刷页面反复打接口
AUTO_SYNC_COOLDOWN = 30


class SyncManager:
    """串行后台同步控制器。"""

    def __init__(
        self,
        follow_store: Optional[douyin_user.FollowStore] = None,
        video_store: Optional[workbench_store.VideoStore] = None,
        settings_store: Optional[workbench_store.SettingsStore] = None,
        on_media: Optional[Callable[[Any], None]] = None,
    ) -> None:
        self._follows = follow_store or douyin_user.STORE
        self._videos = video_store or workbench_store.VIDEOS
        self._settings = settings_store or workbench_store.SETTINGS
        self._on_media = on_media

        self._lock = threading.Lock()
        self._running = False
        self._trigger = "manual"
        self._total_authors = 0
        self._done_authors = 0
        self._current_author = ""
        self._current_sec_uid = ""
        self._started_at = 0
        self._finished_at = 0
        self._last_full_sync_at = 0
        self._new_total = 0
        self._authors_result: Dict[str, Dict[str, Any]] = {}
        self._errors: List[Dict[str, str]] = []

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "trigger": self._trigger,
                "total_authors": self._total_authors,
                "done_authors": self._done_authors,
                "current_author": self._current_author,
                "current_sec_uid": self._current_sec_uid,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "last_full_sync_at": self._last_full_sync_at,
                "new_total": self._new_total,
                "authors_result": {k: dict(v) for k, v in self._authors_result.items()},
                "errors": list(self._errors),
            }

    def start_sync(
        self,
        sec_uids: Optional[List[str]] = None,
        pages: Optional[int] = None,
        trigger: str = "manual",
        force: bool = False,
    ) -> Dict[str, Any]:
        """启动后台同步任务；若已有同步正在运行则直接返回当前快照。"""
        users = self._follows.listing()
        if sec_uids:
            wanted = {str(x).strip() for x in sec_uids if str(x).strip()}
            users = [u for u in users if u.get("sec_uid") in wanted]

        is_full = not sec_uids
        now = int(time.time())

        with self._lock:
            if self._running:
                snap = self._snapshot_unlocked()
                snap["skipped"] = False
                return snap

            if (
                trigger == "auto"
                and is_full
                and not force
                and self._last_full_sync_at > 0
                and now - self._last_full_sync_at < AUTO_SYNC_COOLDOWN
            ):
                snap = self._snapshot_unlocked()
                snap["skipped"] = True
                snap["skip_reason"] = "距离上次同步不足 %d 秒" % AUTO_SYNC_COOLDOWN
                return snap

            if not users:
                self._finished_at = now
                snap = self._snapshot_unlocked()
                snap["skipped"] = False
                return snap

            cfg_pages = pages if pages is not None else self._settings.get().get("sync_pages", 2)
            pages_to_fetch = max(1, min(int(cfg_pages or 2), 5))

            self._running = True
            self._trigger = trigger
            self._total_authors = len(users)
            self._done_authors = 0
            self._current_author = users[0].get("nickname") or ""
            self._current_sec_uid = users[0].get("sec_uid") or ""
            self._started_at = now
            self._finished_at = 0
            self._new_total = 0
            self._errors = []

        threading.Thread(
            target=self._run_batch,
            args=(users, pages_to_fetch, is_full),
            name="wb-sync-%d" % now,
            daemon=True,
        ).start()
        return self.snapshot()

    def _snapshot_unlocked(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "trigger": self._trigger,
            "total_authors": self._total_authors,
            "done_authors": self._done_authors,
            "current_author": self._current_author,
            "current_sec_uid": self._current_sec_uid,
            "started_at": self._started_at,
            "finished_at": self._finished_at,
            "last_full_sync_at": self._last_full_sync_at,
            "new_total": self._new_total,
            "authors_result": {k: dict(v) for k, v in self._authors_result.items()},
            "errors": list(self._errors),
        }

    def _sync_one_douyin(self, user: Dict[str, Any], pages: int) -> Dict[str, Any]:
        sec_uid = user["sec_uid"]
        profile = dict(user)
        try:
            fresh_profile = douyin_user.fetch_profile(sec_uid)
            profile.update({k: v for k, v in fresh_profile.items() if v not in (None, "", 0)})
        except Exception:
            # 资料接口偶发风控时，直接用已有资料去拉作品列表
            pass

        posts: List[Dict[str, Any]] = []
        cursor = "0"
        has_more = True
        login_limited = False
        for _ in range(pages):
            page = douyin_user.fetch_posts(
                sec_uid, cursor=cursor, count=35, use_cache=False
            )
            if page.get("login_limited"):
                login_limited = True
            page_posts = page.get("posts") or []
            posts.extend(page_posts)
            cursor = str(page.get("cursor") or "0")
            has_more = bool(page.get("has_more"))
            if not has_more or not page_posts:
                break

        seen = set()
        unique: List[Dict[str, Any]] = []
        for post in posts:
            aid = str(post.get("aweme_id") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            unique.append(post)

        return {
            "user": profile,
            "posts": unique,
            "cursor": cursor,
            "has_more": has_more,
            "login_limited": login_limited,
        }

    def _sync_one_bilibili(self, user: Dict[str, Any], pages: int) -> Dict[str, Any]:
        mid = str(user.get("sec_uid") or user.get("uid") or "").strip()
        space_url = (user.get("url") or "").strip()
        if "space.bilibili.com/" not in space_url:
            space_url = "https://space.bilibili.com/%s" % mid
        return bili_parser.parse_space(space_url, pn=1, pages=pages)

    def _sync_single_author(self, user: Dict[str, Any], pages: int) -> Dict[str, Any]:
        sec_uid = user.get("sec_uid") or ""
        platform = (user.get("platform") or "douyin").strip().lower()

        if platform == "bilibili":
            res = self._sync_one_bilibili(user, pages)
        else:
            res = self._sync_one_douyin(user, pages)

        profile = res.get("user") or user
        posts = res.get("posts") or []

        if self._on_media is not None:
            self._on_media(res)

        merge_info = self._videos.upsert_author_posts(profile, posts)

        # 更新 FollowStore 中的资料快照与最新作品基线
        try:
            self._follows.upsert(profile)
            if posts and posts[0].get("aweme_id"):
                self._follows.record_first_post(sec_uid, str(posts[0]["aweme_id"]))
            self._follows.mark_checked(sec_uid, profile)
        except Exception:
            pass

        return {
            "ok": True,
            "sec_uid": sec_uid,
            "nickname": profile.get("nickname") or user.get("nickname") or "",
            "platform": platform,
            "added": merge_info["added"],
            "updated": merge_info["updated"],
            "fetched": merge_info["total_fetched"],
            "cursor": str(res.get("cursor") or ""),
            "has_more": bool(res.get("has_more")),
            "login_limited": bool(res.get("login_limited")),
            "synced_at": int(time.time()),
            "error": "",
        }

    def _run_batch(self, users: List[Dict[str, Any]], pages: int, is_full: bool) -> None:
        try:
            for idx, user in enumerate(users):
                sec_uid = user.get("sec_uid") or ""
                nickname = user.get("nickname") or sec_uid
                with self._lock:
                    self._current_author = nickname
                    self._current_sec_uid = sec_uid
                try:
                    info = self._sync_single_author(user, pages)
                    with self._lock:
                        self._authors_result[sec_uid] = info
                        self._new_total += info["added"]
                except Exception as exc:  # noqa: BLE001 - 单人失败不中断整批
                    err_msg = str(exc)
                    with self._lock:
                        prev = self._authors_result.get(sec_uid, {})
                        self._authors_result[sec_uid] = {
                            "ok": False,
                            "sec_uid": sec_uid,
                            "nickname": nickname,
                            "platform": (user.get("platform") or "douyin").lower(),
                            "added": 0,
                            "updated": 0,
                            "fetched": 0,
                            "cursor": prev.get("cursor", ""),
                            "has_more": prev.get("has_more", False),
                            "synced_at": int(time.time()),
                            "error": err_msg,
                        }
                        self._errors.append({
                            "sec_uid": sec_uid,
                            "nickname": nickname,
                            "error": err_msg,
                        })
                finally:
                    with self._lock:
                        self._done_authors = idx + 1
                # 轻度间隔，降低连续打抖音/B站接口被风控的概率
                if idx + 1 < len(users):
                    time.sleep(0.35)
        finally:
            now = int(time.time())
            with self._lock:
                self._running = False
                self._current_author = ""
                self._current_sec_uid = ""
                self._finished_at = now
                if is_full:
                    self._last_full_sync_at = now

    def load_more_author(self, sec_uid: str, cursor: str = "") -> Dict[str, Any]:
        """为指定作者继续拉取下一页历史作品并合并入库。"""
        user = self._follows.find(sec_uid)
        if not user:
            raise workbench_store.WorkbenchError("该作者不在关注列表中")

        platform = (user.get("platform") or "douyin").strip().lower()
        with self._lock:
            prev = self._authors_result.get(sec_uid, {})
            next_cursor = (cursor or prev.get("cursor") or "").strip()

        if not next_cursor:
            next_cursor = "2" if platform == "bilibili" else "0"

        if platform == "bilibili":
            page = bili_parser.fetch_space_videos(sec_uid, int(next_cursor or 2))
        else:
            page = douyin_user.fetch_posts(
                sec_uid, cursor=next_cursor, count=douyin_user.PAGE_SIZE, use_cache=False
            )

        if self._on_media is not None:
            self._on_media(page)

        posts = page.get("posts") or []
        merge_info = self._videos.upsert_author_posts(user, posts)

        result_entry = {
            "ok": True,
            "sec_uid": sec_uid,
            "nickname": user.get("nickname") or "",
            "platform": platform,
            "added": merge_info["added"],
            "updated": merge_info["updated"],
            "fetched": merge_info["total_fetched"],
            "cursor": str(page.get("cursor") or ""),
            "has_more": bool(page.get("has_more")),
            "synced_at": int(time.time()),
            "error": "",
        }
        with self._lock:
            self._authors_result[sec_uid] = result_entry
        return result_entry

    def clear_author(self, sec_uid: str) -> None:
        with self._lock:
            self._authors_result.pop(sec_uid, None)
