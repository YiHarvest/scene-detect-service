"""手机录屏的界面切换识别：撤销 App 内操作导致的误切。

背景
----
AdaptiveDetector 比较的是「当前帧变化量 / 前后窗口平均变化量」。手机录屏的典型
画面是长时间静止、随后一帧之内大半个屏幕被替换（底部抽屉切换、弹窗、列表加载
完成）。这种比值极高，会被判为镜头切换，把一段连续操作切成多个分镜。

思路
----
手机录屏的状态栏（时间、信号、电量）由系统绘制：

1. 整段视频里状态栏条带几乎逐像素不变，而且是「平整底色 + 少量文字图标」；
2. App 内的界面切换不会改变状态栏，最多被半透明遮罩整体压暗；
3. 真正的切换（换镜头、切到实拍素材）会让状态栏消失或整体改变。

因此先判定整段视频是否为手机录屏，再逐个检查候选切点：状态栏前后一致就撤销
这一刀。非录屏视频完全不受影响。

阈值来源
--------
阈值由线上 201 个多分镜视频、641 个切点的离线评估确定（14 个人工标注的手机录屏，
其余为实拍、上下黑边竖屏、网页录屏、混剪等）：录屏识别 14/14 命中、0 误判；
录屏内 28 个切点全部为 App 内操作并被合并，其余 613 个切点无一被合并。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# 分析时把帧缩放到的宽度（像素）。360 宽下仍能看清状态栏文字。
ANALYSIS_WIDTH = 360
# 状态栏条带：画面顶部 5%（至少 4 行像素）。
STATUS_BAR_RATIO = 0.05
# 判定录屏时在全片均匀采样的帧数。
PROFILE_SAMPLES = 24
# 比较切点前后画面时，各向前/向后偏移的秒数（跳过切换动画本身）。
CUT_PROBE_OFFSET_SECONDS = 0.2

# —— 整段视频是否为手机录屏 ——
# 竖屏：高 > 宽 × 1.4。
MIN_PORTRAIT_RATIO = 1.4
# 相邻采样帧状态栏的相关系数 ≥ 0.95 视为「未变」，这样的相邻对至少占 70%。
PROFILE_STABLE_NCC = 0.95
MIN_STABLE_SHARE = 0.7
# 状态栏要有文字图标：灰度标准差中位数 ≥ 25、强水平梯度像素占比中位数 ≥ 2%。
# 用于排除上下黑边（纯色，标准差≈0）的竖屏视频——黑边同样「不变」。
MIN_STATUS_BAR_TEXTURE = 25.0
MIN_STATUS_BAR_EDGE_SHARE = 0.02
EDGE_GRADIENT = 40
# 状态栏底色平整：落在主灰度 ±10 内的像素占比中位数在 [0.5, 0.97]。
# 下限排除树叶、天花板等自然纹理（实拍约 0.3），上限排除纯色条带。
FLAT_TOLERANCE = 10
MIN_FLAT_SHARE = 0.5
MAX_FLAT_SHARE = 0.97

# —— 单个切点是否为 App 内界面切换 ——
# 前后两帧状态栏的平均灰度差 < 8，或相关系数 ≥ 0.8（容忍半透明遮罩整体压暗）。
MAX_CUT_STATUS_BAR_DIFF = 8.0
MIN_CUT_STATUS_BAR_NCC = 0.8
# 前后至少一侧能看到清晰状态栏（被遮罩压暗的一侧边缘会变弱）。
MIN_CUT_EDGE_SHARE = 0.02


@dataclass
class RecordingProfile:
    """整段视频的录屏判定结果与依据。"""

    is_recording: bool
    portrait: bool
    stable_share: float
    texture: float
    edge_share: float
    flat_share: float


@dataclass
class CutDecision:
    """单个切点的判定结果与依据。"""

    cut_seconds: float
    merge: bool
    status_bar_diff: float | None = None
    status_bar_ncc: float | None = None
    edge_before: float | None = None
    edge_after: float | None = None
    reason: str = ""


@dataclass
class ScreenRecordingAnalysis:
    """一次分析的完整结果。"""

    profile: RecordingProfile | None
    decisions: list[CutDecision] = field(default_factory=list)

    @property
    def merge_count(self) -> int:
        return sum(1 for decision in self.decisions if decision.merge)


# ---------------------------------------------------------------------------
# 纯函数：只依赖灰度 numpy 数组，便于单元测试
# ---------------------------------------------------------------------------


def to_analysis_gray(frame: np.ndarray) -> np.ndarray:
    """把 BGR 帧缩放到分析宽度并转为 float32 灰度。"""
    height, width = frame.shape[:2]
    scaled_height = max(round(height * ANALYSIS_WIDTH / width), 1)
    resized = cv2.resize(
        frame, (ANALYSIS_WIDTH, scaled_height), interpolation=cv2.INTER_AREA
    )
    if resized.ndim == 3:
        resized = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
    return resized.astype(np.float32)


def status_bar(gray: np.ndarray) -> np.ndarray:
    """截取顶部状态栏条带。"""
    rows = max(int(gray.shape[0] * STATUS_BAR_RATIO), 4)
    return gray[:rows]


def ncc(first: np.ndarray, second: np.ndarray) -> float:
    """归一化互相关：对整体亮度/对比度变化（如遮罩压暗）不敏感。"""
    a = first - first.mean()
    b = second - second.mean()
    denominator = float(np.sqrt((a * a).sum() * (b * b).sum()))
    if denominator < 1e-6:
        # 至少一侧是纯色：只有两侧几乎相同才算一致。
        return 1.0 if float(np.abs(first - second).mean()) < 1.0 else 0.0
    return float((a * b).sum() / denominator)


def texture(strip: np.ndarray) -> float:
    """条带灰度标准差。"""
    return float(strip.std())


def edge_share(strip: np.ndarray) -> float:
    """强水平梯度像素占比，近似「有多少文字/图标笔画」。"""
    gradient = np.abs(np.diff(strip, axis=1))
    return float((gradient > EDGE_GRADIENT).mean())


def flat_share(strip: np.ndarray) -> float:
    """落在主灰度 ±FLAT_TOLERANCE 内的像素占比。"""
    values = np.clip(strip, 0, 255).astype(np.int32).ravel()
    histogram = np.bincount(values, minlength=256)
    mode = int(histogram.argmax())
    low, high = max(mode - FLAT_TOLERANCE, 0), mode + FLAT_TOLERANCE + 1
    return float(histogram[low:high].sum() / values.size)


def build_profile(
    samples: list[np.ndarray], width: int, height: int
) -> RecordingProfile:
    """根据全片采样帧（分析灰度）判定是否为手机录屏。"""
    portrait = height > width * MIN_PORTRAIT_RATIO
    strips = [status_bar(sample) for sample in samples]
    if len(strips) < 2:
        return RecordingProfile(False, portrait, 0.0, 0.0, 0.0, 0.0)

    stable = [
        ncc(strips[i], strips[i + 1]) >= PROFILE_STABLE_NCC
        for i in range(len(strips) - 1)
    ]
    stable_share = float(np.mean(stable))
    median_texture = float(np.median([texture(strip) for strip in strips]))
    median_edges = float(np.median([edge_share(strip) for strip in strips]))
    median_flat = float(np.median([flat_share(strip) for strip in strips]))

    is_recording = (
        portrait
        and stable_share >= MIN_STABLE_SHARE
        and median_texture >= MIN_STATUS_BAR_TEXTURE
        and median_edges >= MIN_STATUS_BAR_EDGE_SHARE
        and MIN_FLAT_SHARE <= median_flat <= MAX_FLAT_SHARE
    )
    return RecordingProfile(
        is_recording=is_recording,
        portrait=portrait,
        stable_share=round(stable_share, 3),
        texture=round(median_texture, 2),
        edge_share=round(median_edges, 4),
        flat_share=round(median_flat, 3),
    )


def judge_cut(cut_seconds: float, before: np.ndarray, after: np.ndarray) -> CutDecision:
    """判定录屏中的一个切点是否只是 App 内界面切换。"""
    bar_before, bar_after = status_bar(before), status_bar(after)
    diff = float(np.abs(bar_before - bar_after).mean())
    correlation = ncc(bar_before, bar_after)
    edges_before, edges_after = edge_share(bar_before), edge_share(bar_after)

    if max(edges_before, edges_after) < MIN_CUT_EDGE_SHARE:
        merge, reason = False, "切点两侧均无清晰状态栏"
    elif diff < MAX_CUT_STATUS_BAR_DIFF or correlation >= MIN_CUT_STATUS_BAR_NCC:
        merge, reason = True, "状态栏前后一致，判定为 App 内界面切换"
    else:
        merge, reason = False, "状态栏前后不一致"

    return CutDecision(
        cut_seconds=round(cut_seconds, 3),
        merge=merge,
        status_bar_diff=round(diff, 2),
        status_bar_ncc=round(correlation, 3),
        edge_before=round(edges_before, 4),
        edge_after=round(edges_after, 4),
        reason=reason,
    )


def merge_scene_list(scene_list: list[Any], decisions: list[CutDecision]) -> list[Any]:
    """按判定结果合并 PySceneDetect 场景列表。

    decisions[i] 对应 scene_list[i] 与 scene_list[i + 1] 之间的切点；
    返回的场景仍是 (start, end) 元组，可直接交给 split_video_ffmpeg。
    """
    if len(scene_list) < 2 or not any(decision.merge for decision in decisions):
        return list(scene_list)

    merged: list[Any] = []
    start, end = scene_list[0][0], scene_list[0][1]
    for index in range(1, len(scene_list)):
        decision = decisions[index - 1] if index - 1 < len(decisions) else None
        if decision is not None and decision.merge:
            end = scene_list[index][1]
            continue
        merged.append((start, end))
        start, end = scene_list[index][0], scene_list[index][1]
    merged.append((start, end))
    return merged


# ---------------------------------------------------------------------------
# 读取视频
# ---------------------------------------------------------------------------


def _read_frame(
    capture: cv2.VideoCapture, seconds: float, fps: float, frame_count: int
):
    index = min(max(round(seconds * fps), 0), max(frame_count - 1, 0))
    capture.set(cv2.CAP_PROP_POS_FRAMES, index)
    ok, frame = capture.read()
    return to_analysis_gray(frame) if ok and frame is not None else None


def analyze_screen_recording(
    video_path: Path, scene_list: list[Any]
) -> ScreenRecordingAnalysis:
    """分析一段视频：是否为手机录屏，以及每个切点是否应撤销。

    非录屏视频只做全片采样，不逐个读取切点帧。
    """
    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        raise RuntimeError(f"OpenCV 无法打开视频：{video_path}")
    try:
        fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        duration = frame_count / fps if fps else 0.0
        if duration <= 0:
            raise RuntimeError("无法获取视频时长")

        samples = []
        for k in range(PROFILE_SAMPLES):
            frame = _read_frame(
                capture, duration * (k + 0.5) / PROFILE_SAMPLES, fps, frame_count
            )
            if frame is not None:
                samples.append(frame)
        profile = build_profile(samples, width, height)

        analysis = ScreenRecordingAnalysis(profile=profile)
        if not profile.is_recording:
            return analysis

        for scene in scene_list[1:]:
            cut_seconds = float(scene[0].seconds)
            before = _read_frame(
                capture, cut_seconds - CUT_PROBE_OFFSET_SECONDS, fps, frame_count
            )
            after = _read_frame(
                capture, cut_seconds + CUT_PROBE_OFFSET_SECONDS, fps, frame_count
            )
            if before is None or after is None:
                analysis.decisions.append(
                    CutDecision(
                        cut_seconds=round(cut_seconds, 3),
                        merge=False,
                        reason="切点帧读取失败",
                    )
                )
                continue
            analysis.decisions.append(judge_cut(cut_seconds, before, after))
        return analysis
    finally:
        capture.release()


def apply_screen_recording_merge(
    video_path: Path, scene_list: list[Any], mode: str
) -> list[Any]:
    """场景检测后的后处理入口。

    mode:
        off   —— 不分析，原样返回；
        log   —— 分析并记录「本应合并」的切点，但原样返回（灰度观察用）；
        merge —— 分析并返回合并后的场景列表。

    分析本身出错时只记录告警并原样返回，绝不影响分割主流程。
    """
    if mode == "off" or len(scene_list) < 2:
        return scene_list

    try:
        analysis = analyze_screen_recording(video_path, scene_list)
    except Exception as error:  # noqa: BLE001 - 后处理失败不能拖垮分割
        logger.warning(f"录屏切点分析失败，保留原切分：{error}")
        return scene_list

    profile = analysis.profile
    logger.info(
        "录屏识别：is_recording=%s portrait=%s stable_share=%s texture=%s edge_share=%s flat_share=%s",
        profile.is_recording,
        profile.portrait,
        profile.stable_share,
        profile.texture,
        profile.edge_share,
        profile.flat_share,
    )
    if not profile.is_recording:
        return scene_list

    for decision in analysis.decisions:
        logger.info(
            "录屏切点 %.3fs：%s（diff=%s ncc=%s edge=%s/%s）%s",
            decision.cut_seconds,
            "合并" if decision.merge else "保留",
            decision.status_bar_diff,
            decision.status_bar_ncc,
            decision.edge_before,
            decision.edge_after,
            decision.reason,
        )

    if analysis.merge_count == 0:
        return scene_list
    if mode != "merge":
        logger.info(
            f"录屏中有 {analysis.merge_count} 个切点判定为界面切换（log 模式，仅记录未合并）"
        )
        return scene_list

    merged = merge_scene_list(scene_list, analysis.decisions)
    logger.info(f"录屏界面切换合并：{len(scene_list)} 个场景 → {len(merged)} 个")
    return merged
