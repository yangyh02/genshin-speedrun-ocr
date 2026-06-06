#!/usr/bin/env python3
"""
视频获取流水线：搜索 → 文本分析 → 下载 → 末尾帧提取

使用方式: python pipeline.py
"""

import argparse
import random
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bilibili_crawler import CrawlerConfig, VideoResult
from frame_extractor import extract_frames_tail, extract_frames_scene
from text_analyzer import analyze_text, BuildInfo, should_download

# 收集结果
_search_results: list[dict] = []
_filter_results: list[dict] = []
_download_results: list[VideoResult] = []


def on_text_analyzed(item: dict, build_info: BuildInfo) -> bool:
    title = item.get("title", "")

    ok, reason = should_download(
        title,
        description=item.get("description", ""),
        tags=(item.get("tag") or "").split(",") if item.get("tag") else [],
    )

    _filter_results.append({
        "bvid": item.get("bvid", ""),
        "title": title,
        "duration": item.get("duration", ""),
        "passed": ok,
        "reason": reason,
        "speedrun_time": build_info.speedrun_time_raw,
        "characters": ", ".join(build_info.characters[:4]) if build_info else "",
        "constellation": str(build_info.constellation) if build_info and build_info.constellation else "",
    })

    return ok


def on_download(result: VideoResult):
    _download_results.append(result)


def main():
    parser = argparse.ArgumentParser(description="B站视频获取流水线")
    parser.add_argument("--keywords", nargs="+", default=["幽境危战"])
    parser.add_argument("--count", type=int, default=0,
                        help="每个关键词下载数量 (0=不限)")
    parser.add_argument("--quality", type=int, default=32)
    parser.add_argument("--max-duration", type=int, default=180)
    parser.add_argument("--tail-seconds", type=float, default=60.0)
    parser.add_argument("--time-start", type=str, default="2026-05-24")
    parser.add_argument("--time-end", type=str, default="")
    parser.add_argument("--output-dir", type=str, default="./videos")
    args = parser.parse_args()

    config = CrawlerConfig(
        videos_per_keyword=args.count,
        video_quality=args.quality,
        max_duration=args.max_duration,
        order_type="pubdate",
        time_start=args.time_start,
        time_end=args.time_end,
        output_dir=args.output_dir,
    )

    # ====== 搜索+筛选+下载 ======
    from bilibili_crawler import BilibiliClient
    client = BilibiliClient(config)

    print(f"\n{'='*70}")
    print(f"关键词: {args.keywords}  |  时间: {args.time_start} ~ {'不限' if not args.time_end else args.time_end}")
    print(f"{'='*70}")

    for keyword in args.keywords:
        try:
            items = client.search(keyword, args.count, "pubdate", args.time_start, args.time_end)
        except Exception as e:
            print(f"搜索失败: {e}")
            return

        print(f"\n📋 搜索到 {len(items)} 条结果:\n")
        for i, item in enumerate(items):
            title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
            print(f"  {i+1}. [{item['bvid']}] {title[:65]}")
            print(f"     时长: {item.get('duration','?')}  |  UP: {item.get('author','?')}")

        # ====== 第一步：全部筛选 ======
        passed_items = []
        for item in items:
            title = item.get("title", "")
            bvid = item.get("bvid", "")
            desc = item.get("description", "")
            tags = (item.get("tag", "") or "").split(",") if item.get("tag") else []

            bi = analyze_text(title, desc, tags)
            ok, reason = should_download(title, desc, tags)

            _filter_results.append({
                "bvid": bvid, "title": title, "duration": item.get("duration", ""),
                "passed": ok, "reason": reason,
                "speedrun_time": bi.speedrun_time_raw,
                "characters": ", ".join(bi.characters[:4]) if bi else "",
            })

            if ok:
                passed_items.append(item)

        # 筛选结果
        print(f"\n{'='*70}")
        print("筛选结果:")
        print(f"{'='*70}\n")
        passed = [f for f in _filter_results if f["passed"]]
        skipped = [f for f in _filter_results if not f["passed"]]
        for i, f in enumerate(passed):
            detail = ""
            if f["speedrun_time"]:
                detail = f"竞速: {f['speedrun_time']}"
            if f["characters"]:
                detail += f"  |  角色: {f['characters']}"
            print(f"  ✓ {i+1}. [{f['bvid']}] {f['title'][:55]}")
            if detail:
                print(f"     {detail}")
        for i, f in enumerate(skipped):
            print(f"  ✗ [{f['bvid']}] {f['title'][:50]}")
            print(f"     {f['reason']}")
        print(f"\n  合计: {len(passed)} 通过 / {len(skipped)} 跳过\n")

        # ====== 第二步：下载（失败进队列，集中重试）======
        from datetime import datetime, timezone

        pending = list(passed_items)   # 待处理队列
        failed = []                     # 本轮失败的
        success = 0
        max_rounds = 3

        for round_num in range(1, max_rounds + 1):
            if not pending:
                break

            label = "下载" if round_num == 1 else f"重试第{round_num}轮"
            print(f"\n  --- {label} ({len(pending)} 个) ---")

            for item in pending:
                title = item.get("title", "")
                bvid = item.get("bvid", "")

                # 重试时加随机延时
                if round_num > 1:
                    wait = random.uniform(8, 45)
                    time.sleep(wait)

                try:
                    info = client.get_video_info(bvid)
                    cid = info.get("cid") or (info.get("pages") or [{}])[0].get("cid")
                    if not cid:
                        print(f"  ✗ [{bvid}] 无cid")
                        continue

                    url, ext = client.get_download_url(bvid, cid)
                    safe = "".join(c for c in title[:40] if c.isprintable() and c not in r'<>:"|?*')
                    safe = safe.replace("/", "_").replace("\\", "_")
                    filepath = str(Path(args.output_dir) / f"{bvid}-{safe}.{ext}")

                    client.download_video(url, filepath)

                    # 帧提取
                    dur = client._parse_duration(item.get("duration", "0:00"))
                    try:
                        tail_frames = extract_frames_tail(filepath, tail_seconds=args.tail_seconds, fps=2.0,
                                                           output_dir=f"./frames/{bvid}/tail")
                        scene_frames = extract_frames_scene(filepath, threshold=25.0,
                                                             output_dir=f"./frames/{bvid}/scene")
                        cutoff = max(0, dur - args.tail_seconds)
                        tail_scenes = [f for f in scene_frames if f.timestamp >= cutoff]
                        print(f"  ✓ [{bvid}] ({len(tail_frames)}帧/{len(tail_scenes)}场景)")
                    except Exception as fe:
                        print(f"  ✓ [{bvid}] 下载OK，帧提取失败: {fe}")

                    result = VideoResult(
                        bvid=bvid, title=title,
                        description=item.get("description", ""),
                        author=item.get("author", ""),
                        tags=(item.get("tag") or "").split(",") if item.get("tag") else [],
                        duration=dur, cover_url=item.get("pic", ""),
                        video_path=filepath, keyword=keyword,
                        downloaded_at=datetime.now(timezone.utc).isoformat(),
                    )
                    _download_results.append(result)
                    success += 1

                except Exception as e:
                    print(f"  ✗ [{bvid}] {type(e).__name__}")
                    failed.append(item)

            # 本轮结束：失败项进入下一轮
            if round_num < max_rounds and failed:
                delay = random.uniform(15, 60)
                print(f"\n  ⏳ 本轮到 {len(failed)} 个失败，{delay:.0f}s 后开始重试...")
                time.sleep(delay)
            pending = failed
            failed = []

        if failed:
            print(f"\n  ✗ {len(failed)} 个最终失败，已放弃")
            for item in failed:
                print(f"     [{item.get('bvid','')}] {item.get('title','')[:50]}")

    # ====== 筛选结果 ======
    if _filter_results:
        print(f"\n{'='*70}")
        print("筛选结果:")
        print(f"{'='*70}\n")
        for i, f in enumerate(_filter_results):
            symbol = "✓" if f["passed"] else "✗"
            print(f"  [{symbol}] {i+1}. [{f['bvid']}] {f['title'][:55]}")
            if f["speedrun_time"]:
                print(f"      竞速: {f['speedrun_time']}", end="")
                if f["characters"]:
                    print(f"  |  角色: {f['characters']}", end="")
                if f.get("constellation") and f["constellation"] != "{}":
                    print(f"  |  命座: {f['constellation']}", end="")
                print()
            if not f["passed"]:
                print(f"      原因: {f['reason']}")

    # ====== 下载结果 ======
    if _download_results:
        print(f"\n{'='*70}")
        print(f"下载完成 ({len(_download_results)} 个):")
        print(f"{'='*70}\n")
        for r in _download_results:
            print(f"  [{r.bvid}] {r.title[:55]}")
            print(f"  文件: {r.video_path}")

            # 帧提取
            try:
                tail_frames = extract_frames_tail(r.video_path, tail_seconds=args.tail_seconds, fps=2.0,
                                                   output_dir=f"./frames/{r.bvid}/tail")
                scene_frames = extract_frames_scene(r.video_path, threshold=25.0,
                                                     output_dir=f"./frames/{r.bvid}/scene")
                cutoff = max(0, r.duration - args.tail_seconds)
                tail_scenes = [f for f in scene_frames if f.timestamp >= cutoff]
                print(f"  帧: 末尾 {len(tail_frames)} 张, 场景 {len(tail_scenes)} 个\n")
            except Exception as e:
                print(f"  帧提取失败: {e}\n")
    else:
        print(f"\n{'='*70}")
        print("无视频通过筛选，未下载任何内容。")
        print(f"{'='*70}\n")


if __name__ == "__main__":
    main()
