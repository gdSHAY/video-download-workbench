# -*- coding: utf-8 -*-
"""
视频下载工作台 · 离线端到端单元测试。

覆盖：
  1. SettingsStore：默认设置、自定义下载路径创建与可写校验、非法/相对路径拦截；
  2. VideoStore：作者作品合并去重、二次同步不覆盖 todo/done/skip 与下载记录、
     作者页严格隐藏 done/skip、待做存入 todo 视图、按点赞量与发布时间升降序排序、损坏 JSON 恢复；
  3. disk_saver：自定义 target_dir 落盘与同名自动编号；
  4. SyncManager：离线 Mock 多作者同步、单作者报错不中断整批、并发同步去重；
  5. FastAPI TestClient：bootstrap / videos / status / settings / sync / download 端到端链路。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

import bili_parser  # noqa: E402
import disk_saver  # noqa: E402
import douyin_user  # noqa: E402
import server  # noqa: E402
import workbench_store  # noqa: E402
import workbench_sync  # noqa: E402

_passed = 0
_failed = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _passed
    if cond:
        _passed += 1
        print("[OK ] %s" % name)
    else:
        _failed.append(name)
        print("[FAIL] %s%s" % (name, (" -> " + str(extra)) if extra else ""))


def section(title: str) -> None:
    print("\n--- %s ---" % title)


TMP_DIR = tempfile.mkdtemp(prefix="wb_test_")

try:
    # =======================================================================
    section("1. SettingsStore：下载路径与校验")
    cfg_path = os.path.join(TMP_DIR, "settings.json")
    sstore = workbench_store.SettingsStore(cfg_path)
    init_cfg = sstore.get()
    check("默认开启自动同步", init_cfg["auto_sync_on_open"] is True)
    check("默认下载目录指向 downloads", init_cfg["download_dir"].endswith("downloads"))

    custom_dl = os.path.join(TMP_DIR, "custom_videos")
    updated_cfg = sstore.update({
        "download_dir": custom_dl,
        "organize_by_author": True,
        "auto_sync_on_open": False,
        "sync_pages": 3,
    })
    check("更新后自动创建下载目录", os.path.isdir(custom_dl))
    check("保存 organize_by_author", updated_cfg["organize_by_author"] is True)
    check("保存 sync_pages=3", updated_cfg["sync_pages"] == 3)
    check("按作者分目录路径拼接正确",
          sstore.resolve_target_dir("黑洞。") == os.path.join(custom_dl, "黑洞。"))

    rel_err = ""
    try:
        sstore.update({"download_dir": "relative/folder"})
    except workbench_store.WorkbenchError as exc:
        rel_err = str(exc)
    check("相对路径被拦截并给出中文提示", "绝对路径" in rel_err, rel_err)

    # =======================================================================
    section("2. VideoStore：合并、分类过滤、排序与损坏恢复")
    v_path = os.path.join(TMP_DIR, "videos.json")
    vstore = workbench_store.VideoStore(v_path)

    author_a = {"platform": "douyin", "sec_uid": "SEC_A", "nickname": "作者甲", "avatar": "https://p3.douyinpic.com/a.jpg"}
    author_b = {"platform": "bilibili", "sec_uid": "10086", "nickname": "作者乙", "avatar": "https://i0.hdslb.com/b.jpg"}

    posts_a = [
        {
            "platform": "douyin", "aweme_id": "101", "type": "video", "title": "低赞最新",
            "create_time": 2000, "stats": {"digg": 10, "play": 100},
            "video_urls": ["https://v26.douyinvod.com/101.mp4"],
        },
        {
            "platform": "douyin", "aweme_id": "102", "type": "video", "title": "高赞爆款",
            "create_time": 1000, "stats": {"digg": 9999, "play": 50000},
            "video_urls": ["https://v26.douyinvod.com/102.mp4"],
        },
        {
            "platform": "douyin", "aweme_id": "103", "type": "images", "title": "图集作品",
            "create_time": 1500, "stats": {"digg": 500, "play": 0},
            "images": ["https://p3.douyinpic.com/1.jpg", "https://p3.douyinpic.com/2.jpg"],
        },
    ]
    res_a = vstore.upsert_author_posts(author_a, posts_a)
    check("首次同步作者甲：新增 3 条", res_a["added"] == 3 and res_a["updated"] == 0)

    # 分类：101 待做，102 已做，103 不做
    vstore.set_status(["douyin:101"], "todo")
    vstore.set_status(["douyin:102"], "done")
    vstore.set_status(["douyin:103"], "skip")
    vstore.mark_downloaded("douyin:101", os.path.join(custom_dl, "101.mp4"))

    # 二次同步更新点赞数，必须保留 status 和 downloaded
    posts_a_v2 = [
        dict(posts_a[0], stats={"digg": 88, "play": 900}),
        dict(posts_a[1], stats={"digg": 12000, "play": 60000}),
        dict(posts_a[2], stats={"digg": 600}),
        {
            "platform": "douyin", "aweme_id": "104", "type": "video", "title": "新发布",
            "create_time": 3000, "stats": {"digg": 320, "play": 2000},
            "video_urls": ["https://v26.douyinvod.com/104.mp4"],
        },
    ]
    res_a2 = vstore.upsert_author_posts(author_a, posts_a_v2)
    check("二次同步：新增 1 条、更新 3 条", res_a2["added"] == 1 and res_a2["updated"] == 3)
    item101 = vstore.get("douyin:101")
    check("二次同步不覆盖 todo 状态", item101["status"] == "todo")
    check("二次同步不覆盖已下载记录", item101["downloaded"] is True and item101["download_path"].endswith("101.mp4"))
    check("二次同步更新最新点赞数", item101["stats"]["digg"] == 88)

    # 作者页查询：已做(102)与不做(103)必须从作者页去掉
    author_visible = vstore.query(view="author", sec_uid="SEC_A", sort_by="create_time", order="desc")
    visible_ids = [x["aweme_id"] for x in author_visible]
    check("作者页隐藏 done/skip，仅显示 104 与 101", visible_ids == ["104", "101"], str(visible_ids))

    # 按点赞量排序
    by_digg_desc = vstore.query(view="author", sec_uid="SEC_A", sort_by="digg", order="desc")
    check("作者页按点赞量降序（104:320 -> 101:88）", [x["aweme_id"] for x in by_digg_desc] == ["104", "101"])
    by_digg_asc = vstore.query(view="author", sec_uid="SEC_A", sort_by="digg", order="asc")
    check("作者页按点赞量升序（101:88 -> 104:320）", [x["aweme_id"] for x in by_digg_asc] == ["101", "104"])

    # 待做 / 已做 / 不做 视图
    check("待做视图包含 101", [x["aweme_id"] for x in vstore.query(view="todo")] == ["101"])
    check("已做视图包含 102", [x["aweme_id"] for x in vstore.query(view="done")] == ["102"])
    check("不做视图包含 103", [x["aweme_id"] for x in vstore.query(view="skip")] == ["103"])

    # B站详情回填点赞不被后续列表覆盖
    vstore.upsert_author_posts(author_b, [{
        "platform": "bilibili", "aweme_id": "BV1xx411c7mD", "bvid": "BV1xx411c7mD",
        "type": "video", "title": "B站测试", "create_time": 2500, "stats": {"digg": 0, "play": 4000},
    }])
    vstore.update_video_detail("bilibili:BV1xx411c7mD", {"stats": {"digg": 666}})
    vstore.upsert_author_posts(author_b, [{
        "platform": "bilibili", "aweme_id": "BV1xx411c7mD", "bvid": "BV1xx411c7mD",
        "type": "video", "title": "B站测试", "create_time": 2500, "stats": {"digg": 0, "play": 4500},
    }])
    b_item = vstore.get("bilibili:BV1xx411c7mD")
    check("B站列表 sync 不抹掉已回填的点赞量", b_item["stats"]["digg"] == 666 and b_item["stats"]["play"] == 4500)

    # 损坏 JSON 兜底
    corrupt_store = workbench_store.VideoStore(os.path.join(TMP_DIR, "corrupt.json"))
    with open(corrupt_store.path, "w", encoding="utf-8") as fh:
        fh.write("{broken json")
    check("损坏 JSON 退化为空列表不抛异常", corrupt_store.query(view="all") == [])

    # =======================================================================
    section("3. disk_saver：自定义下载目录落盘")
    sm = disk_saver.SaveManager()
    completed = []
    sm.set_on_complete(lambda task, payload, loc: completed.append((task.meta.get("video_key"), loc)))

    def fake_handler(payload, task, sink):
        return disk_saver.Stream(5, iter([b"hello"]))

    sm.register("fake", fake_handler)
    t1 = sm.start("fake", {}, "测试视频.mp4", target_dir=custom_dl, meta={"video_key": "douyin:101"})
    t2 = sm.start("fake", {}, "测试视频.mp4", target_dir=custom_dl, meta={"video_key": "douyin:101"})
    for _ in range(50):
        if t1.snapshot()["state"] == "done" and t2.snapshot()["state"] == "done":
            break
        time.sleep(0.05)
    locs = {os.path.basename(t1.snapshot()["location"]), os.path.basename(t2.snapshot()["location"])}
    check("自定义目录保存成功", t1.snapshot()["state"] == "done" and os.path.isfile(t1.snapshot()["location"]))
    check("同名文件自动重命名防覆盖", locs == {"测试视频.mp4", "测试视频 (2).mp4"}, str(locs))
    check("完成回调收到 video_key 与路径", len(completed) == 2 and completed[0][0] == "douyin:101")

    # =======================================================================
    section("4. SyncManager：离线 Mock 批量同步与容错")
    fstore = douyin_user.FollowStore(os.path.join(TMP_DIR, "follows.json"))
    fstore.upsert({"platform": "douyin", "sec_uid": "SEC_OK", "nickname": "正常作者"})
    fstore.upsert({"platform": "douyin", "sec_uid": "SEC_BAD", "nickname": "风控作者"})

    orig_profile = douyin_user.fetch_profile
    orig_posts = douyin_user.fetch_posts
    try:
        douyin_user.fetch_profile = lambda uid: {"platform": "douyin", "sec_uid": uid, "nickname": "正常作者"}
        def mock_posts(uid, cursor="0", count=18, use_cache=True):
            if uid == "SEC_BAD":
                raise douyin_user.UserError("模拟风控失败")
            return {
                "posts": [{"platform": "douyin", "aweme_id": "999", "type": "video", "title": "新同步视频", "create_time": 4000, "stats": {"digg": 77}}],
                "cursor": "10",
                "has_more": False,
            }
        douyin_user.fetch_posts = mock_posts

        mgr = workbench_sync.SyncManager(follow_store=fstore, video_store=vstore, settings_store=sstore)
        snap = mgr.start_sync(pages=1, trigger="manual", force=True)
        for _ in range(60):
            snap = mgr.snapshot()
            if not snap["running"]:
                break
            time.sleep(0.05)

        check("批量同步完成且不因单人失败中断", not snap["running"] and snap["done_authors"] == 2)
        check("成功作者已入库", vstore.get("douyin:999") is not None)
        check("失败作者记录在 errors", len(snap["errors"]) == 1 and snap["errors"][0]["sec_uid"] == "SEC_BAD")
    finally:
        douyin_user.fetch_profile = orig_profile
        douyin_user.fetch_posts = orig_posts

    # =======================================================================
    section("5. FastAPI TestClient 端到端接口测试")
    orig_settings = workbench_store.SETTINGS
    orig_videos = workbench_store.VIDEOS
    orig_follows = douyin_user.STORE
    orig_sync = server._sync_mgr
    try:
        workbench_store.SETTINGS = sstore
        workbench_store.VIDEOS = vstore
        douyin_user.STORE = fstore
        server._sync_mgr = mgr

        client = TestClient(server.app)
        r_home = client.get("/")
        check("GET / 返回工作台 HTML", r_home.status_code == 200 and "视频下载工作台" in r_home.text)

        r_boot = client.get("/api/workbench/bootstrap")
        boot = r_boot.json()
        check("bootstrap 返回设置与作者与统计",
              boot.get("success") is True and len(boot.get("authors", [])) == 2 and "counts" in boot)

        r_v = client.get("/api/workbench/videos?view=all&sort_by=digg&order=desc")
        vj = r_v.json()
        check("GET /api/workbench/videos 返回成功", vj.get("success") is True)

        r_st = client.post("/api/workbench/video/status", json={"video_keys": ["douyin:999"], "status": "done"})
        check("POST /api/workbench/video/status 成功", r_st.json().get("updated") == 1)

        r_cfg = client.post("/api/workbench/settings", json={"download_dir": custom_dl, "auto_sync_on_open": True})
        check("POST /api/workbench/settings 保存成功", r_cfg.json().get("success") is True)
        check("工作台 HTML 包含原主页按钮与添加作者/关注脚本",
              "btnAuthorOriginTop" in r_home.text and "openAddAuthorModal" in r_home.text and "followFromParsed" in r_home.text)

        # ---- 补充 /api/workbench/author/add 离线 Mock 测试 ----
        orig_srv_dy_parse = server.douyin_parse
        orig_srv_bili_parse = server.bili_parse
        orig_du_extract = douyin_user.extract_sec_uid
        orig_du_profile = douyin_user.fetch_profile
        orig_du_posts = douyin_user.fetch_posts
        orig_bili_profile = bili_parser.fetch_space_profile
        orig_bili_space = bili_parser.parse_space
        try:
            def mock_dy_parse(text):
                if "short_user" in text:
                    raise server.ParseError("主页短链非单条视频")
                return {
                    "aweme_id": "777001",
                    "author": {
                        "sec_uid": "MS4wLjABAAAA_MOCK_VIDEO_AUTHOR",
                        "uid": "123456",
                        "nickname": "视频提取作者",
                        "avatar": ["https://p3.douyinpic.com/v_au.jpg"],
                    },
                    "author_avatar": "https://p3.douyinpic.com/v_au.jpg",
                }

            server.douyin_parse = mock_dy_parse
            douyin_user.extract_sec_uid = lambda text: "MS4wLjABAAAA_MOCK_SHORT_USER"
            douyin_user.fetch_profile = lambda uid: {
                "platform": "douyin",
                "sec_uid": uid,
                "uid": "888",
                "nickname": "短链作者" if "SHORT" in uid else "视频提取作者",
                "avatar": "https://p3.douyinpic.com/au.jpg",
                "url": "https://www.douyin.com/user/" + uid,
            }
            douyin_user.fetch_posts = lambda uid, cursor="0", count=18, use_cache=True: {
                "posts": [], "cursor": "0", "has_more": False
            }
            server.bili_parse = lambda text, page=0: {
                "bvid": "BV1test12345",
                "author": "测试UP主",
                "author_mid": "987654",
                "author_avatar": "https://i0.hdslb.com/up.jpg",
            }
            bili_parser.fetch_space_profile = lambda mid: {
                "platform": "bilibili",
                "sec_uid": mid,
                "uid": mid,
                "nickname": "测试UP主",
                "avatar": "https://i0.hdslb.com/up.jpg",
                "url": "https://space.bilibili.com/" + mid,
            }
            bili_parser.parse_space = lambda mid, pn=1, pages=1: {
                "user": bili_parser.fetch_space_profile(mid),
                "posts": [],
                "cursor": "2",
                "has_more": False,
            }

            r_add1 = client.post("/api/workbench/author/add", json={"text": "https://www.douyin.com/video/777001"}).json()
            check("添加作者：粘贴抖音单视频自动提取作者",
                  r_add1.get("success") is True and r_add1["author"]["sec_uid"] == "MS4wLjABAAAA_MOCK_VIDEO_AUTHOR")
            for _ in range(40):
                if not mgr.snapshot()["running"]:
                    break
                time.sleep(0.05)

            r_add2 = client.post("/api/workbench/author/add", json={"text": "https://v.douyin.com/short_user/"}).json()
            check("添加作者：抖音主页短链自动回退主页解析",
                  r_add2.get("success") is True and r_add2["author"]["sec_uid"] == "MS4wLjABAAAA_MOCK_SHORT_USER")
            for _ in range(40):
                if not mgr.snapshot()["running"]:
                    break
                time.sleep(0.05)

            r_add3 = client.post("/api/workbench/author/add", json={"text": "https://www.bilibili.com/video/BV1test12345"}).json()
            check("添加作者：粘贴 B站 视频链接自动提取 UP主",
                  r_add3.get("success") is True and r_add3["author"]["sec_uid"] == "987654")
            for _ in range(40):
                if not mgr.snapshot()["running"]:
                    break
                time.sleep(0.05)

            # 16位 B站 mid 同步验证（走 space.bilibili.com/...）
            seen_space_args = []
            def mock_parse_space_16(text, pn=1, pages=1):
                seen_space_args.append(text)
                mid = bili_parser.extract_mid(text)
                if not mid:
                    raise bili_parser.BiliError("无法识别 UP 主")
                return {
                    "user": {"platform": "bilibili", "sec_uid": mid, "uid": mid, "nickname": "站在外面的Q", "url": f"https://space.bilibili.com/{mid}"},
                    "posts": [{"platform": "bilibili", "aweme_id": "BV16TEST", "bvid": "BV16TEST", "type": "video", "title": "16位测试", "create_time": 5000, "stats": {"play": 100}}],
                    "cursor": "2",
                    "has_more": False,
                }
            bili_parser.parse_space = mock_parse_space_16
            fstore.upsert({"platform": "bilibili", "sec_uid": "3747573686864583", "uid": "3747573686864583", "nickname": "站在外面的Q"})
            mgr.start_sync(sec_uids=["3747573686864583"], pages=1, trigger="manual", force=True)
            for _ in range(40):
                if not mgr.snapshot()["running"]:
                    break
                time.sleep(0.05)
            check("16位 B站 mid 同步传入 space.bilibili.com 链接且成功入库",
                  bool(seen_space_args and "space.bilibili.com/3747573686864583" in seen_space_args[0] and vstore.get("bilibili:BV16TEST") is not None),
                  str(seen_space_args))
        finally:
            server.douyin_parse = orig_srv_dy_parse
            server.bili_parse = orig_srv_bili_parse
            douyin_user.extract_sec_uid = orig_du_extract
            douyin_user.fetch_profile = orig_du_profile
            douyin_user.fetch_posts = orig_du_posts
            bili_parser.fetch_space_profile = orig_bili_profile
            bili_parser.parse_space = orig_bili_space

        # ---- 补充 pin_top 与 抖音 Cookie 解析/接口测试 ----
        vstore.upsert_author_posts(author_a, [
            {"platform": "douyin", "aweme_id": "201", "type": "video", "title": "普通最新", "create_time": 9000, "is_top": False, "stats": {"digg": 10}},
            {"platform": "douyin", "aweme_id": "202", "type": "video", "title": "置顶老视频", "create_time": 500, "is_top": True, "stats": {"digg": 999}},
        ])
        top_first = vstore.query(view="author", sec_uid="SEC_A", sort_by="create_time", order="desc", pin_top=True)
        check("pin_top=True 时置顶视频排在最前", top_first and top_first[0]["aweme_id"] == "202")

        import douyin_hd  # noqa: E402
        check("解析 Cookie 请求头格式",
              douyin_hd.parse_cookie_input("Cookie: ttwid=abc; sessionid=xyz\r\n") == "ttwid=abc; sessionid=xyz")
        check("解析 cookies.txt 格式（仅保留 douyin）",
              douyin_hd.parse_cookie_input(".douyin.com\tTRUE\t/\tFALSE\t0\tsessionid\ts1\n.baidu.com\tTRUE\t/\tFALSE\t0\tBAIDU\tx\n") == "sessionid=s1")
        check("解析 JSON 数组格式",
              douyin_hd.parse_cookie_input('[{"domain":".douyin.com","name":"ttwid","value":"t1"},{"name":"sessionid","value":"s2"}]') == "ttwid=t1; sessionid=s2")

        orig_dy_cfg_path = douyin_hd.douyin_config_path
        try:
            tmp_dy_cfg = os.path.join(TMP_DIR, "douyin_config.json")
            douyin_hd.douyin_config_path = lambda: tmp_dy_cfg
            r_dy_post = client.post("/api/douyin/config", json={"text": "Cookie: sessionid=test_sid; foo=bar"}).json()
            check("POST /api/douyin/config 保存并识别 sessionid",
                  r_dy_post.get("success") is True and r_dy_post["status"]["has_sessionid"] is True)
            hdrs = douyin_hd.detail_headers("anon_ttwid")
            check("detail_headers 注入已保存 Cookie 并补充 ttwid",
                  "sessionid=test_sid" in hdrs.get("Cookie", "") and "ttwid=anon_ttwid" in hdrs.get("Cookie", ""),
                  hdrs.get("Cookie", ""))
            r_dy_del = client.delete("/api/douyin/config").json()
            check("DELETE /api/douyin/config 清除成功",
                  r_dy_del.get("success") is True and r_dy_del["status"]["configured"] is False)
        finally:
            douyin_hd.douyin_config_path = orig_dy_cfg_path

        # ---- 补充 _content_disposition 版本号小数点 + 中文编码回归测试 ----
        cd_dot = server._content_disposition("GPT视频拆解Skill 根据 OpenAI 官方使用 6.3 Astra 制作视频的思路")
        try:
            cd_dot.encode("latin-1")
            cd_dot_latin1_ok = True
        except UnicodeEncodeError:
            cd_dot_latin1_ok = False
        check("_content_disposition 含 6.3 中文标题可 latin-1 编码", cd_dot_latin1_ok, cd_dot)

        cd_ext = server._content_disposition("测试 6.3 版本说明与非常长的中文标题" * 3 + ".mp4")
        try:
            cd_ext.encode("latin-1")
            cd_ext_latin1_ok = True
        except UnicodeEncodeError:
            cd_ext_latin1_ok = False
        check("_content_disposition 长中文名保留 .mp4 且 ASCII 合法",
              cd_ext_latin1_ok and '.mp4"' in cd_ext, cd_ext)
    finally:
        workbench_store.SETTINGS = orig_settings
        workbench_store.VIDEOS = orig_videos
        douyin_user.STORE = orig_follows
        server._sync_mgr = orig_sync

finally:
    shutil.rmtree(TMP_DIR, ignore_errors=True)

print("\n汇总：%d 通过 / %d 失败" % (_passed, len(_failed)))
if _failed:
    sys.exit(1)
