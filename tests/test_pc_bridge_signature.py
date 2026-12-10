"""陪伴通道发送签名回归。

对端 7.3.6 的门面是 ``send_reality_touch_chat(umo, text, **kwargs)``，但它转发
到的 ``RealityHostDelivery.send(umo, text, *, user_id, operation_key)`` 把这两个
声明成必填 keyword-only。只传两个位置参数时抛的是 "missing … keyword-only
arguments"，被上层吞成一条 warning，表现就是「陪伴通道永远发不出去」。
7.0.0 的门面完全不接关键字，所以必须能退回老写法。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.pc_bridge import delivery_operation_key, deliver_via_pc  # noqa: E402

UMO = "aiocqhttp:FriendMessage:10001"


class _KwForwardingApi:
    """7.3.6 的形状：门面吃 **kwargs，底层要 user_id 与 operation_key。"""

    def __init__(self, ok=True, record_raises=None):
        self.ok = ok
        self.record_raises = record_raises
        self.calls = []

    async def send_reality_touch_chat(self, umo, text, **kwargs):
        user_id = kwargs.get("user_id")
        operation_key = kwargs.get("operation_key")
        if not user_id or not operation_key:
            raise TypeError(
                "RealityHostDelivery.send() missing 2 required keyword-only "
                "arguments: 'user_id' and 'operation_key'"
            )
        self.calls.append((umo, text, user_id, operation_key))
        return self.ok

    async def record_reality_touch_output(self, user_id, text):
        if self.record_raises:
            raise self.record_raises


class _LegacySendApi:
    """7.0.0 的形状：只接受两个位置参数。"""

    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    async def send_reality_touch_chat(self, umo, text):
        self.calls.append((umo, text))
        return self.ok

    async def record_reality_touch_output(self, user_id, text):
        return None


class DeliverViaPcSignatureTests(unittest.IsolatedAsyncioTestCase):
    async def test_fills_required_keyword_only_arguments(self):
        api = _KwForwardingApi()
        self.assertTrue(await deliver_via_pc(api, UMO, "看这个视频"))
        self.assertEqual(len(api.calls), 1)
        umo, text, user_id, key = api.calls[0]
        self.assertEqual((umo, text, user_id), (UMO, "看这个视频", "10001"))
        self.assertTrue(key)

    async def test_operation_key_is_stable_inside_retry_window(self):
        self.assertEqual(
            delivery_operation_key(UMO, "看这个视频"),
            delivery_operation_key(UMO, "看这个视频"),
        )
        self.assertNotEqual(
            delivery_operation_key(UMO, "看这个视频"),
            delivery_operation_key(UMO, "另一个视频"),
        )

    async def test_falls_back_for_legacy_facade(self):
        api = _LegacySendApi()
        self.assertTrue(await deliver_via_pc(api, UMO, "看这个视频"))
        self.assertEqual(api.calls, [(UMO, "看这个视频")])

    async def test_skips_when_umo_carries_no_user_id(self):
        api = _KwForwardingApi()
        self.assertFalse(await deliver_via_pc(api, "bad-umo", "看这个视频"))
        self.assertEqual(api.calls, [])

    async def test_record_failure_does_not_undo_delivery(self):
        api = _KwForwardingApi(record_raises=RuntimeError("记录失败"))
        self.assertTrue(await deliver_via_pc(api, UMO, "看这个视频"))


if __name__ == "__main__":
    unittest.main()
