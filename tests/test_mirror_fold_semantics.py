"""后视镜折叠开关：读侧与写侧必须同向（on = 收起/折叠）.

★ 语义口径（用户 2026-12-26 明确）

  「打开后视镜折叠」就是要**后视镜收起**。所以：

      on  = 收起（folded）   ← 裸值 LRearMirro/RRearMirro = 1
      off = 展开（unfolded） ← 裸值 = 0

  App 侧报文也同向：`remoteVehCloseRearMirro` → `ctrlValue="OFF"`（收起），
  `remoteVehOpenRearMirro` → `ctrlValue="ON"`（展开）。

★ 曾经的两处漂移（本文件就是防它们回来）

  ① 读侧一度按「on = 展开」写（`not any(收起)`），而写侧按「on = 收起」
     发 ctrlValue="OFF" → 点「打开」镜子确实收起，但状态回读被判成 off，
     150 秒乐观 TTL 一到开关自己弹回关。
  ② 反方向也出现过：写侧改成「on → ON（展开）」，点「打开」把镜子**展开**，
     与实体名「后视镜折叠」和用户口径都相反。

★ 本文件守的四个不变量

  ① 读侧：任一路 1 → on；两路都 0 → off；两路都缺 → unknown
  ② 写侧：turn_on 发 ctrlValue="OFF"（收起），turn_off 发 "ON"（展开）
  ③ 两侧同向：乐观值（on）必须与车机回报「1 = 收起」一致 → 不会弹回
  ④ 文案与代码同向：属性里的「状态语义 / cmd_data_协议」不得与写侧矛盾

  复用 tests/test_charge_readonly.py 的 homeassistant 桩与加载基座
  （那里已验证 switch/li_api 可真实 import 执行）。
"""
from __future__ import annotations

import asyncio
import re

import pytest

from tests.test_charge_readonly import (  # noqa: F401  基座
    VIN,
    _FakeCoordinator,
    _FakeHass,
    mods,
)

FOLD_KEY = "rmCtrl"


class _RecApi:
    """记录发送内容的 api 桩（rmCtrl 不是 JOB 命令，不会触发通道守卫）。"""

    mesh_enabled = False

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def send_command(self, key, data=None, **kw):
        self.calls.append((key, data))
        return {"pushState": 5, "resultCode": 0}


def _sw(mods: dict, vss: dict | None = None, api=None):
    """构造一个「后视镜折叠」开关实体（可按需给车况与 api 桩）。"""
    ent = mods["switch"].LiCarSwitch(
        _FakeCoordinator(vss), api, None, VIN,
        suffix="mirror_fold", name="后视镜折叠", icon="mdi:car-door",
        state_key="mirror_left", control_type="__RM_FOLD__",
    )
    ent.hass = _FakeHass()
    ent._optimistic_on = None
    ent._optimistic_until = 0.0
    return ent


def _call(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# ① 读侧语义
# ---------------------------------------------------------------------------

class TestReadSemantics:
    def test_both_unfolded_is_off(self, mods):
        """mirror_left/right = 0 → 展开 → off。"""
        ent = _sw(mods, {"mirror_left": {"value": 0},
                         "mirror_right": {"value": 0}})
        assert ent.is_on is False

    @pytest.mark.parametrize("left,right", [(1, 0), (0, 1), (1, 1)])
    def test_any_folded_is_on(self, mods, left, right):
        """任一路收起 → on（开关名就是「后视镜折叠」）。"""
        ent = _sw(mods, {"mirror_left": {"value": left},
                         "mirror_right": {"value": right}})
        assert ent.is_on is True

    def test_no_signal_is_unknown(self, mods):
        assert _sw(mods, {}).is_on is None

    def test_string_values_still_parse(self, mods):
        """车机把 0/1 当字符串回来时读侧仍要正确（小数串见第 14 轮归一口径）。"""
        ent = _sw(mods, {"mirror_left": {"value": "1"},
                         "mirror_right": {"value": "1"}})
        assert ent.is_on is True
        ent2 = _sw(mods, {"mirror_left": {"value": "0"},
                          "mirror_right": {"value": "0"}})
        assert ent2.is_on is False


# ---------------------------------------------------------------------------
# ② 写侧语义（App 原值：收起 = OFF / 展开 = ON）
# ---------------------------------------------------------------------------

class TestWriteSemantics:
    def test_turn_on_folds(self, mods):
        """on = 收起 → ctrlValue 必须是 "OFF"（APK: 收起 = OFF）。"""
        api = _RecApi()
        ent = _sw(mods, {}, api)
        _call(ent.async_turn_on())
        assert api.calls == [(FOLD_KEY, {"ctrlType": "FOLD", "ctrlValue": "OFF"})]

    def test_turn_off_unfolds(self, mods):
        api = _RecApi()
        ent = _sw(mods, {}, api)
        _call(ent.async_turn_off())
        assert api.calls == [(FOLD_KEY, {"ctrlType": "FOLD", "ctrlValue": "ON"})]

    def test_optimistic_agrees_with_read_side(self, mods):
        """点「打开折叠」后，读侧在 TTL 内和 TTL 外都必须是 on（两侧同一方向）。"""
        api = _RecApi()
        ent = _sw(mods, {"mirror_left": {"value": 0},
                         "mirror_right": {"value": 0}}, api)
        assert ent.is_on is False          # 当前是展开的
        _call(ent.async_turn_on())
        assert ent.is_on is True           # 乐观窗口内立即显示「已折叠」
        # 车机真的执行完（折叠位回报 1 = 收起）→ TTL 过期后仍是 on，不会弹回
        ent.coordinator.data = {"vss": {"mirror_left": {"value": 1},
                                        "mirror_right": {"value": 1}}}
        ent._optimistic_until = 0.0
        assert ent.is_on is True


# ---------------------------------------------------------------------------
# ③ 两侧同向（源码级守护）
# ---------------------------------------------------------------------------

def _fold_block() -> str:
    """切出 `_send` 里 __RM_FOLD__ 分支的源码。"""
    src = (__import__("pathlib").Path(__file__).resolve().parent.parent
           / "custom_components" / "lixiang_auto" / "switch.py"
           ).read_text(encoding="utf-8")
    # ★ 读侧 is_on 里也有同名 elif → 必须从 `_send` 之后开始切，
    #   否则会切到读分支，让「写侧」断言空跑（第 15 轮踩过）。
    send_at = src.find("async def _send(self, level: int)")
    assert send_at != -1, "找不到 _send"
    start = src.find('elif self._control_type == "__RM_FOLD__":', send_at)
    assert start != -1, "找不到 __RM_FOLD__ 写入分支"
    end = src.find("elif self._control_type ==", start + 10)
    assert end != -1
    return src[start:end]


class TestSourceGuard:
    def test_write_side_fold_is_on(self):
        """写侧必须是「on → OFF（收起）」，不得再出现反向映射。"""
        block = _fold_block()
        assert '"OFF" if level != 0' in block, "收起分支丢失：写侧应发 OFF"
        assert '"ON" if level != 0' not in block, (
            "写侧反了：level != 0 时发 ON 会把后视镜**展开**")

    def test_write_side_comment_says_fold_is_on(self):
        """注释必须写「on = 收起」，与读侧口径一致。"""
        block = _fold_block()
        assert "on = 收起" in block, "写侧注释应标注 on = 收起（折叠）"

    def test_attribute_text_says_fold_is_on(self, mods):
        """属性里给车主看的文案必须与写侧一致（收起=OFF / 展开=ON）。"""
        ent = _sw(mods, {})
        attrs = ent.extra_state_attributes
        assert "收起" in attrs["cmd_data_协议"] and "OFF" in attrs["cmd_data_协议"]
        assert "on = 收起" in attrs["状态语义"]
        # 再核一遍：文案里 OFF 出现在「收起」之后、ON 出现在「展开」之后
        text = attrs["cmd_data_协议"]
        assert re.search(r"收起[^/]*OFF", text), text
        assert re.search(r"展开[^/]*ON", text), text
