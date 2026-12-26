"""只为后台验收准备可信的本地附件，不开放客户端文件路径。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import math
from pathlib import Path
from tempfile import TemporaryDirectory


@dataclass(frozen=True)
class ReviewAttachment:
    """由委托管理器核验作品后创建，不能由消息 JSON 构造。"""

    path: Path = field(repr=False)


def _capture_video_frames(video: Path, directory: Path) -> list[tuple[float, Path]]:
    import cv2

    capture = cv2.VideoCapture()
    try:
        if not capture.open(str(video)):
            return []
        count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        fps = capture.get(cv2.CAP_PROP_FPS)
        if not (math.isfinite(count) and math.isfinite(fps)) or count < 1 or fps <= 0:
            return []
        frames = []
        for index in dict.fromkeys(round((int(count) - 1) * fraction) for fraction in (0.1, 0.5, 0.9)):
            if index and not capture.set(cv2.CAP_PROP_POS_FRAMES, index):
                continue
            ok, frame = capture.read()
            if not ok or frame is None or not frame.size:
                continue
            height, width = frame.shape[:2]
            scale = min(1, 640 / max(width, height))
            if scale < 1:
                frame = cv2.resize(
                    frame, (max(1, round(width * scale)), max(1, round(height * scale))),
                    interpolation=cv2.INTER_AREA,
                )
            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 86])
            if ok:
                image = directory / f"frame-{index}.jpg"
                image.write_bytes(encoded.tobytes())
                frames.append((index / fps, image))
        return frames
    except (cv2.error, OSError):
        return []
    finally:
        capture.release()


@asynccontextmanager
async def work_review_material(kind: str, path: Path | None, workspace: Path, *, audio: bool, vision: bool):
    """返回（验收说明，本地附件）。抽出的帧仅在本次模型调用期间存活。"""
    if path and kind == "flow_music" and audio:
        yield (
            "已附上原音频。以你实际听辨到的内容来验收风格、配器和氛围；"
            "如果没有听到、只听到一部分或听不清，请如实注明，不凭执行摘要冒充听感。\n",
            [ReviewAttachment(path)],
        )
        return
    if path and kind == "flow_video" and vision:
        with TemporaryDirectory(prefix="review-frames-", dir=workspace) as tmp:
            # 视频解码在后台工作线程中，不占用聊天事件循环。
            try:
                frames = await asyncio.to_thread(_capture_video_frames, path, Path(tmp))
            except ImportError:
                frames = []
            if frames:
                timestamps = "、".join(f"约 {seconds:.1f} 秒" for seconds, _ in frames)
                yield (
                    f"已按时间顺序附上 {len(frames)} 张从原片实际抽取的画面（{timestamps}）。"
                    "只验收你看见的画面、构图和氛围，不据此声称看过连续镜头或听到音轨。"
                    "若画面没有成功送达，请按文本验收。\n",
                    [ReviewAttachment(image) for _, image in frames],
                )
                return
    yield "", []
