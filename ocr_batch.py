#!/usr/bin/env python3
"""
批量 OCR 处理：遍历 ./frames/ 下的所有视频，识别角色面板。

用法:
    python ocr_batch.py                  # 全部视频
    python ocr_batch.py --bvid BVxxx      # 单个视频
    python ocr_batch.py --limit 3         # 只处理前 N 个
    python ocr_batch.py --max-frames 20   # 每个视频最多扫 N 帧（调试用）
"""

import argparse
import json
import logging
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from frame_ocr import analyze_video_frames

logger = logging.getLogger("ocr_batch")


def main():
    parser = argparse.ArgumentParser(description="批量 OCR 角色面板")
    parser.add_argument("--bvid", type=str, default="")
    parser.add_argument("--limit", type=int, default=0, help="最多处理视频数 (0=全部)")
    parser.add_argument("--max-frames", type=int, default=0, help="每视频最多扫帧数 (0=全部)")
    parser.add_argument("--frames-dir", type=str, default="./frames")
    parser.add_argument("--output-dir", type=str, default="./output")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 获取视频列表
    if args.bvid:
        bvids = [args.bvid]
    else:
        frames_root = Path(args.frames_dir)
        bvids = sorted(d.name for d in frames_root.iterdir() if d.is_dir())

    if args.limit > 0:
        bvids = bvids[:args.limit]

    total = len(bvids)
    ok_count = 0
    fail_count = 0

    for i, bvid in enumerate(bvids):
        print(f"\n[{i + 1}/{total}] {bvid}")
        print("-" * 50)

        result = analyze_video_frames(bvid, args.frames_dir, args.max_frames)

        # 保存结果
        out_path = out_dir / f"{bvid}.json"
        out_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        if result["valid"]:
            print(f"  ✓ {len(result['characters'])} 个角色")
            for c in result["characters"]:
                weapon_str = c.get('weapon') or '?'
                print(f"    {c['name']} — {weapon_str}")
            ok_count += 1
        else:
            print(f"  ✗ {result.get('errors', ['no character detected'])[0]}")
            fail_count += 1

    print(f"\n{'=' * 50}")
    print(f"完成: {ok_count} 有效 / {fail_count} 无效 / {total} 总计")
    print(f"输出目录: {out_dir.resolve()}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    main()
