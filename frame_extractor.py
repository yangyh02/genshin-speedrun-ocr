#!/usr/bin/env python3
"""
视频关键帧提取模块

三种策略:
  1. 末尾提取 (extract_frames_tail)         — 提取视频末尾 N 秒，适合角色面板展示
  2. 场景检测 (extract_frames_scene)        — 基于画面变化，适合切分不同阶段
  3. 自定义起点 (extract_frames_from)        — 从指定时间点 4fps，配合 OCR 面板定位

依赖:
    pip install decord scenedetect opencv-python
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger("frame_extractor")


@dataclass
class FrameResult:
    frame_index: int
    timestamp: float       # 秒
    image_path: str        # 保存的图片路径
    video_path: str        # 来源视频路径
    image: Optional[np.ndarray] = None  # 仅 keep_in_memory=True 时填充


# ============================================================
# 策略 1: 场景变化检测（基于 PySceneDetect）
# ============================================================

def extract_frames_scene(
    video_path: str,
    threshold: float = 27.0,
    output_dir: Optional[str] = None,
    keep_in_memory: bool = False,
    image_format: str = "jpg",
    min_scene_len: int = 15,  # 最短场景帧数，过滤闪屏
) -> list[FrameResult]:
    """
    检测画面内容变化，在每次切换点前后提取关键帧。

    Args:
        video_path: 视频文件路径
        threshold: 场景切换敏感度 (0-100)，越低越敏感。默认 27
        output_dir: 输出目录，默认 ./frames/{视频文件名}/
        keep_in_memory: 是否在 FrameResult.image 中保留 numpy 数组
        image_format: 保存格式
        min_scene_len: 最短视频场景帧数，低于此值的场景合并到前一个

    Returns:
        FrameResult 列表，每个场景切点一张帧
    """
    import decord
    from scenedetect import detect, ContentDetector

    scenes = detect(
        str(video_path),
        ContentDetector(threshold=threshold, min_scene_len=min_scene_len),
        show_progress=False,
    )

    if not scenes:
        logger.warning("未检测到场景切换: %s", video_path)
        return []

    vr = decord.VideoReader(str(video_path))
    video_fps = vr.get_avg_fps()
    out_dir = _resolve_dir(video_path, output_dir)

    # 每个场景取中间帧
    mid_indices = []
    for scene in scenes:
        start_frame = scene[0].get_frames()
        end_frame = scene[1].get_frames()
        mid = (start_frame + end_frame) // 2
        if mid < len(vr):
            mid_indices.append(mid)

    if not mid_indices:
        return []

    frames = vr.get_batch(mid_indices).asnumpy()

    results = []
    for i, (idx, frame) in enumerate(zip(mid_indices, frames)):
        ts = idx / video_fps
        img_path = str(out_dir / f"scene_{i:04d}_{ts:.1f}s.{image_format}")
        _save_frame(frame, img_path)

        results.append(FrameResult(
            frame_index=int(idx), timestamp=round(ts, 3),
            image_path=img_path, video_path=str(video_path),
            image=frame.copy() if keep_in_memory else None,
        ))

    logger.info("场景检测: %s → %d 场景 → %d 帧 (threshold=%.0f)",
                 Path(video_path).name, len(scenes), len(results), threshold)
    return results


# ============================================================
# 策略 3: 末尾提取（针对竞速视频角色展示面板）
# ============================================================

def extract_frames_tail(
    video_path: str,
    tail_seconds: float = 60.0,
    fps: float = 2.0,
    output_dir: Optional[str] = None,
    keep_in_memory: bool = False,
    image_format: str = "jpg",
) -> list[FrameResult]:
    """
    提取视频末尾的帧。竞速视频的角色配置面板通常在最后展示。
    如果视频时长不足 tail_seconds，则提取全部帧。

    Args:
        video_path: 视频文件路径
        tail_seconds: 从末尾往前多少秒开始提取，默认 60
                      如果视频时长 < tail_seconds，则提取全部
        fps: 每秒采样帧数，默认 2（每秒 2 帧）
        output_dir: 输出目录，默认 ./frames/{视频文件名}/tail/
        keep_in_memory: 是否在 FrameResult.image 中保留 numpy 数组
        image_format: 保存格式

    Returns:
        FrameResult 列表
    """
    import decord

    try:
        vr = decord.VideoReader(str(video_path))
        video_fps = vr.get_avg_fps()
        total_frames = len(vr)
    except Exception:
        logger.warning("decord 打开失败，回退 cv2 末尾提取: %s", video_path)
        return _extract_frames_tail_cv2(video_path, tail_seconds, fps, output_dir, keep_in_memory, image_format)

    duration = total_frames / video_fps

    if duration <= tail_seconds:
        start_sec = 0.0
        logger.info("视频仅 %.0f 秒 (≤%.0fs)，提取全部帧", duration, tail_seconds)
    else:
        start_sec = duration - tail_seconds

    start_frame = int(start_sec * video_fps)
    step = max(1, int(video_fps / fps))
    indices = list(range(start_frame, total_frames, step))

    if not indices:
        logger.warning("视频末尾无帧: %s", video_path)
        return []

    try:
        frames = vr.get_batch(indices).asnumpy()
    except Exception:
        logger.warning("decord 读帧失败，回退 cv2 末尾提取: %s", video_path)
        return _extract_frames_tail_cv2(video_path, tail_seconds, fps, output_dir, keep_in_memory, image_format)

    out_dir = _resolve_dir(video_path, output_dir, suffix="tail")

    results = []
    for i, (idx, frame) in enumerate(zip(indices, frames)):
        ts = idx / video_fps
        img_path = str(out_dir / f"tail_{idx:06d}_{ts:.1f}s.{image_format}")
        _save_frame(frame, img_path)

        results.append(FrameResult(
            frame_index=int(idx), timestamp=round(ts, 3),
            image_path=img_path, video_path=str(video_path),
            image=frame.copy() if keep_in_memory else None,
        ))

    logger.info("末尾提取: %s → [%.0fs-%.0fs] %d 帧 (%.1f fps)",
                 Path(video_path).name, start_sec, duration, len(results), fps)
    return results


# ============================================================
# 自定义起点提取（配合 find_panel_start 使用）
# ============================================================

def extract_frames_from(
    video_path: str,
    start_sec: float,
    end_sec: Optional[float] = None,
    fps: float = 4.0,
    output_dir: Optional[str] = None,
    image_format: str = "jpg",
) -> list[FrameResult]:
    """
    从视频指定时间点开始提取帧，配合 `frame_ocr.find_panel_start` 使用。

    Args:
        video_path: 视频文件路径
        start_sec: 起始时间（秒）
        end_sec: 结束时间（秒），None 表示到视频末尾
        fps: 每秒采样帧数，默认 4（配合 OCR 面板识别）
        output_dir: 输出目录，默认 ./frames/{视频文件名}/tail/
        image_format: 保存格式

    Returns:
        FrameResult 列表
    """
    import subprocess
    from pathlib import Path as _Path

    ffmpeg = str(_Path(__file__).parent / "tools" / "BBDown" / "ffmpeg.exe")
    if not _Path(ffmpeg).exists():
        ffmpeg = "ffmpeg"

    out_dir = _resolve_dir(video_path, output_dir, suffix="tail")

    # 获取视频时长
    import cv2
    cap = cv2.VideoCapture(str(video_path))
    duration = 0
    if cap.isOpened():
        video_fps = cap.get(cv2.CAP_PROP_FPS)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if video_fps > 0:
            duration = total_frames / video_fps
        cap.release()

    if end_sec is None or end_sec > duration:
        end_sec = duration

    dur = end_sec - start_sec
    if dur <= 0:
        logger.warning("无效时间范围: start=%.1f end=%.1f", start_sec, end_sec)
        return []

    # ffmpeg 提取帧（临时目录，后续重命名以添加正确时间戳）
    import tempfile as _tempfile, shutil as _shutil
    tmp_dir = _tempfile.mkdtemp(prefix="extract_")
    try:
        subprocess.run([
            ffmpeg, "-y",
            "-ss", str(start_sec), "-t", str(dur),
            "-i", str(video_path),
            "-vf", f"fps={fps}",
            f"{tmp_dir}/tail_%06d.{image_format}",
        ], capture_output=True)

        results = []
        tmp_frames = sorted(_Path(tmp_dir).glob(f"*.{image_format}"))
        for i, fp in enumerate(tmp_frames):
            ts = start_sec + i / fps  # 第 i 帧的实际时间戳
            new_name = f"tail_{(i+1):06d}_{ts:.1f}s.{image_format}"
            new_path = out_dir / new_name
            _shutil.move(str(fp), str(new_path))
            results.append(FrameResult(
                frame_index=i,
                timestamp=round(ts, 1),
                image_path=str(new_path),
                video_path=str(video_path),
            ))
    finally:
        _shutil.rmtree(tmp_dir, ignore_errors=True)

    logger.info("提取 %d 帧 (%.1fs-%.1fs, %.0ffps) → %s", len(results), start_sec, end_sec, fps, out_dir)
    return results


# ============================================================
# 内部工具
# ============================================================

def _extract_frames_tail_cv2(video_path, tail_seconds, fps, output_dir, keep_in_memory, image_format):
    """cv2 回退：末尾帧提取"""
    import cv2
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        logger.error("cv2 也无法打开: %s", video_path)
        return []

    video_fps = cap.get(cv2.CAP_PROP_FPS)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = total_frames / video_fps

    start_sec = 0.0 if duration <= tail_seconds else duration - tail_seconds
    start_frame = int(start_sec * video_fps)
    step = max(1, int(video_fps / fps))
    out_dir = _resolve_dir(video_path, output_dir, suffix="tail")

    results = []
    for idx in range(start_frame, total_frames, step):
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ret, frame = cap.read()
        if not ret:
            break
        ts = idx / video_fps
        img_path = str(out_dir / f"tail_{idx:06d}_{ts:.1f}s.{image_format}")
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        _save_frame(rgb, img_path)
        results.append(FrameResult(
            frame_index=idx, timestamp=round(ts, 3),
            image_path=img_path, video_path=str(video_path),
            image=rgb.copy() if keep_in_memory else None,
        ))
    cap.release()
    logger.info("cv2 回退末尾: %s → %d 帧", Path(video_path).name, len(results))
    return results


def _resolve_dir(video_path: str, output_dir: Optional[str], suffix: str = "") -> Path:
    if output_dir:
        out = Path(output_dir)
    else:
        stem = Path(video_path).stem
        target = f"{stem}_{suffix}" if suffix else stem
        out = Path("./frames") / target
    out.mkdir(parents=True, exist_ok=True)
    return out


def _save_frame(frame: np.ndarray, path: str):
    import cv2
    # decord 返回 RGB，cv2 需要 BGR
    if frame.shape[-1] == 3:
        frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
    cv2.imwrite(path, frame, [cv2.IMWRITE_JPEG_QUALITY, 90])


