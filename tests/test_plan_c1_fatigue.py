"""C1 · 06 区分「最近看腻了（fatigue）」与「不喜欢（dislike）」的离线测试。

固定规则（与 core/taste_rank.py 的模块说明一致）：

- 负向信号按优先级只生效一次：手动画像不喜欢 > 生命周期 dislike > 未过期 fatigue；
  同档多项命中仍只扣一次，理由取 casefold 字典序最小的对象。
- fatigue 仅在 ``now < expires_at`` 时生效；``now >= expires_at``（含边界）不扣分、
  不出现疲劳理由；缺少 ``expires_at`` 时按 ``last_seen`` + 阶段有效期回退。
- 手动画像 dislikes 与生命周期信号分开存放，模型评价不会改写手动偏好。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.config import PREFERENCE_STATE_FILE, TASTE_PROFILE_FILE  # noqa: E402
from core.storage import Database  # noqa: E402
from core.storage.stores import PreferenceStore  # noqa: E402
from core.taste_profile import load_profile, save_profile  # noqa: E402
from core.taste_rank import (  # noqa: E402
    EXPLORATION_FLOOR,
    PENALTY_DISLIKE,
    PENALTY_FATIGUE,
    build_index,
    rank_candidates,
    score_video,
)

NOW = 1_800_000_000.0
VIDEO = {"title": "Minecraft 建筑教程", "up_name": "某UP", "tname": "舞蹈"}


class _FakePlugin:
    def __init__(self, *, lifecycle=None, files=None, tids=(), tname_map=None, config=None, fail=False):
        self.config = {"TASTE_PROFILE_ENABLE": True} if config is None else config
        self._lifecycle = lifecycle
        self.files = dict(files or {})
        self._tids = list(tids)
        self._tname_map = {"单机游戏": 17, "舞蹈": 160} if tname_map is None else tname_map
        self._fail = fail

    def _get_taste_tids(self):
        if self._fail:
            raise RuntimeError("口味分区读取失败")
        return self._tids

    def _build_tname_to_tid_map(self):
        if self._fail:
            raise RuntimeError("分区表读取失败")
        return self._tname_map

    def _load_json(self, path, default):
        if self._fail:
            raise RuntimeError("JSON 读取失败")
        return self.files.get(path, default)

    def _save_json(self, path, value):
        self.files[path] = value

    def _lifecycle_preference_items(self):
        if self._fail:
            raise RuntimeError("偏好读取失败")
        if self._lifecycle is not None:
            return self._lifecycle
        state = self._load_json(PREFERENCE_STATE_FILE, {})
        return state.get("current", []) if isinstance(state, dict) else []


class _FilePlugin(_FakePlugin):
    """把偏好/画像真正落成临时 JSON 文件，模拟周报写入与刷视频时读取。"""

    def __init__(self, root, **kwargs):
        super().__init__(**kwargs)
        self.root = Path(root)

    def _path(self, path):
        return self.root / Path(str(path)).name

    def _load_json(self, path, default):
        if self._fail:
            raise RuntimeError("JSON 读取失败")
        target = self._path(path)
        if not target.exists():
            return default
        return json.loads(target.read_text(encoding="utf-8"))

    def _save_json(self, path, value):
        self._path(path).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _fatigue(value="Minecraft", *, expires_at=NOW + 3600, **extra):
    item = {
        "polarity": "fatigue",
        "signal_type": "theme",
        "value": value,
        "stage": "candidate",
        "last_seen": NOW,
        "expires_at": expires_at,
    }
    item.update(extra)
    return item


def _dislike(value="Minecraft", **extra):
    item = {"polarity": "dislike", "signal_type": "theme", "value": value}
    item.update(extra)
    return item


def _index(lifecycle=None, *, dislikes=(), **kwargs):
    files = {}
    if dislikes:
        files[TASTE_PROFILE_FILE] = {"dislikes": [{"topic": topic} for topic in dislikes]}
    plugin = _FakePlugin(lifecycle=list(lifecycle or []), files=files, **kwargs)
    return build_index(plugin)


class BuildIndexTests(unittest.TestCase):
    def test_分别保存手动画像_显式不喜欢与带到期时间的疲劳(self):
        plugin = _FakePlugin(
            tids=[17],
            files={
                TASTE_PROFILE_FILE: {
                    "interests": [{"topic": "木工"}],
                    "dislikes": [{"topic": "标题党"}],
                }
            },
            lifecycle=[
                _dislike("Minecraft"),
                _fatigue("Minecraft", expires_at=NOW + 3600, last_seen=NOW - 50),
                _fatigue("minecraft", expires_at=NOW + 7200, last_seen=NOW - 10, stage="recent"),
                {"polarity": "like", "value": "木工"},
                {"polarity": "curious", "value": "深海"},
            ],
        )
        index = build_index(plugin)
        self.assertEqual(index["tids"], {17})
        self.assertEqual(index["interests"], ["木工"])
        self.assertEqual(index["profile_dislikes"], ["标题党"])
        self.assertEqual(index["dislikes"], ["Minecraft"])
        self.assertEqual(len(index["fatigues"]), 1)
        record = index["fatigues"][0]
        self.assertEqual(record["expires_at"], NOW + 7200, "同对象多条疲劳取最晚到期时间")
        self.assertEqual(record["last_seen"], NOW - 10)
        self.assertEqual(record["stage"], "recent")
        self.assertEqual(record["signal_type"], "theme")
        self.assertEqual(index["negative"], {"标题党", "minecraft"}, "旧视图只含显式不喜欢，不含疲劳")
        self.assertNotIn("木工", index["negative"])

    def test_读取失败降级为空且不影响打分(self):
        index = build_index(_FakePlugin(fail=True))
        self.assertEqual(index["tids"], set())
        self.assertEqual(index["tname_to_tid"], {})
        self.assertEqual(index["interests"], [])
        self.assertEqual(index["profile_dislikes"], [])
        self.assertEqual(index["dislikes"], [])
        self.assertEqual(index["fatigues"], [])
        self.assertEqual(index["negative"], set())
        self.assertEqual(score_video(VIDEO, index, now=NOW), (0.0, ""))

    def test_未知插件或坏记录不崩且被忽略(self):
        class _OnlyConfig:
            config = {}

        empty = build_index(_OnlyConfig())
        self.assertEqual(empty["dislikes"], [])
        self.assertEqual(empty["fatigues"], [])

        bad_lifecycle = [
            None,
            "坏",
            123,
            [],
            {},
            {"polarity": "fatigue", "value": "Minecraft"},  # 无任何时间信息，无法判定是否过期
            {"polarity": "fatigue", "value": "Minecraft", "expires_at": "坏时间"},
            {"polarity": "fatigue", "value": "Minecraft", "expires_at": float("nan"), "last_seen": "x"},
            {"polarity": "fatigue", "value": "Minecraft", "expires_at": float("inf"), "last_seen": None},
            {"polarity": "fatigue", "value": ["Minecraft"], "expires_at": NOW + 100},
            {"polarity": "fatigue", "value": None, "expires_at": NOW + 100},
            {"polarity": "dislike", "value": ""},
            {"polarity": "dislike", "value": None},
            {"polarity": "dislike", "value": {"bad": "shape"}},
            {"polarity": "unknown", "value": "Minecraft"},
            {"polarity": None, "value": "Minecraft"},
        ]
        index = build_index(_FakePlugin(lifecycle=bad_lifecycle))
        self.assertEqual(index["dislikes"], [])
        self.assertEqual(index["fatigues"], [])
        self.assertEqual(score_video(VIDEO, index, now=NOW), (0.0, ""))

        # 整个生命周期列表不是列表时也只当作没有信号
        not_a_list = build_index(_FakePlugin(lifecycle={"current": [_fatigue("Minecraft")]}))
        self.assertEqual(not_a_list["fatigues"], [])

    def test_缺少到期时间时按last_seen与阶段有效期回退(self):
        for stage, days in (("candidate", 7), ("recent", 21), ("stable", 90)):
            index = _index([
                {"polarity": "fatigue", "value": "Minecraft", "last_seen": NOW, "stage": stage}
            ])
            expires_at = NOW + days * 86400
            self.assertEqual(index["fatigues"][0]["expires_at"], expires_at)
            score, reason = score_video(VIDEO, index, now=expires_at - 1)
            self.assertAlmostEqual(score, -PENALTY_FATIGUE)
            self.assertEqual(reason, "疲劳:Minecraft")
            self.assertEqual(score_video(VIDEO, index, now=expires_at), (0.0, ""))


class ScoreTests(unittest.TestCase):
    def _score(self, lifecycle, *, now=NOW, video=VIDEO, dislikes=()):
        return score_video(video, _index(lifecycle, dislikes=dislikes), now=now)

    def test_同题视频只有疲劳与只有不喜欢时分数理由不同(self):
        fatigue_score, fatigue_reason = self._score([_fatigue("Minecraft")])
        dislike_score, dislike_reason = self._score([_dislike("Minecraft")])

        self.assertAlmostEqual(fatigue_score, -0.30)
        self.assertAlmostEqual(fatigue_score, -PENALTY_FATIGUE)
        self.assertAlmostEqual(dislike_score, -0.50)
        self.assertAlmostEqual(dislike_score, -PENALTY_DISLIKE)
        self.assertNotAlmostEqual(fatigue_score, dislike_score)

        self.assertEqual(fatigue_reason, "疲劳:Minecraft")
        self.assertIn("疲劳", fatigue_reason)
        self.assertNotIn("避开", fatigue_reason)
        self.assertEqual(dislike_reason, "避开:Minecraft")
        self.assertIn("避开", dislike_reason)
        self.assertNotIn("疲劳", dislike_reason)

    def test_主题名含厌字不误判且UP名可命中(self):
        video = {"title": "厌世主题手书", "up_name": "某UP", "tname": "舞蹈"}
        dislike_score, dislike_reason = self._score([_dislike("厌世")], video=video)
        self.assertAlmostEqual(dislike_score, -PENALTY_DISLIKE)
        self.assertEqual(dislike_reason, "避开:厌世")
        self.assertNotIn("疲劳", dislike_reason)

        fatigue_score, fatigue_reason = self._score([_fatigue("厌世")], video=video)
        self.assertAlmostEqual(fatigue_score, -PENALTY_FATIGUE)
        self.assertEqual(fatigue_reason, "疲劳:厌世")
        self.assertNotIn("避开", fatigue_reason)

        up_score, up_reason = self._score(
            [_fatigue("某UP")],
            video={"title": "完全无关的标题", "up_name": "某UP", "tname": "舞蹈"},
        )
        self.assertAlmostEqual(up_score, -PENALTY_FATIGUE)
        self.assertEqual(up_reason, "疲劳:某UP")

    def test_同时存在按固定优先级只生效一次(self):
        # 同一对象同时有未过期疲劳与明确不喜欢：只按不喜欢扣一次
        score, reason = self._score([_fatigue("Minecraft"), _dislike("Minecraft")])
        self.assertAlmostEqual(score, -PENALTY_DISLIKE)
        self.assertNotAlmostEqual(score, -(PENALTY_DISLIKE + PENALTY_FATIGUE))
        self.assertEqual(reason, "避开:Minecraft")

        # 不同对象同时命中：标题含 Minecraft（疲劳）与 建筑（不喜欢），只取高优先级一档
        score, reason = self._score([_fatigue("Minecraft"), _dislike("建筑")])
        self.assertAlmostEqual(score, -PENALTY_DISLIKE)
        self.assertEqual(reason, "避开:建筑")
        self.assertNotIn("疲劳", reason)

    def test_手动画像不喜欢始终生效且优先于模型评价(self):
        # 只有画像偏好 -> dislike 扣分
        score, reason = self._score([], dislikes=["Minecraft"])
        self.assertAlmostEqual(score, -PENALTY_DISLIKE)
        self.assertEqual(reason, "避开:Minecraft")

        # 同对象同时有手动画像不喜欢与模型疲劳（或生命周期 dislike）：手动仍按不喜欢
        for lifecycle in ([_fatigue("Minecraft")], [_dislike("Minecraft")], [_fatigue("Minecraft"), _dislike("Minecraft")]):
            score, reason = self._score(lifecycle, dislikes=["Minecraft"])
            self.assertAlmostEqual(score, -PENALTY_DISLIKE)
            self.assertEqual(reason, "避开:Minecraft")

        # 手动档优先于生命周期 dislike 档：即使显式不喜欢对象字典序更小，也只引用手动项
        score, reason = self._score([_dislike("Minecraft"), _fatigue("Minecraft")], dislikes=["建筑"])
        self.assertAlmostEqual(score, -PENALTY_DISLIKE)
        self.assertEqual(reason, "避开:建筑")

    def test_疲劳到期边界不扣分且无疲劳理由(self):
        index = _index([_fatigue("Minecraft", expires_at=NOW + 7200)])
        for now_value in (NOW, NOW + 7200 - 1):
            score, reason = score_video(VIDEO, index, now=now_value)
            self.assertAlmostEqual(score, -PENALTY_FATIGUE)
            self.assertEqual(reason, "疲劳:Minecraft")
        for now_value in (NOW + 7200, NOW + 7200 + 1, NOW + 999999):
            score, reason = score_video(VIDEO, index, now=now_value)
            self.assertEqual(score, 0.0)
            self.assertEqual(reason, "")

        # 一个对象过期不影响另一个仍有效的对象
        mixed = _index([
            _fatigue("Minecraft", expires_at=NOW + 10),
            _fatigue("建筑", expires_at=NOW + 100),
        ])
        score, reason = score_video(VIDEO, mixed, now=NOW + 10)
        self.assertAlmostEqual(score, -PENALTY_FATIGUE)
        self.assertEqual(reason, "疲劳:建筑")
        self.assertEqual(score_video(VIDEO, mixed, now=NOW + 100), (0.0, ""))

    def test_多条近义疲劳不重复扣且理由确定(self):
        signals = [
            _fatigue("Minecraft", expires_at=NOW + 1000),
            _fatigue("minecraft 建筑", expires_at=NOW + 1000),
            _fatigue("建筑", expires_at=NOW + 1000),
            _fatigue("minecraft", expires_at=NOW + 1000),
        ]
        first = score_video(VIDEO, _index(signals), now=NOW)
        second = score_video(VIDEO, _index(list(reversed(signals))), now=NOW)
        self.assertAlmostEqual(first[0], -PENALTY_FATIGUE)
        self.assertAlmostEqual(second[0], -PENALTY_FATIGUE)
        self.assertEqual(first, second)
        self.assertEqual(first[1], "疲劳:Minecraft")
        self.assertEqual(first[1].count("疲劳"), 1)
        self.assertNotIn("、", first[1])

    def test_多个明确不喜欢命中只扣一次且理由按字典序确定(self):
        forward = self._score([_dislike("Minecraft"), _dislike("建筑")])
        backward = self._score([_dislike("建筑"), _dislike("Minecraft")])
        self.assertAlmostEqual(forward[0], -PENALTY_DISLIKE)
        self.assertEqual(forward, backward)
        self.assertEqual(forward[1], "避开:Minecraft")
        self.assertEqual(forward[1].count("避开"), 1)

    def test_旧negative索引仍按明确不喜欢兼容(self):
        index = {"tids": set(), "tname_to_tid": {}, "interests": [], "negative": {"标题党"}}
        score, reason = score_video({"title": "标题党大赏", "tname": "舞蹈"}, index, now=NOW)
        self.assertAlmostEqual(score, -PENALTY_DISLIKE)
        self.assertEqual(reason, "避开:标题党")


class RankEndToEndTests(unittest.TestCase):
    def test_同一视频切换疲劳与不喜欢时分数理由变化(self):
        item = {"bvid": "BVtarget", "title": VIDEO["title"], "tname": "舞蹈"}
        fatigue_index = _index([_fatigue("Minecraft")])
        dislike_index = _index([_dislike("Minecraft")])
        fatigue_score, fatigue_reason = score_video(item, fatigue_index, now=NOW)
        dislike_score, dislike_reason = score_video(item, dislike_index, now=NOW)
        self.assertAlmostEqual(fatigue_score, -0.30)
        self.assertAlmostEqual(dislike_score, -0.50)
        self.assertEqual(fatigue_reason, "疲劳:Minecraft")
        self.assertEqual(dislike_reason, "避开:Minecraft")

        fatigue_ranked = rank_candidates(
            {"pool": [dict(item), {"bvid": "BVneutral", "title": "木工入门", "tname": "舞蹈"}]},
            fatigue_index,
            exploration_ratio=0.0,
            now=NOW,
        )["pool"]
        dislike_ranked = rank_candidates(
            {"pool": [dict(item), {"bvid": "BVneutral", "title": "木工入门", "tname": "舞蹈"}]},
            dislike_index,
            exploration_ratio=0.0,
            now=NOW,
        )["pool"]
        self.assertEqual([video["bvid"] for video in fatigue_ranked], ["BVneutral", "BVtarget"])
        self.assertEqual([video["bvid"] for video in dislike_ranked], ["BVneutral", "BVtarget"])
        self.assertEqual(fatigue_ranked[1]["_rank_reason"], "疲劳:Minecraft")
        self.assertEqual(dislike_ranked[1]["_rank_reason"], "避开:Minecraft")

    def test_疲劳与不喜欢同时命中不同对象时名次由优先级决定(self):
        index = _index([
            _fatigue("Minecraft", expires_at=NOW + 3600),
            _dislike("标题党"),
        ])
        items = [
            {"bvid": "BVdislike", "title": "标题党大赏", "tname": "舞蹈"},
            {"bvid": "BVfatigue", "title": "Minecraft 生存第一天", "tname": "舞蹈"},
            {"bvid": "BVneutral", "title": "木工入门", "tname": "舞蹈"},
        ]
        pool = rank_candidates({"pool": items}, index, exploration_ratio=0.0, now=NOW)["pool"]
        self.assertEqual([video["bvid"] for video in pool], ["BVneutral", "BVfatigue", "BVdislike"])
        self.assertNotIn("_rank_reason", pool[0])
        self.assertEqual(pool[1]["_rank_reason"], "疲劳:Minecraft")
        self.assertEqual(pool[2]["_rank_reason"], "避开:标题党")

    def test_疲劳过期后名次回稳且疲劳理由消失(self):
        index = _index([_fatigue("Minecraft", expires_at=NOW + 3600)])

        def fresh():
            return [
                {"bvid": "BVfatigue", "title": "Minecraft 生存第一天", "tname": "舞蹈"},
                {"bvid": "BVneutral", "title": "木工入门", "tname": "舞蹈"},
            ]

        before = rank_candidates({"pool": fresh()}, index, exploration_ratio=0.0, now=NOW + 3599)["pool"]
        self.assertEqual([video["bvid"] for video in before], ["BVneutral", "BVfatigue"])
        self.assertEqual(before[1]["_rank_reason"], "疲劳:Minecraft")

        after = rank_candidates({"pool": fresh()}, index, exploration_ratio=0.0, now=NOW + 3600)["pool"]
        self.assertEqual([video["bvid"] for video in after], ["BVfatigue", "BVneutral"], "同分保持原相对顺序")
        self.assertNotIn("_rank_reason", after[0])
        self.assertNotIn("_rank_reason", after[1])

    def test_fav不参与排序且探索位下限与理由保留(self):
        fav = [
            {"bvid": "BVfavDislike", "title": "标题党大赏", "tname": "舞蹈"},
            {"bvid": "BVfavNeutral", "title": "木工入门", "tname": "舞蹈"},
        ]
        ranked = rank_candidates(
            {"fav": fav},
            _index([_dislike("标题党")]),
            exploration_ratio=1.0,
            now=NOW,
        )
        self.assertEqual([video["bvid"] for video in ranked["fav"]], ["BVfavDislike", "BVfavNeutral"])
        self.assertTrue(all("_rank_reason" not in video for video in ranked["fav"]))

        index = _index([_fatigue("Minecraft", expires_at=NOW + 3600)])
        ranked = rank_candidates(
            {"pool": [{"bvid": "BVneg", "title": "Minecraft 生存第一天", "tname": "舞蹈"}]},
            index,
            exploration_ratio=1.0,
            now=NOW,
        )
        video = ranked["pool"][0]
        self.assertTrue(video.get("_exploration"))
        self.assertIn("疲劳:Minecraft", video["_rank_reason"])
        self.assertIn("探索位", video["_rank_reason"])
        self.assertEqual(EXPLORATION_FLOOR, 0.15)
        self.assertAlmostEqual(score_video(video, index, now=NOW)[0], -PENALTY_FATIGUE)


class PreferenceStoreIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _signals(self, polarity, value="Minecraft"):
        return [{
            "type": "theme",
            "value": value,
            "polarity": polarity,
            "strength": 1.0,
            "evidence": "测试评价",
        }]

    async def _state_for(self, polarity, *, value="Minecraft"):
        db = Database(":memory:")
        await db.open()
        try:
            store = PreferenceStore(db)
            await store.record_video_signals(
                source_ref=f"{polarity}-1",
                occurred_at=NOW,
                signals=await self._signals(polarity, value),
            )
            state = await store.refresh(at=NOW)
        finally:
            await db.close()
        return state

    async def test_真实PreferenceStore数据经JSON后分数与理由不同(self):
        expected = {"fatigue": -PENALTY_FATIGUE, "dislike": -PENALTY_DISLIKE}
        for polarity, expected_score in expected.items():
            state = await self._state_for(polarity)
            current = state["current"]
            self.assertEqual(len(current), 1)
            item = current[0]
            self.assertEqual(item["polarity"], polarity)
            self.assertEqual(item["value"], "Minecraft")
            self.assertEqual(item["expires_at"], NOW + 7 * 86400)

            with tempfile.TemporaryDirectory(prefix="bili-c1-fatigue-") as root:
                plugin = _FilePlugin(root, tids=[], config={"TASTE_PROFILE_ENABLE": True})
                plugin._save_json(PREFERENCE_STATE_FILE, {
                    "updated_at": "2027-01-15 08:00",
                    "current": current,
                    "changes": state["changes"],
                })
                index = build_index(plugin)
                if polarity == "fatigue":
                    self.assertEqual(index["dislikes"], [])
                    self.assertEqual(len(index["fatigues"]), 1)
                    self.assertEqual(index["fatigues"][0]["expires_at"], NOW + 7 * 86400)
                else:
                    self.assertEqual(index["dislikes"], ["Minecraft"])
                    self.assertEqual(index["fatigues"], [])
                score, reason = score_video(VIDEO, index, now=NOW)
                self.assertAlmostEqual(score, expected_score)
                self.assertEqual(reason, "疲劳:Minecraft" if polarity == "fatigue" else "避开:Minecraft")

    async def test_真实疲劳到期边界与刷新后恢复(self):
        db = Database(":memory:")
        await db.open()
        try:
            store = PreferenceStore(db)
            await store.record_video_signals(
                source_ref="fatigue-expiry",
                occurred_at=NOW,
                signals=await self._signals("fatigue"),
            )
            first = await store.refresh(at=NOW)
            fatigue = first["current"][0]
            self.assertEqual(fatigue["polarity"], "fatigue")
            self.assertEqual(fatigue["stage"], "candidate")
            expires_at = fatigue["expires_at"]

            with tempfile.TemporaryDirectory(prefix="bili-c1-fatigue-") as root:
                plugin = _FilePlugin(root, tids=[], config={"TASTE_PROFILE_ENABLE": True})
                plugin._save_json(PREFERENCE_STATE_FILE, {"current": first["current"]})

                # 到期边界：存储重算仍可能保留 candidate 行，但排序按 expires_at 不再扣分
                boundary = await store.refresh(at=expires_at)
                self.assertEqual([item["polarity"] for item in boundary["current"]], ["fatigue"])
                plugin._save_json(PREFERENCE_STATE_FILE, {"current": boundary["current"]})
                index = build_index(plugin)
                self.assertEqual(score_video(VIDEO, index, now=expires_at - 1), (-PENALTY_FATIGUE, "疲劳:Minecraft"))
                self.assertEqual(score_video(VIDEO, index, now=expires_at), (0.0, ""))

                # 过期后再刷新，生命周期不再保留这条疲劳；长期偏好表与手动画像不受影响
                after = await store.refresh(at=expires_at + 1)
                self.assertEqual([item for item in after["current"] if item["polarity"] == "fatigue"], [])
                plugin._save_json(PREFERENCE_STATE_FILE, {"current": after["current"]})
                index = build_index(plugin)
                self.assertEqual(score_video(VIDEO, index, now=expires_at + 1), (0.0, ""))
        finally:
            await db.close()

    async def test_模型疲劳不会覆盖手动画像不喜欢(self):
        with tempfile.TemporaryDirectory(prefix="bili-c1-fatigue-") as root:
            plugin = _FilePlugin(root, tids=[], config={"TASTE_PROFILE_ENABLE": True})
            save_profile(plugin, {
                "dislikes": [{
                    "topic": "Minecraft",
                    "type": "theme",
                    "weight": 0.9,
                    "evidence": "主人手动设定",
                }],
            }, source="manual")
            before = load_profile(plugin)
            self.assertEqual([item["topic"] for item in before["dislikes"]], ["Minecraft"])

            state = await self._state_for("fatigue")
            self.assertEqual(state["current"][0]["polarity"], "fatigue")
            plugin._save_json(PREFERENCE_STATE_FILE, {
                "updated_at": "2027-01-15 08:00",
                "current": state["current"],
                "changes": state["changes"],
            })

            index = build_index(plugin)
            self.assertEqual(index["profile_dislikes"], ["Minecraft"])
            self.assertEqual(index["dislikes"], [])
            self.assertEqual(len(index["fatigues"]), 1)
            score, reason = score_video(VIDEO, index, now=NOW)
            self.assertAlmostEqual(score, -PENALTY_DISLIKE)
            self.assertEqual(reason, "避开:Minecraft")

            after = load_profile(plugin)
            self.assertEqual(after["dislikes"], before["dislikes"], "模型评价不该改写手动画像")
            self.assertEqual(after["dislikes"][0]["evidence"], "主人手动设定")


if __name__ == "__main__":
    unittest.main()
