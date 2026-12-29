# -*- coding: utf-8
"""能力判定证据规则：表里没这个 tag ≠ 不支持（自检第 31 轮）。

背景
----
`capability_view._ability_denies()` 的原始实现是：

    if not ability.has(tag):
        level = ability.ability_level(tag)
        if level:              # ← 真值判断
            return True        # ⇒ 判「不支持」

而真实 `VehicleAbility.ability_level()` 对**未配置**的 tag 返回
`DEFAULT_ABILITY_LEVEL = 2`（vehicle_ability.py:290-306，那是「表里压根没提」
的哨兵值）。`2` 是真值 ⇒ 能力表里没提这个 tag 的功能，反而被判「不支持」——
正是本模块文档第一原则要防的失效（理想 ONE 座椅实体全被跳过）。

既有单测没抓到，是因为替身的 `ability_level` 对缺失 tag 返回 0，
与生产语义（返回 2）不一致。本文件用**复刻生产语义**的替身把这条锁住。

顺带补 `energy_excludes()` 的接线：它此前是死代码 —— `capability_view()`
收了 `energy_type` 参数却没用，纯电车油量停在「信号缺失」。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
_DEFAULT_ABILITY_LEVEL = 2          # 与 vehicle_ability.DEFAULT_ABILITY_LEVEL 一致


def _load():
    """按文件路径加载 `capability_view`（纯模块，不依赖 HA）。"""
    name = "lixiang_capability_view_evidence"
    spec = importlib.util.spec_from_file_location(
        name, _INTEG / "capability_view.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


cv = _load()


class ProductionAbility:
    """复刻 `VehicleAbility` 的真实语义（这就是当年漏掉的那部分）。"""

    available = True

    def __init__(self, tags=None):
        self._map = dict(tags or {})

    def has(self, tag):
        """tag 未配置 → False；tag=1 → False；tag>=2 → True。"""
        return self._map.get(tag, 0) >= 2

    def ability_level(self, tag):
        """★ 未配置的 tag 返回 2（DEFAULT_ABILITY_LEVEL 哨兵值）。"""
        return self._map.get(tag, _DEFAULT_ABILITY_LEVEL)

    def is_configured(self, tag):
        return tag in self._map


class LegacyAbility:
    """没有 `is_configured()` 的旧式替身（缺失 tag → level 0）。"""

    available = True

    def __init__(self, tags=None):
        self._tags = dict(tags or {})

    def has(self, tag):
        return bool(self._tags.get(tag))

    def ability_level(self, tag):
        return int(self._tags.get(tag) or 0)


class TestTagMissingIsNotUnsupported:
    def test_unconfigured_tag_is_not_unsupported(self):
        """★ 生产语义下「表里没提这个 tag」不得判不支持。"""
        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        ab = ProductionAbility(tags={})          # 表里没有 thirdLSeatSw
        items = {i.key: i for i in cv.capability_view(feats, vss={}, ability=ab)}
        assert items["third_row_seat"].status == cv.SIGNAL_MISSING
        assert items["third_row_seat"].unsupported is False

    def test_unconfigured_tag_with_signal_is_available(self):
        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        ab = ProductionAbility(tags={})
        items = {i.key: i for i in cv.capability_view(
            feats, vss={"thirdLSeatSw": {"value": 1}}, ability=ab)}
        assert items["third_row_seat"].status == cv.AVAILABLE

    def test_configured_but_level_1_is_unsupported(self):
        """配置里明确 value=1 ⇒ 真·无硬件 ⇒ 才判不支持。"""
        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        ab = ProductionAbility(tags={"thirdLSeatSw": 1})
        items = {i.key: i for i in cv.capability_view(feats, vss={}, ability=ab)}
        assert items["third_row_seat"].status == cv.UNSUPPORTED

    def test_configured_level_ge_2_without_signal_is_signal_missing(self):
        """有硬件只是这次没信号 ⇒ 信号缺失，不是不支持。"""
        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        ab = ProductionAbility(tags={"thirdLSeatSw": 3})
        items = {i.key: i for i in cv.capability_view(feats, vss={}, ability=ab)}
        assert items["third_row_seat"].status == cv.SIGNAL_MISSING

    def test_legacy_ability_without_is_configured(self):
        """没有 is_configured() 的对象仍按「只有明确 1 才算」处理。

        （旧式替身的 `has()` 是 `bool(level)`，表达不了「配置了但无硬件」，
          所以这里用显式 level 的两个类各自验证一遍。）
        """
        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        items = {i.key: i for i in cv.capability_view(
            feats, vss={}, ability=LegacyAbility(tags={}))}      # level 0
        assert items["third_row_seat"].status == cv.SIGNAL_MISSING

        class LegacyExplicitOne:
            available = True

            def has(self, tag):
                return False

            def ability_level(self, tag):
                return 1

        items = {i.key: i for i in cv.capability_view(
            feats, vss={}, ability=LegacyExplicitOne())}
        assert items["third_row_seat"].status == cv.UNSUPPORTED

    def test_ability_not_available_still_no_evidence(self):
        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        ab = ProductionAbility(tags={"thirdLSeatSw": 1})
        ab.available = False
        items = {i.key: i for i in cv.capability_view(feats, vss={}, ability=ab)}
        assert items["third_row_seat"].status == cv.SIGNAL_MISSING

    def test_raising_ability_does_not_crash_view(self):
        class Boom:
            available = True

            def has(self, tag):
                raise RuntimeError("boom")

        feats = [("third_row_seat", "三排座椅", ("thirdLSeatSw",))]
        items = {i.key: i for i in cv.capability_view(feats, vss={}, ability=Boom())}
        assert items["third_row_seat"].status == cv.SIGNAL_MISSING


class TestEnergyTypeWiredIn:
    """`energy_type` 不再是收了就丢的参数。"""

    _feats = [("fuel_level", "燃油量", ("fuelLevel",)),
              ("fuel_range", "燃油续航", ("fuelRange",))]

    def test_bev_is_unsupported(self):
        items = {i.key: i for i in cv.capability_view(
            self._feats, vss={}, energy_type="bev")}
        assert items["fuel_level"].status == cv.UNSUPPORTED
        assert items["fuel_range"].status == cv.UNSUPPORTED

    def test_reev_keeps_signal_missing(self):
        items = {i.key: i for i in cv.capability_view(
            self._feats, vss={}, energy_type="reev")}
        assert items["fuel_level"].status == cv.SIGNAL_MISSING

    def test_auto_default_keeps_signal_missing(self):
        items = {i.key: i for i in cv.capability_view(self._feats, vss={})}
        assert items["fuel_level"].status == cv.SIGNAL_MISSING

    def test_unavailable_wins_over_energy(self):
        items = {i.key: i for i in cv.capability_view(
            self._feats, vss={}, energy_type="bev", unavailable=True)}
        assert items["fuel_level"].status == cv.UNAVAILABLE
