"""配置类持久化的向后兼容：只写偏离、旧客户端不清掉新键。

这一类问题在三处出现过：兴趣画像（白名单裁剪 + 整文件覆盖）、首屏引导
（整文件覆盖）、Web 配置保存（未知键让整批 400）。共同点是把「这次提交的
字段」当成「全部内容」，于是升级后旧页面一保存就把新字段抹掉。
"""

import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_webui_interest import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import taste_profile, webui_bridge  # noqa: E402
from core.config import ONBOARDING_FILE, TASTE_PROFILE_FILE  # noqa: E402


class _Config(dict):
    """真机是 AstrBotConfig：dict 形状 + save_config()。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved = False

    def save_config(self):
        self.saved = True


class _FakePlugin:
    def __init__(self, config=None, store=None):
        self.config = _Config(config or {})
        self.store = dict(store or {})

    def _load_json(self, path, default=None):
        return self.store.get(path, default if default is not None else {})

    def _save_json(self, path, value):
        self.store[path] = value


def _body(response):
    """``_response`` 的返回体可能是 dict、json_response 包装或 bytes。"""
    if isinstance(response, dict):
        return response
    payload = getattr(response, "body", None)
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        return json.loads(payload.decode("utf-8"))
    return {"status": "unknown", "raw": repr(response)}


class TasteProfileCompatibilityTests(unittest.TestCase):
    def test_unknown_top_level_keys_survive_normalize(self):
        profile = taste_profile.normalize_profile(
            {"interests": [], "future_field": {"a": 1}}
        )
        self.assertEqual(profile["future_field"], {"a": 1})

    def test_save_only_overwrites_submitted_keys(self):
        plugin = _FakePlugin(
            store={
                TASTE_PROFILE_FILE: {
                    "interests": [{"topic": "木工"}],
                    "future_field": 7,
                }
            }
        )
        taste_profile.save_profile(
            plugin, {"dislikes": [{"topic": "标题党"}]}, source="test"
        )
        saved = plugin.store[TASTE_PROFILE_FILE]
        self.assertEqual(saved["future_field"], 7, "未提交的未知键被抹掉了")
        self.assertEqual([item["topic"] for item in saved["dislikes"]], ["标题党"])
        self.assertEqual(
            [item["topic"] for item in saved["interests"]], ["木工"], "未提交的已知键也要保留"
        )


class SaveConfigCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def _save(self, plugin, body):
        with patch.object(
            webui_bridge, "request", types.SimpleNamespace(json=AsyncMock(return_value=body))
        ):
            return _body(await webui_bridge.handle_save_config(plugin))

    async def test_unknown_key_is_skipped_instead_of_failing_the_batch(self):
        plugin = _FakePlugin(config={})
        data = await self._save(plugin, {"OWNER_NAME": "新名字", "FUTURE_KEY": True})
        self.assertEqual(data.get("status"), "ok")
        self.assertEqual(plugin.config["OWNER_NAME"], "新名字", "合法键必须照常保存")
        self.assertEqual(data["data"]["skipped"], ["FUTURE_KEY"])

    async def test_invalid_known_key_still_rejects_the_whole_batch(self):
        plugin = _FakePlugin(config={"PROXY_URL": ""})
        # socks4 不在允许的 scheme 里，必须整批拒绝且一个键都不写。
        data = await self._save(
            plugin, {"OWNER_NAME": "不该写入", "PROXY_URL": "socks4://host:1080"}
        )
        self.assertEqual(data.get("status"), "error")
        self.assertNotIn("OWNER_NAME", plugin.config)
        self.assertFalse(plugin.config.saved)


class OnboardingCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_dismiss_keeps_keys_it_does_not_own(self):
        plugin = _FakePlugin(
            store={ONBOARDING_FILE: {"dismissed": False, "future_flag": "keep"}}
        )
        with patch.object(
            webui_bridge,
            "request",
            types.SimpleNamespace(json=AsyncMock(return_value={"action": "dismiss"})),
        ):
            await webui_bridge.handle_save_onboarding(plugin)
        saved = plugin.store[ONBOARDING_FILE]
        self.assertTrue(saved["dismissed"])
        self.assertEqual(saved["future_flag"], "keep")


if __name__ == "__main__":
    unittest.main()
