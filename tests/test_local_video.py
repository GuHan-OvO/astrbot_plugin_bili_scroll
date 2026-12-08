"""T194：本地视频看视频 + 三种看视频来源各自覆盖详细程度。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.analysis_depth import resolve as resolve_depth  # noqa: E402
from core.analysis_depth import source_override, with_source  # noqa: E402
from core.local_video import (  # noqa: E402
    LocalVideoMixin,
    _LOCAL_VIDEO_FAIL_LINE,
    _RawVideoRef,
)


# ── 组件替身 ──
class FakeVideo:
    """类名必须是 Video，判种是靠类名（测试桩不装真组件）。"""

    def __init__(self, path="", file="", url="", name=""):
        self.path = path
        self.file = file
        self.url = url
        self.name = name
        self.converted = 0

    async def convert_to_file_path(self):
        self.converted += 1
        return self.path or self.file


FakeVideo.__name__ = "Video"


class FakeFile:
    def __init__(self, name="", path="", url=""):
        self.name = name
        self.file_ = path
        self.url = url

    async def get_file(self):
        return self.file_


FakeFile.__name__ = "File"


class FakePlain:
    def __init__(self, text=""):
        self.text = text


class FakeEvent:
    def __init__(self, components=None, raw_segments=None, text=""):
        self._components = list(components or [])
        self.message_str = text
        raw = {"message": list(raw_segments or [])}
        self.message_obj = type("Obj", (), {"message": self._components, "raw_message": raw})()

    def get_messages(self):
        return list(self._components)

    def plain_result(self, text):
        return FakePlain(text)


class Probe(LocalVideoMixin):
    """只带 LocalVideoMixin；门禁、档位、去重等全部打桩。"""

    def __init__(self, config=None, **stubs):
        self.config = dict(config or {})
        self.calls = []
        self.gate_open = stubs.pop("gate_open", True)
        self.mode = stubs.pop("mode", "watch")
        self.dedup_hit = stubs.pop("dedup_hit", False)
        self.duration = stubs.pop("duration", 60.0)
        self.adopt_ok = stubs.pop("adopt_ok", True)
        self.watch_result = stubs.pop("watch_result", {"ok": True, "summary": "内容摘要"})
        self.cleaned = []
        self.adopted = []

    def _parse_gate_allows(self, event):
        return self.gate_open

    def _share_parse_mode(self, event=None):
        return self.mode

    def _share_dedup_hit(self, key):
        self.calls.append(("dedup", key))
        return self.dedup_hit

    async def _get_video_duration(self, path):
        return self.duration

    async def _adopt_uploaded_video(self, path, key):
        self.adopted.append((path, key))
        return "C:/tmp/adopted.mp4" if self.adopt_ok else ""

    async def watch_local_video(self, media_path, **kwargs):
        self.calls.append(("watch", media_path, kwargs))
        return dict(self.watch_result)

    def _cleanup_local_media(self, path):
        self.cleaned.append(path)


def make_tmp_video(content=b"x" * 32, suffix=".mp4"):
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    handle.write(content)
    handle.close()
    return handle.name


class InnerProbe(LocalVideoMixin):
    """不带任何看视频桩，用来测 watch_local_video 真实现。"""

    def __init__(self, config=None):
        self.config = dict(config or {})
        self.saved_json = []

    def _save_json(self, path, data):
        self.saved_json.append(path)


class ComponentScanTests(unittest.TestCase):
    def test_类名识别视频与文件(self):
        probe = Probe()
        self.assertEqual(probe._local_component_kind(FakeVideo()), "video")
        self.assertEqual(probe._local_component_kind(FakeFile()), "file")
        self.assertEqual(probe._local_component_kind(FakePlain()), "")

    def test_按扩展名判视频(self):
        probe = Probe()
        for name in ("a.mp4", "B.MOV", "c.mkv", "d.webm"):
            self.assertTrue(probe._looks_like_video_name(name), name)
        for name in ("a.pdf", "b.txt", "", None, "c.mp4.txt"):
            self.assertFalse(probe._looks_like_video_name(name))

    def test_直接发的视频能认出来(self):
        probe = Probe()
        comp = FakeVideo(path="/x/a.mp4")
        self.assertIs(probe._uploaded_video_component(FakeEvent([comp])), comp)
        self.assertTrue(probe._has_uploaded_video(FakeEvent([comp])))

    def test_文件组件里是视频才算(self):
        probe = Probe()
        video_file = FakeFile(name="片段.mp4")
        self.assertIs(probe._uploaded_video_component(FakeEvent([video_file])), video_file)
        self.assertIsNone(probe._uploaded_video_component(FakeEvent([FakeFile(name="附件.pdf")])))

    def test_普通文本消息不算(self):
        probe = Probe()
        self.assertFalse(probe._has_uploaded_video(FakeEvent([FakePlain("hi")])))

    def test_组件层拿不到时兜原始报文(self):
        probe = Probe()
        event = FakeEvent([], raw_segments=[{"type": "video", "data": {"path": "/x/b.mp4"}}])
        comp = probe._uploaded_video_component(event)
        self.assertIsInstance(comp, _RawVideoRef)
        self.assertEqual(comp.path, "/x/b.mp4")

    def test_原始报文里的非视频文件不算(self):
        probe = Probe()
        event = FakeEvent([], raw_segments=[{"type": "file", "data": {"name": "a.pdf"}}])
        self.assertIsNone(probe._uploaded_video_component(event))


class ResolveTests(unittest.IsolatedAsyncioTestCase):
    def test_file_uri_转本地路径(self):
        probe = Probe()
        self.assertEqual(
            probe._strip_file_uri("file:///C:/tmp/a.mp4"),
            "C:/tmp/a.mp4",
        )
        self.assertEqual(probe._strip_file_uri("C:/tmp/a.mp4"), "C:/tmp/a.mp4")
        self.assertEqual(probe._strip_file_uri(""), "")

    async def test_组件给了可读路径就直接用(self):
        probe = Probe()
        path = make_tmp_video()
        try:
            comp = FakeVideo(path=path)
            self.assertEqual(await probe._resolve_uploaded_video(comp), path)
            self.assertEqual(comp.converted, 1)
        finally:
            os.unlink(path)

    async def test_路径不存在时不会当成成功(self):
        probe = Probe()
        comp = FakeVideo(path="C:/definitely/not/here.mp4")
        self.assertEqual(await probe._resolve_uploaded_video(comp), "")
        # 框架对 file:// 不校验存在性，这里必须自己重试满次数
        self.assertEqual(comp.converted, 3)

    async def test_替身只认本机已有的文件(self):
        probe = Probe()
        path = make_tmp_video()
        try:
            self.assertEqual(
                probe._raw_ref_to_local(_RawVideoRef({"path": path})), path
            )
            self.assertEqual(
                probe._raw_ref_to_local(_RawVideoRef({"url": "http://example.com/a.mp4"})),
                "",
            )
        finally:
            os.unlink(path)


class KeyAndLineTests(unittest.TestCase):
    def test_同一个文件键相同(self):
        probe = Probe()
        path = make_tmp_video(b"y" * 64)
        try:
            size = os.path.getsize(path)
            self.assertEqual(
                probe._local_video_key(path, size), probe._local_video_key(path, size)
            )
            self.assertNotEqual(
                probe._local_video_key(path, size), probe._local_video_key(path, size + 1)
            )
        finally:
            os.unlink(path)

    def test_回话带标题与摘要(self):
        self.assertEqual(
            LocalVideoMixin._build_local_watch_line("猫", "一只猫在晒太阳"),
            "看完了《猫》——一只猫在晒太阳",
        )
        self.assertEqual(LocalVideoMixin._build_local_watch_line("猫", ""), "看完了《猫》")

    def test_标题优先取组件名(self):
        self.assertEqual(Probe._local_video_title(FakeFile(name="旅行.mp4"), "x/adopted.mp4"), "旅行")
        self.assertEqual(Probe._local_video_title(FakeVideo(), "x/adopted.mp4"), "adopted")


class LocalShareFlowTests(unittest.IsolatedAsyncioTestCase):
    """_handle_local_video_share 的入口条件与闸门。"""

    async def collect(self, probe, event):
        return [item async for item in probe._handle_local_video_share(event)]

    def video_event(self):
        path = make_tmp_video()
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        return FakeEvent([FakeVideo(path=path)]), path

    async def test_开关关闭时什么都不做(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": False})
        event, _ = self.video_event()
        self.assertEqual(await self.collect(probe, event), [])
        self.assertEqual(probe.calls, [])

    async def test_门禁拒绝时静默(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, gate_open=False)
        event, _ = self.video_event()
        self.assertEqual(await self.collect(probe, event), [])
        self.assertEqual(probe.calls, [])

    async def test_解析模式off时静默(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, mode="off")
        event, _ = self.video_event()
        self.assertEqual(await self.collect(probe, event), [])
        self.assertEqual(probe.calls, [])

    async def test_silent模式看完也不说话(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, mode="silent")
        event, _ = self.video_event()
        out = await self.collect(probe, event)
        self.assertEqual(out, [])
        self.assertTrue(any(call[0] == "watch" for call in probe.calls))

    async def test_watch模式回一句看完了(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, mode="watch")
        event, _ = self.video_event()
        out = await self.collect(probe, event)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].text.startswith("看完了《"))

    async def test_both与reply都退化成回一句(self):
        for mode in ("both", "reply"):
            probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, mode=mode)
            event, _ = self.video_event()
            out = await self.collect(probe, event)
            self.assertEqual(len(out), 1, mode)
            self.assertTrue(out[0].text.startswith("看完了《"), mode)

    async def test_超过体积上限给固定提示(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True, "BILI_LOCAL_VIDEO_MAX_MB": 1})
        big = make_tmp_video(b"z" * (2 * 1024 * 1024))
        self.addCleanup(lambda: os.path.exists(big) and os.unlink(big))
        out = await self.collect(probe, FakeEvent([FakeVideo(path=big)]))
        self.assertEqual([item.text for item in out], [_LOCAL_VIDEO_FAIL_LINE])
        self.assertFalse(any(call[0] == "watch" for call in probe.calls))

    async def test_超过时长上限给固定提示并清理(self):
        probe = Probe(
            {"BILI_LOCAL_VIDEO_ENABLE": True, "BILI_LOCAL_VIDEO_MAX_MINUTES": 1},
            duration=600.0,
        )
        event, _ = self.video_event()
        out = await self.collect(probe, event)
        self.assertEqual([item.text for item in out], [_LOCAL_VIDEO_FAIL_LINE])
        self.assertEqual(probe.cleaned, ["C:/tmp/adopted.mp4"])

    async def test_拿不到文件给固定提示(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True})
        out = await self.collect(probe, FakeEvent([FakeVideo(path="C:/no/such.mp4")]))
        self.assertEqual([item.text for item in out], [_LOCAL_VIDEO_FAIL_LINE])

    async def test_收编失败给固定提示(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, adopt_ok=False)
        event, _ = self.video_event()
        out = await self.collect(probe, event)
        self.assertEqual([item.text for item in out], [_LOCAL_VIDEO_FAIL_LINE])

    async def test_去重命中时静默(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True}, dedup_hit=True)
        event, _ = self.video_event()
        out = await self.collect(probe, event)
        self.assertEqual(out, [])
        self.assertFalse(any(call[0] == "watch" for call in probe.calls))

    async def test_看视频失败给固定提示(self):
        probe = Probe(
            {"BILI_LOCAL_VIDEO_ENABLE": True},
            watch_result={"ok": False, "message": "分析失败"},
        )
        event, _ = self.video_event()
        out = await self.collect(probe, event)
        self.assertEqual([item.text for item in out], [_LOCAL_VIDEO_FAIL_LINE])

    async def test_看视频成功后会清理工作副本(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True})
        event, _ = self.video_event()
        await self.collect(probe, event)
        self.assertEqual(probe.cleaned, ["C:/tmp/adopted.mp4"])

    async def test_去重键带_local前缀(self):
        probe = Probe({"BILI_LOCAL_VIDEO_ENABLE": True})
        event, _ = self.video_event()
        await self.collect(probe, event)
        dedup = [call for call in probe.calls if call[0] == "dedup"]
        self.assertEqual(len(dedup), 1)
        self.assertTrue(dedup[0][1].startswith("local:"))


class WatchLocalVideoTests(unittest.IsolatedAsyncioTestCase):
    def _probe(self, config=None, description="某人在介绍一种鸟", basis="video_media"):
        # 必须用不带 watch_local_video 桩的探针，否则测到的是桩而不是真实现
        probe = InnerProbe(config or {})
        probe.saved = []
        probe.evaluated = 0

        def _clip(value, limit):
            return str(value or "")[: int(limit)]

        async def _analyze(info):
            info["analysis_basis"] = basis
            return description

        async def _evaluate(info, text):
            probe.evaluated += 1
            return {"score": 8, "mood": "平静", "review": "挺有意思", "score_reason": "讲得清楚"}

        async def _save(thread_id, text, **kwargs):
            probe.saved.append((thread_id, text, kwargs))

        probe._clip_media_text = _clip
        probe._analyze_video_with_vision = _analyze
        probe._evaluate_video = _evaluate
        probe._save_self_memory_record = _save
        # 与真实实现同款：按 video_info 里的来源包装 config
        probe._depth_config = lambda info=None: with_source(
            probe.config, str((info or {}).get("_depth_source") or "")
        )
        return probe

    async def test_正常看视频写记忆并返回摘要(self):
        probe = self._probe()
        result = await probe.watch_local_video("/x/a.mp4", title="观鸟", duration=120.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"], "某人在介绍一种鸟")
        self.assertEqual(probe.evaluated, 1)
        self.assertEqual(len(probe.saved), 1)
        self.assertEqual(probe.saved[0][2]["memory_type"], "video")

    async def test_不写视频缓存也不写台账(self):
        """本地视频没有 bvid：不能进 VIDEO_MEMORY_FILE / watch_log。"""
        probe = self._probe()
        await probe.watch_local_video("/x/a.mp4", title="观鸟")
        # 只走了统一记忆（_save_self_memory_record），没有任何 _save_json 落盘
        self.assertEqual(len(probe.saved), 1)
        self.assertEqual(probe.saved_json, [])

    async def test_只看字幕档位直接放弃(self):
        probe = self._probe({"ANALYSIS_DEPTH_LOCAL": "subtitle_only"})
        result = await probe.watch_local_video("/x/a.mp4", title="观鸟")
        self.assertFalse(result["ok"])
        self.assertEqual(probe.saved, [])

    async def test_没取得画面内容时报失败(self):
        probe = self._probe(basis="metadata", description="视频内容分析失败，未取得可靠内容。")
        result = await probe.watch_local_video("/x/a.mp4", title="观鸟")
        self.assertFalse(result["ok"])
        self.assertEqual(probe.saved, [])

    async def test_评价失败不影响记忆(self):
        probe = self._probe()

        async def _boom(info, text):
            raise RuntimeError("评价炸了")

        probe._evaluate_video = _boom
        result = await probe.watch_local_video("/x/a.mp4", title="观鸟")
        self.assertTrue(result["ok"])
        self.assertEqual(len(probe.saved), 1)


class DepthSourceTests(unittest.TestCase):
    """三种看视频来源各自覆盖档位。"""

    def test_没有来源时用全局(self):
        config = {"ANALYSIS_DEPTH": "deep", "ANALYSIS_DEPTH_LOCAL": "lean"}
        self.assertEqual(resolve_depth(config)["depth"], "deep")

    def test_来源覆盖生效(self):
        config = {"ANALYSIS_DEPTH": "standard", "ANALYSIS_DEPTH_LOCAL": "lean"}
        view = with_source(config, "local")
        self.assertEqual(resolve_depth(view)["depth"], "lean")
        # 其它来源不受影响
        self.assertEqual(resolve_depth(with_source(config, "share"))["depth"], "standard")

    def test_inherit跟随全局(self):
        config = {"ANALYSIS_DEPTH": "deep", "ANALYSIS_DEPTH_SHARE": "inherit"}
        self.assertEqual(resolve_depth(with_source(config, "share"))["depth"], "deep")
        self.assertIs(with_source(config, "share"), config)

    def test_非法覆盖值退回全局(self):
        config = {"ANALYSIS_DEPTH": "deep", "ANALYSIS_DEPTH_PROACTIVE": "bogus"}
        self.assertEqual(resolve_depth(with_source(config, "proactive"))["depth"], "deep")
        self.assertIsNone(source_override(config, "proactive"))

    def test_未知来源不包装(self):
        config = {"ANALYSIS_DEPTH": "deep"}
        self.assertIsNone(source_override(config, "nonsense"))
        self.assertIsNone(source_override(config, ""))
        self.assertIs(with_source(config, "nonsense"), config)

    def test_覆盖会带动派生参数(self):
        from core.analysis_depth import frame_scale, frames_per_segment

        config = {"ANALYSIS_DEPTH": "standard", "ANALYSIS_DEPTH_LOCAL": "deep"}
        view = with_source(config, "local")
        self.assertEqual(frames_per_segment(view), 4)
        self.assertEqual(frame_scale(view), 640)
        self.assertEqual(frames_per_segment(config), 5)
        self.assertEqual(frame_scale(config), 360)

    def test_视图透传其它键(self):
        config = {"ANALYSIS_DEPTH": "standard", "MEDIA_FRAME_SCALE": 999}
        view = with_source(config, "local")
        self.assertEqual(view.get("MEDIA_FRAME_SCALE", 0), 999)
        self.assertEqual(view.get("缺的键", "兜底"), "兜底")
        self.assertEqual(view.get("ANALYSIS_DEPTH"), "standard")


if __name__ == "__main__":
    unittest.main()
