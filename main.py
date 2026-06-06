#!/usr/bin/env python3
"""
全流程入口：搜索 → 文本筛选 → 下载 → OCR 分析 → JSON 输出

使用方式:
    python main.py                          # 默认关键词"幽境危战"
    python main.py --keywords 幽境危战 深渊  # 多个关键词
    python main.py --count 5                 # 每个关键词下载5个
    python main.py --quality 80              # 1080p(需SESSDATA)
"""

import argparse
import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bilibili_crawler import CrawlerConfig, BilibiliClient
from text_analyzer import analyze_text, should_download
from frame_ocr import process_video


def main():
    parser = argparse.ArgumentParser(description="B站原神竞速视频获取+面板OCR")
    parser.add_argument("--keywords", nargs="+", default=["幽境危战"])
    parser.add_argument("--count", type=int, default=0, help="每个关键词下载数量(0=不限)")
    parser.add_argument("--quality", type=int, default=80, help="画质(80=1080p, 32=480p)")
    parser.add_argument("--max-duration", type=int, default=180, help="最大视频时长(秒)")
    parser.add_argument("--tail-seconds", type=float, default=45, help="面板搜索范围(秒)")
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
    client = BilibiliClient(config)

    for keyword in args.keywords:
        print(f"\n===== 关键词: {keyword} =====")
        try:
            items = client.search(keyword, args.count, "pubdate", args.time_start, args.time_end)
        except Exception as e:
            print(f"搜索失败: {e}")
            continue

        print(f"搜索到 {len(items)} 条")

        # 文本筛选
        passed = []
        for item in items:
            title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
            desc = item.get("description", "")
            tags = (item.get("tag") or "").split(",") if item.get("tag") else []
            bi = analyze_text(title, desc, tags)
            ok, reason = should_download(title, desc, tags)
            if ok:
                passed.append(item)
                print(f"  ✓ [{item['bvid']}] {title[:50]}")
            else:
                print(f"  ✗ [{item['bvid']}] {reason}")

        if not passed:
            print("无视频通过筛选")
            continue

        print(f"\n通过 {len(passed)} 个，开始下载...")

        # 下载 + OCR
        for item in passed:
            bvid = item.get("bvid", "")
            title = item.get("title", "")
            try:
                info = client.get_video_info(bvid)
                cid = info.get("cid") or (info.get("pages") or [{}])[0].get("cid")
                url, ext = client.get_download_url(bvid, cid)
                filepath = f"{args.output_dir}/{bvid}.{ext}"
                client.download_video(url, filepath)
                print(f"  ✓ [{bvid}] 下载完成")

                process_video(filepath, bvid, tail_seconds=args.tail_seconds)

                # 帧只保留最近5个视频
                import glob as _glob, shutil as _shutil
                frame_dirs = sorted(_glob.glob("./frames/*"), key=lambda d: d)
                for old_dir in frame_dirs[:-5]:
                    _shutil.rmtree(old_dir, ignore_errors=True)

            except Exception as e:
                print(f"  ✗ [{bvid}] {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
