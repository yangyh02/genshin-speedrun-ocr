#!/usr/bin/env python3
"""
B站视频爬取模块
基于 bilibili-api-python 实现搜索、获取下载链接，requests 流式下载。

依赖:
    pip install bilibili-api-python requests

使用前设置环境变量（从 B站 Cookie 中获取）:
    export BILI_SESSDATA="your_sessdata"
    export BILI_BILI_JCT="your_bili_jct"
"""

import asyncio
import hashlib
import json
import logging
import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import requests
from bilibili_api import search, Credential
from bilibili_api.search import OrderVideo
from bilibili_api.video import Video

logger = logging.getLogger("bilibili_crawler")


# ============================================================
# 数据模型
# ============================================================

@dataclass
class CrawlerConfig:
    sessdata: str = field(default_factory=lambda: os.environ.get("BILI_SESSDATA", ""))
    bili_jct: str = field(default_factory=lambda: os.environ.get("BILI_BILI_JCT", ""))

    min_delay: float = 3.0
    max_delay: float = 5.0
    max_retries: int = 3
    retry_cooldown: float = 30.0

    videos_per_keyword: int = 5
    max_duration: int = 180
    min_duration: int = 0
    order_type: str = "pubdate"
    time_start: str = ""          # 发布时间起点 "YYYY-MM-DD"，空则不限制
    time_end: str = ""            # 发布时间终点 "YYYY-MM-DD"，空则不限制
    video_quality: int = 64        # 16=360p, 32=480p, 64=720p, 80=1080p
    output_dir: str = "./videos"
    track_file: str = "./processed_videos.json"

    user_agents: list = field(default_factory=lambda: [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    ])


@dataclass
class VideoResult:
    bvid: str
    title: str
    description: str
    author: str
    tags: list[str]
    duration: int
    cover_url: str
    video_path: str
    keyword: str
    downloaded_at: str


# ============================================================
# 处理记录
# ============================================================

class ProcessTracker:
    def __init__(self, track_file: str):
        self._path = Path(track_file)
        self._records: dict[str, dict] = {}
        self._load()

    def _load(self):
        if self._path.exists():
            try:
                self._records = json.loads(self._path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                logger.warning("处理记录损坏，重新创建")
                self._records = {}

    def _save(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(self._records, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def is_processed(self, bvid: str) -> bool:
        return bvid in self._records

    def mark_processed(self, result: VideoResult):
        self._records[result.bvid] = {
            "title": result.title, "author": result.author,
            "duration": result.duration, "keyword": result.keyword,
            "video_path": result.video_path, "downloaded_at": result.downloaded_at,
        }
        self._save()


# ============================================================
# B站 API 客户端（基于 bilibili-api-python）
# ============================================================

class BilibiliClient:

    SEARCH_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"
    PLAYURL_URL = "https://api.bilibili.com/x/player/wbi/playurl"
    NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

    _MIXIN_TABLE = [
        46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
        27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
        37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
        22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 52, 34, 44,
    ]

    def __init__(self, config: CrawlerConfig):
        self.config = config
        self._guest_mode = not config.sessdata
        if self._guest_mode:
            if config.video_quality > 32:
                logger.info("免登录模式：画质从 qn=%d 降至 qn=32 (480p)", config.video_quality)
                config.video_quality = 32
            logger.info("免登录模式：搜索+480p 下载可用，无需 Cookie")
        self._credential = Credential(sessdata=config.sessdata, bili_jct=config.bili_jct)
        self._session = requests.Session()
        self._wbi_keys: Optional[tuple[str, str]] = None

    # --- 内部工具 ---

    def _random_delay(self):
        time.sleep(random.uniform(self.config.min_delay, self.config.max_delay))

    def _random_ua(self) -> str:
        return random.choice(self.config.user_agents)

    def _headers(self, referer: str = "https://www.bilibili.com") -> dict:
        h = {
            "User-Agent": self._random_ua(),
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
        }
        if self.config.sessdata:
            h["Cookie"] = f"SESSDATA={self.config.sessdata}; bili_jct={self.config.bili_jct}"
        return h

    @staticmethod
    def _run(coro):
        return asyncio.run(coro)

    # --- 业务接口 ---

    def search(self, keyword: str, count: int = 5, order_type: str = "pubdate",
               time_start: str = "", time_end: str = "") -> list[dict]:
        results: list[dict] = []
        page = 1
        # count <= 0 表示不限制数量，取全部（B站上限 ~1000）
        unlimited = count <= 0
        target = count if not unlimited else 1000

        order_map = {
            "pubdate": OrderVideo.PUBDATE,
            "click": OrderVideo.CLICK,
            "dm": OrderVideo.DM,
            "stow": OrderVideo.STOW,
        }
        order = order_map.get(order_type, OrderVideo.PUBDATE)

        # 时间范围处理：只有一端设置时用占位日期
        ts, te = time_start, time_end
        if ts and not te:
            te = "2027-01-01"
        elif te and not ts:
            ts = "2000-01-01"

        while len(results) < target and page <= 25:
            self._random_delay()
            try:
                kwargs = dict(
                    keyword=keyword, search_type=search.SearchObjectType.VIDEO,
                    order_type=order, page=page, page_size=42 if unlimited else min(count * 2, 42),
                )
                if ts:
                    kwargs["time_start"] = ts
                    kwargs["time_end"] = te
                data = self._run(search.search_by_type(**kwargs))
            except Exception:
                logger.exception("搜索失败: %s (page=%d)", keyword, page)
                break

            items = data.get("result") or []
            if not items:
                break

            for item in items:
                dur = self._parse_duration(item.get("duration", "0:00"))
                if dur > self.config.max_duration:
                    continue
                if self.config.min_duration > 0 and dur < self.config.min_duration:
                    continue
                title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
                item["title"] = title
                results.append(item)
                if not unlimited and len(results) >= count:
                    break
            if not unlimited and len(results) >= count:
                break
            page += 1

        logger.info("关键词 '%s' 搜索完成，获取 %d 条结果 (order=%s)", keyword, len(results), order_type)
        return results if unlimited else results[:count]

    def get_video_info(self, bvid: str) -> dict:
        v = Video(bvid=bvid, credential=self._credential)
        return self._run(v.get_info())

    def get_download_url(self, bvid: str, cid: int) -> tuple[str, str]:
        v = Video(bvid=bvid, credential=self._credential)
        data = self._run(v.get_download_url(cid=cid))

        # bilibili-api-python 可能返回 APP 格式（无水印）或 Web 格式
        # APP: {"dash": ..., "durl": ..., "from": "local"}
        # Web: {"data": {"dash": ..., "durl": ...}}
        vd = data if "dash" in data or "durl" in data else data.get("data", {})
        is_app = data.get("from") == "local"
        if is_app:
            logger.info("使用 APP API 无水印流 (from=local)")

        # 策略 1: durl 合并流
        durl = vd.get("durl")
        if durl and durl[0].get("url"):
            return durl[0]["url"], "mp4"

        # 策略 2: DASH 视频流
        dash = vd.get("dash")
        dash_videos = (dash or {}).get("video") or []
        if dash_videos:
            return dash_videos[0]["base_url"], "m4s"

        # 策略 3: 降级画质
        accept = vd.get("accept_quality") or []
        for qn in accept:
            if qn >= self.config.video_quality:
                continue
            logger.info("降级画质 qn=%d", qn)
            data2 = self._run(v.get_download_url(cid=cid))
            vd2 = data2 if "dash" in data2 or "durl" in data2 else data2.get("data", {})
            durl2 = vd2.get("durl")
            if durl2 and durl2[0].get("url"):
                return durl2[0]["url"], "mp4"

        # 策略 4: 免登录回退
        if self._guest_mode:
            logger.info("免登录回退：尝试 fnval=1 直接获取 MP4...")
            result = self._guest_download_url(bvid, cid)
            if result:
                return result

        raise RuntimeError(f"无法获取下载地址: {vd}")

    # --- WBI 签名（免登录回退用） ---

    def _fetch_wbi_keys(self) -> tuple[str, str]:
        if self._wbi_keys:
            return self._wbi_keys
        resp = self._session.get(self.NAV_URL, headers=self._headers(), timeout=15)
        resp.raise_for_status()
        nav = resp.json()
        wbi = nav.get("data", {}).get("wbi_img", {})
        img_key = wbi["img_url"].rsplit("/", 1)[-1].split(".")[0]
        sub_key = wbi["sub_url"].rsplit("/", 1)[-1].split(".")[0]
        self._wbi_keys = (img_key, sub_key)
        return self._wbi_keys

    def _sign_params(self, params: dict) -> dict:
        img_key, sub_key = self._fetch_wbi_keys()
        combined = img_key + sub_key
        mixin = "".join(combined[i] for i in self._MIXIN_TABLE)[:32]
        params["wts"] = int(time.time())
        ordered = "&".join(f"{k}={params[k]}" for k in sorted(params))
        params["w_rid"] = hashlib.md5((ordered + mixin).encode()).hexdigest()
        return params

    def _guest_download_url(self, bvid: str, cid: int) -> Optional[tuple[str, str]]:
        """免登录模式用 fnval=1 直接请求 MP4 流"""
        self._random_delay()
        params = self._sign_params({
            "bvid": bvid,
            "cid": cid,
            "qn": str(self.config.video_quality),
            "fnval": "1",
            "fnver": "0",
            "fourk": "0",
        })
        try:
            resp = self._session.get(
                self.PLAYURL_URL, params=params,
                headers=self._headers(), timeout=15,
            )
            resp.raise_for_status()
            vd = resp.json().get("data", {})
            durl = vd.get("durl")
            if durl and durl[0].get("url"):
                logger.info("免登录回退成功，获得 MP4 流")
                return durl[0]["url"], "mp4"
        except Exception:
            logger.exception("免登录回退请求失败")
        return None

    def download_video(self, url: str, filepath: str) -> str:
        path = Path(filepath).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)

        total = 0
        try:
            head = self._session.head(url, headers=self._headers(), timeout=15)
            total = int(head.headers.get("content-length", 0))
        except Exception:
            pass

        self._random_delay()
        resp = self._session.get(url, headers=self._headers(), stream=True, timeout=120)
        resp.raise_for_status()

        downloaded = 0
        with open(path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                f.write(chunk)
                downloaded += len(chunk)

        if total and downloaded < total * 0.95:
            logger.warning("下载可能不完整: %d / %d bytes", downloaded, total)

        logger.info("下载完成: %s (%.1f MB)", path.name, downloaded / 1024 / 1024)
        return str(path)

    @staticmethod
    def _parse_duration(raw: str) -> int:
        parts = raw.strip().split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        return 0


# ============================================================
# 主流程
# ============================================================

def crawl_videos(
    keywords: list[str],
    config: Optional[CrawlerConfig] = None,
    on_video_downloaded: Optional[Callable[[VideoResult], None]] = None,
    on_text_analyzed: Optional[Callable[[dict, object], bool]] = None,
) -> list[VideoResult]:
    """
    根据关键词列表搜索并下载 B站视频。

    Args:
        keywords: 搜索关键词列表
        config: 爬虫配置
        on_video_downloaded: 每个视频下载完成后的回调
        on_text_analyzed: 文本分析回调，签名为 fn(item_dict, build_info) -> bool
                          返回 False 则跳过该视频（不下载）

    Returns:
        VideoResult 列表
    """
    if config is None:
        config = CrawlerConfig()

    client = BilibiliClient(config)
    tracker = ProcessTracker(config.track_file)
    results: list[VideoResult] = []

    for keyword in keywords:
        logger.info("===== 开始处理关键词: %s =====", keyword)

        try:
            items = client.search(keyword, config.videos_per_keyword,
                                  config.order_type, config.time_start, config.time_end)
        except Exception:
            logger.exception("搜索失败: %s", keyword)
            continue

        for item in items:
            bvid = item.get("bvid", "")
            title: str = item.get("title", "")
            if tracker.is_processed(bvid):
                logger.info("跳过已处理: [%s] %s", bvid, title[:40])
                continue

            # 文本预分析（在下载前）
            if on_text_analyzed:
                try:
                    from text_analyzer import analyze_text, should_download
                    build_info = analyze_text(
                        title,
                        description=item.get("description", ""),
                        tags=(item.get("tag") or "").split(",") if item.get("tag") else [],
                    )
                    # 预筛选
                    ok, reason = should_download(
                        title,
                        description=item.get("description", ""),
                        tags=(item.get("tag") or "").split(",") if item.get("tag") else [],
                    )
                    if not ok:
                        logger.info("文本预筛跳过: [%s] %s — %s", bvid, title[:40], reason)
                        continue
                    # 用户回调决定是否下载
                    if not on_text_analyzed(item, build_info):
                        logger.info("用户回调跳过: [%s] %s", bvid, title[:40])
                        continue
                except ImportError:
                    pass  # text_analyzer 模块不可用时跳过分析
                except Exception:
                    logger.exception("文本分析异常: [%s]", bvid)

            try:
                info = client.get_video_info(bvid)
                cid = info.get("cid") or (info.get("pages") or [{}])[0].get("cid")
                if not cid:
                    logger.warning("无 cid，跳过: [%s]", bvid)
                    continue

                url, ext = client.get_download_url(bvid, cid)
                safe = "".join(c for c in title[:40] if c.isprintable() and c not in r'<>:"|?*')
                safe = safe.replace("/", "_").replace("\\", "_")
                filepath = str(Path(config.output_dir) / f"{bvid}-{safe}.{ext}")

                client.download_video(url, filepath)
                result = VideoResult(
                    bvid=bvid, title=title,
                    description=item.get("description", ""),
                    author=item.get("author", ""),
                    tags=(item.get("tag") or "").split(",") if item.get("tag") else [],
                    duration=client._parse_duration(item.get("duration", "0:00")),
                    cover_url=item.get("pic", ""),
                    video_path=filepath, keyword=keyword,
                    downloaded_at=datetime.now(timezone.utc).isoformat(),
                )

                results.append(result)
                tracker.mark_processed(result)
                logger.info("完成: [%s] %s", bvid, title[:40])

                if on_video_downloaded:
                    try:
                        on_video_downloaded(result)
                    except Exception:
                        logger.exception("回调异常: [%s]", bvid)

            except Exception:
                logger.exception("处理失败: [%s] %s", bvid, title[:40])

    logger.info("===== 全部完成，共下载 %d 个视频 =====", len(results))
    return results


# ============================================================
# CLI 示例
# ============================================================

def _make_sample_callback():
    def _cb(result: VideoResult):
        logger.info("  → 待分析: [%s] %s (%ds, %s)",
                     result.bvid, result.title[:30], result.duration, result.video_path)
    return _cb


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")

    results = crawl_videos(
        keywords=["幽境危战"],
        config=CrawlerConfig(videos_per_keyword=3, video_quality=32, order_type="pubdate"),
        on_video_downloaded=_make_sample_callback(),
    )

    print("\n下载结果汇总:")
    for r in results:
        print(f"  {r.bvid}  {r.title[:40]}  →  {r.video_path}")
