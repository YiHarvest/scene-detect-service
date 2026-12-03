"""手机录屏界面切换合并测试。

用合成画面模拟三类素材：
- 手机录屏：顶部是固定的状态栏（平整底色 + 时间/图标），下方界面会整块替换；
- 上下黑边的竖屏实拍：顶部是纯黑，同样「不变」，但不是状态栏；
- 自然纹理：顶部是逐帧变化的噪声纹理（树叶、天空等）。
"""

import asyncio
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
import pytest
from scenedetect import FrameTimecode

from app.config import Settings
from app.services import screen_recording as sr
from app.services.scene_splitter import split_video_by_scenes

WIDTH, HEIGHT = 360, 800
FPS = 30.0
RNG = np.random.default_rng(7)


def draw_status_bar(frame: np.ndarray, clock: str = "11:45") -> None:
    """在顶部 5% 画一条白底状态栏：左侧时间，右侧信号与电量图标。"""
    bar_height = int(HEIGHT * 0.05)
    frame[:bar_height] = (248, 248, 248)
    cv2.putText(
        frame,
        clock,
        (14, bar_height - 12),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.6,
        (20, 20, 20),
        2,
    )
    for i in range(4):  # 信号格
        cv2.rectangle(
            frame,
            (250 + i * 7, bar_height - 12 - i * 4),
            (254 + i * 7, bar_height - 10),
            (20, 20, 20),
            -1,
        )
    cv2.rectangle(
        frame, (300, bar_height - 26), (335, bar_height - 10), (20, 20, 20), 2
    )  # 电量
    cv2.rectangle(
        frame, (303, bar_height - 23), (325, bar_height - 13), (20, 20, 20), -1
    )


def app_screen(variant: int) -> np.ndarray:
    """一帧手机录屏：固定状态栏 + 不同的 App 界面。"""
    frame = np.full((HEIGHT, WIDTH, 3), 240, np.uint8)
    draw_status_bar(frame)
    if variant == 0:  # 首页 + 小抽屉
        cv2.rectangle(frame, (20, 120), (340, 300), (210, 220, 235), -1)
        cv2.rectangle(frame, (0, 560), (360, 800), (255, 255, 255), -1)
        cv2.rectangle(frame, (30, 700), (330, 760), (230, 120, 30), -1)
    elif variant == 1:  # 大抽屉 + 进度
        cv2.rectangle(frame, (0, 200), (360, 800), (255, 255, 255), -1)
        cv2.circle(frame, (180, 420), 80, (230, 120, 30), 6)
        cv2.rectangle(frame, (40, 600), (320, 615), (230, 120, 30), -1)
    else:  # 结果列表
        cv2.rectangle(frame, (0, 200), (360, 800), (255, 255, 255), -1)
        for row in range(12):
            cv2.putText(
                frame,
                f"item {row}",
                (30, 260 + row * 36),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (40, 40, 40),
                1,
            )
    return frame


def letterboxed_shot(variant: int) -> np.ndarray:
    """上下黑边的竖屏实拍：中间是不同的「镜头」。"""
    frame = np.zeros((HEIGHT, WIDTH, 3), np.uint8)
    colors = [(40, 140, 60), (200, 160, 60), (60, 60, 200)]
    frame[250:550] = colors[variant % 3]
    frame[250:550] = cv2.add(
        frame[250:550], RNG.integers(0, 40, (300, WIDTH, 3), dtype=np.uint8)
    )
    return frame


def natural_shot() -> np.ndarray:
    """顶部是逐帧变化的自然纹理（例如树叶），没有状态栏。"""
    return RNG.integers(0, 255, (HEIGHT, WIDTH, 3), dtype=np.uint8)


def gray(frame: np.ndarray) -> np.ndarray:
    return sr.to_analysis_gray(frame)


class TestRecordingProfile:
    def test_screen_recording_is_detected(self):
        samples = [gray(app_screen(i % 3)) for i in range(24)]
        profile = sr.build_profile(samples, WIDTH, HEIGHT)
        assert profile.is_recording, profile

    def test_letterboxed_portrait_video_is_not_a_recording(self):
        """黑边同样不变，但没有状态栏纹理，不能被当成录屏。"""
        samples = [gray(letterboxed_shot(i)) for i in range(24)]
        profile = sr.build_profile(samples, WIDTH, HEIGHT)
        assert not profile.is_recording
        assert profile.texture < sr.MIN_STATUS_BAR_TEXTURE

    def test_natural_texture_on_top_is_not_a_recording(self):
        samples = [gray(natural_shot()) for _ in range(24)]
        assert not sr.build_profile(samples, WIDTH, HEIGHT).is_recording

    def test_landscape_video_is_not_a_recording(self):
        samples = [gray(app_screen(i % 3)) for i in range(24)]
        assert not sr.build_profile(samples, width=1920, height=1080).is_recording

    def test_too_few_samples(self):
        assert not sr.build_profile([gray(app_screen(0))], WIDTH, HEIGHT).is_recording


class TestCutJudgement:
    def test_in_app_ui_change_is_merged(self):
        decision = sr.judge_cut(1.4, gray(app_screen(0)), gray(app_screen(1)))
        assert decision.merge, decision

    def test_dimmed_modal_overlay_is_merged(self):
        """弹窗的半透明遮罩把整屏（含状态栏）压暗，仍是同一 App 内的操作。"""
        dimmed = (app_screen(2).astype(np.float32) * 0.45).astype(np.uint8)
        decision = sr.judge_cut(7.8, gray(app_screen(2)), gray(dimmed))
        assert decision.merge, decision
        assert decision.status_bar_diff > sr.MAX_CUT_STATUS_BAR_DIFF  # 靠相关系数放行

    def test_switch_to_camera_footage_is_kept(self):
        decision = sr.judge_cut(3.0, gray(app_screen(0)), gray(natural_shot()))
        assert not decision.merge, decision

    def test_no_status_bar_on_either_side_is_kept(self):
        decision = sr.judge_cut(
            3.0, gray(letterboxed_shot(0)), gray(letterboxed_shot(1))
        )
        assert not decision.merge


def timecodes(*bounds: float) -> list[tuple[FrameTimecode, FrameTimecode]]:
    points = [FrameTimecode(round(b * FPS), fps=FPS) for b in bounds]
    return [(points[i], points[i + 1]) for i in range(len(points) - 1)]


class TestMergeSceneList:
    def test_merges_only_flagged_cuts(self):
        scenes = timecodes(0, 1.4, 6.6, 7.8, 9.1)
        decisions = [
            sr.CutDecision(1.4, True),
            sr.CutDecision(6.6, True),
            sr.CutDecision(7.8, False),
        ]
        merged = sr.merge_scene_list(scenes, decisions)
        assert [(a.seconds, b.seconds) for a, b in merged] == [
            pytest.approx((0.0, 7.8)),
            pytest.approx((7.8, 9.1)),
        ]

    def test_no_merge_returns_copy(self):
        scenes = timecodes(0, 1.0, 2.0)
        merged = sr.merge_scene_list(scenes, [sr.CutDecision(1.0, False)])
        assert merged == scenes and merged is not scenes


def write_video(path: Path, frames_per_part: list[tuple[np.ndarray, float]]) -> None:
    """把若干静态画面按时长拼成 H.264 MP4。"""
    raw = path.with_suffix(".raw.avi")
    writer = cv2.VideoWriter(
        str(raw), cv2.VideoWriter_fourcc(*"MJPG"), FPS, (WIDTH, HEIGHT)
    )
    for frame, seconds in frames_per_part:
        for _ in range(round(seconds * FPS)):
            writer.write(frame)
    writer.release()
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(raw),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(int(FPS)),
            str(path),
        ],
        check=True,
        timeout=60,
    )
    raw.unlink(missing_ok=True)


@pytest.fixture
def recording_video():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recording.mp4"
        write_video(
            path, [(app_screen(0), 1.5), (app_screen(1), 1.5), (app_screen(2), 1.5)]
        )
        yield path


@pytest.fixture
def letterboxed_video():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "letterboxed.mp4"
        write_video(
            path,
            [
                (letterboxed_shot(0), 1.5),
                (letterboxed_shot(1), 1.5),
                (letterboxed_shot(2), 1.5),
            ],
        )
        yield path


class TestApplyMerge:
    def test_merge_mode_merges_recording_cuts(self, recording_video):
        scenes = timecodes(0, 1.5, 3.0, 4.5)
        merged = sr.apply_screen_recording_merge(recording_video, scenes, "merge")
        assert len(merged) == 1
        assert merged[0][0].seconds == pytest.approx(0.0)
        assert merged[0][1].seconds == pytest.approx(4.5)

    def test_log_mode_keeps_original_cuts(self, recording_video):
        scenes = timecodes(0, 1.5, 3.0, 4.5)
        assert sr.apply_screen_recording_merge(recording_video, scenes, "log") == scenes

    def test_off_mode_skips_analysis(self, monkeypatch, recording_video):
        def boom(*_args, **_kwargs):
            raise AssertionError("off 模式不应分析")

        monkeypatch.setattr(sr, "analyze_screen_recording", boom)
        scenes = timecodes(0, 1.5, 3.0)
        assert sr.apply_screen_recording_merge(recording_video, scenes, "off") == scenes

    def test_letterboxed_video_keeps_real_cuts(self, letterboxed_video):
        scenes = timecodes(0, 1.5, 3.0, 4.5)
        assert (
            sr.apply_screen_recording_merge(letterboxed_video, scenes, "merge")
            == scenes
        )

    def test_analysis_failure_keeps_original_cuts(self, tmp_path):
        scenes = timecodes(0, 1.0, 2.0)
        missing = tmp_path / "missing.mp4"
        assert sr.apply_screen_recording_merge(missing, scenes, "merge") == scenes


class TestSplitterIntegration:
    def _split(self, video: Path, mode: str, tmp_path: Path):
        settings = Settings(
            ffmpeg_hw_accel="none",
            scene_screen_recording_merge=mode,
            workspace_root=tmp_path / "workspace",
        )
        return asyncio.run(
            split_video_by_scenes(video, tmp_path / f"out-{mode}", settings)
        )

    def test_detector_over_splits_recording_and_merge_undoes_it(
        self, recording_video, tmp_path
    ):
        """端到端：检测器会把界面切换当成换镜头；merge 模式下整段保留为一个分片。"""
        logged = self._split(recording_video, "log", tmp_path)
        assert len(logged.scenes) >= 2, "合成录屏应先被检测器误切，测试才有意义"

        merged = self._split(recording_video, "merge", tmp_path)
        assert len(merged.scenes) == 1
        assert len(merged.segment_files) == 1
        assert merged.scenes[0].end_seconds == pytest.approx(
            merged.duration_seconds, abs=0.1
        )


def test_settings_validate_merge_mode():
    assert (
        Settings(scene_screen_recording_merge=" MERGE ").scene_screen_recording_merge
        == "merge"
    )
    assert Settings().scene_screen_recording_merge == "log"
    with pytest.raises(ValueError):
        Settings(scene_screen_recording_merge="on")
