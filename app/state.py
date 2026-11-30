"""IPv6 双上联演练的核心状态机。

模型约定
--------
* 两条上联：``old``（旧线）/ ``new``（新线），各持有一个 /64 前缀。
* 每条上联保存：前缀、租约有效截止时刻（valid_until，绝对虚拟时间）、
  首选截止时刻（preferred_until，绝对虚拟时间；0 表示非首选）、链路在线状态。
* 所有时刻都相对于一个可推进的虚拟时钟 ``now``，单位秒。
* 有效寿命 = valid_until - now（小于等于 0 即过期，撤下通告）。
* 首选寿命的生效值由当前状态动态计算，规则见 :meth:`LinkSnapshot.effective_preferred`。
"""

from __future__ import annotations

import ipaddress
import threading
from dataclasses import dataclass, field
from typing import Literal, Optional

LinkName = Literal["old", "new"]
LINK_NAMES: tuple[LinkName, ...] = ("old", "new")


class DrillError(Exception):
    """业务规则错误，携带稳定的 reason 码，由 API 层映射为 HTTP 409。"""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


def _parse_prefix(prefix: str) -> str:
    """校验并归一化一个 /64 IPv6 前缀，返回压缩后的 CIDR 字符串。"""
    try:
        net = ipaddress.ip_network(prefix, strict=False)
    except ValueError as exc:
        raise DrillError("invalid_prefix", f"非法 IPv6 前缀: {prefix!r}") from exc
    if net.version != 6:
        raise DrillError("invalid_prefix", f"仅支持 IPv6 前缀: {prefix!r}")
    if net.prefixlen != 64:
        raise DrillError(
            "invalid_prefix", f"演练要求 /64 前缀，收到 /{net.prefixlen}: {prefix!r}"
        )
    return str(net)


@dataclass
class Link:
    """一条上联的内部状态。"""

    name: LinkName
    prefix: str
    valid_until: float
    preferred_until: float
    online: bool

    def network(self) -> ipaddress.IPv6Network:
        return ipaddress.ip_network(self.prefix)  # type: ignore[return-value]

    def valid_remaining(self, now: float) -> int:
        """剩余有效寿命（秒），过期按 0 计。"""
        return max(0, int(self.valid_until - now))

    def stored_preferred_remaining(self, now: float) -> int:
        """记录中的首选寿命剩余；preferred_until=0 表示非首选。"""
        if self.preferred_until <= 0:
            return 0
        return max(0, int(self.preferred_until - now))

    def is_expired(self, now: float) -> bool:
        return now >= self.valid_until

    def effective_preferred_remaining(self, now: float, switched: bool) -> int:
        """生效的首选寿命（RA 实际通告值）。

        规则：
        1. 前缀过期 -> 撤下通告，无首选可言（返回 0）。
        2. 链路离线 -> 该前缀取消首选，通告首选寿命 0（有效寿命照常通告）。
        3. 切换后旧前缀被弃用（preferred_until 置 0），首选寿命恒为 0，
           续租也只延长有效期、不恢复首选。
        4. 其余情况取记录中的首选剩余寿命。
        """
        if self.is_expired(now):
            return 0
        if not self.online:
            return 0
        if switched and self.name == "old":
            return 0
        return self.stored_preferred_remaining(now)

    def is_preferred(self, now: float, switched: bool) -> bool:
        return self.effective_preferred_remaining(now, switched) > 0

    def snapshot(self, now: float, switched: bool) -> "LinkSnapshot":
        expired = self.is_expired(now)
        advertised = not expired
        valid_lifetime = 0 if expired else self.valid_remaining(now)
        preferred_lifetime = self.effective_preferred_remaining(now, switched)
        return LinkSnapshot(
            name=self.name,
            prefix=self.prefix,
            online=self.online,
            expired=expired,
            advertised=advertised,
            valid_until=self.valid_until,
            preferred_until=self.preferred_until,
            valid_lifetime=valid_lifetime,
            preferred_lifetime=preferred_lifetime,
            preferred=(preferred_lifetime > 0),
            switched=switched,
        )


@dataclass
class LinkSnapshot:
    """对外呈现的一条上联视图（全部字段可直接 JSON 序列化）。"""

    name: LinkName
    prefix: str
    online: bool
    expired: bool
    advertised: bool
    valid_until: float
    preferred_until: float
    valid_lifetime: int
    preferred_lifetime: int
    preferred: bool
    switched: bool


@dataclass
class SourceRoute:
    """指定源地址的选路结果。"""

    source: str
    uplink: Optional[LinkName]
    reachable: bool
    reason: Optional[str]
    detail: str


@dataclass
class DrillState:
    """演练全局状态：虚拟时钟 + 两条上联 + 切换标志。"""

    now: float = 0.0
    switched: bool = False
    initialized: bool = False
    links: dict[LinkName, Link] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # ---- 内部工具 -----------------------------------------------------

    def _require_initialized(self) -> None:
        if not self.initialized:
            raise DrillError("not_initialized", "尚未录入上联信息，请先调用 /setup")

    def _get(self, name: LinkName) -> Link:
        self._require_initialized()
        return self.links[name]

    # ---- 录入 / 重置 ---------------------------------------------------

    def setup(
        self,
        old_prefix: str,
        old_lease_seconds: int,
        new_prefix: str,
        new_lease_seconds: int,
    ) -> None:
        """录入两条上联。从旧线正常通告开始：

        * 旧线：在线、通告、首选寿命与有效寿命一致；
        * 新线：在线、已持有租约但尚未启用，preferred 寿命为 0，不参与首选。
        """
        if old_lease_seconds <= 0 or new_lease_seconds <= 0:
            raise DrillError("invalid_lease", "租约时长必须为正整数（秒）")
        old_net = _parse_prefix(old_prefix)
        new_net = _parse_prefix(new_prefix)
        if old_net == new_net:
            raise DrillError("duplicate_prefix", "两条上联的 /64 前缀不能相同")
        with self._lock:
            self.now = 0.0
            self.switched = False
            self.initialized = True
            self.links = {
                "old": Link(
                    name="old",
                    prefix=old_net,
                    valid_until=float(old_lease_seconds),
                    preferred_until=float(old_lease_seconds),
                    online=True,
                ),
                "new": Link(
                    name="new",
                    prefix=new_net,
                    valid_until=float(new_lease_seconds),
                    preferred_until=0.0,
                    online=True,
                ),
            }

    def reset(self) -> None:
        with self._lock:
            self.now = 0.0
            self.switched = False
            self.initialized = False
            self.links = {}

    # ---- 时间推进 ------------------------------------------------------

    def advance(self, seconds: int) -> float:
        if seconds < 0:
            raise DrillError("invalid_seconds", "推进时长不能为负")
        with self._lock:
            self._require_initialized()
            self.now += seconds
            return self.now

    # ---- 续租 ----------------------------------------------------------

    def renew(self, name: LinkName, seconds: int) -> LinkSnapshot:
        if seconds <= 0:
            raise DrillError("invalid_seconds", "续租时长必须为正整数（秒）")
        with self._lock:
            link = self._get(name)
            if link.is_expired(self.now):
                raise DrillError(
                    "lease_expired",
                    f"{name} 前缀 {link.prefix} 已过期撤下，不能再续租",
                )
            link.valid_until += seconds
            # preferred_until == 0 表示被弃用/未启用，续租不恢复首选；
            # 否则同步延长首选寿命。
            if link.preferred_until > 0:
                link.preferred_until += seconds
            return link.snapshot(self.now, self.switched)

    # ---- 链路状态 ------------------------------------------------------

    def set_online(self, name: LinkName, online: bool) -> LinkSnapshot:
        with self._lock:
            link = self._get(name)
            link.online = online
            return link.snapshot(self.now, self.switched)

    # ---- 切换 ----------------------------------------------------------

    def switch(self) -> dict:
        """执行切换，以生效瞬间的状态为准。

        新线离线或新前缀租约无效（未生效/已过期）则退回，
        原通告和选路保持不变。
        """
        with self._lock:
            self._require_initialized()
            new = self.links["new"]
            old = self.links["old"]
            if self.switched:
                raise DrillError("already_switched", "切换已完成，不能重复切换")
            if not new.online:
                raise DrillError(
                    "new_link_offline",
                    "切换失败：新线当前离线，维持原通告与选路不变",
                )
            if new.is_expired(self.now):
                raise DrillError(
                    "new_lease_invalid",
                    "切换失败：新前缀租约已过期，维持原通告与选路不变",
                )
            # 生效：新前缀成为首选（首选寿命 = 剩余有效寿命），
            # 旧前缀首选寿命归零（保留有效寿命至到期）。
            self.switched = True
            new.preferred_until = new.valid_until
            old.preferred_until = 0.0
            return {
                "success": True,
                "switched": True,
                "at": self.now,
                "preferred_prefix": new.prefix,
                "deprecated_prefix": old.prefix,
                "message": "切换生效：新前缀成为首选，旧前缀首选寿命归零",
            }

    # ---- 查询 ----------------------------------------------------------

    def advertised_prefixes(self) -> list[dict]:
        """当前 RA 通告的前缀及寿命（过期前缀已撤下，不在列表中）。"""
        with self._lock:
            self._require_initialized()
            result = []
            for name in LINK_NAMES:
                snap = self.links[name].snapshot(self.now, self.switched)
                if snap.advertised:
                    result.append(
                        {
                            "uplink": name,
                            "prefix": snap.prefix,
                            "preferred_lifetime": snap.preferred_lifetime,
                            "valid_lifetime": snap.valid_lifetime,
                            "preferred": snap.preferred,
                        }
                    )
            return result

    def link_snapshots(self) -> dict[LinkName, LinkSnapshot]:
        with self._lock:
            self._require_initialized()
            return {
                name: self.links[name].snapshot(self.now, self.switched)
                for name in LINK_NAMES
            }

    def route_source(self, source: str) -> SourceRoute:
        """源地址选路：只走自己所属前缀的上联；离线或前缀过期即不可达。"""
        try:
            addr = ipaddress.ip_address(source)
        except ValueError as exc:
            raise DrillError("invalid_address", f"非法 IPv6 源地址: {source!r}") from exc
        if addr.version != 6:
            raise DrillError("invalid_address", f"仅支持 IPv6 源地址: {source!r}")
        with self._lock:
            self._require_initialized()
            matched: Optional[tuple[LinkName, Link]] = None
            for name in LINK_NAMES:
                link = self.links[name]
                if addr in link.network():
                    matched = (name, link)
                    break
            if matched is None:
                return SourceRoute(
                    source=str(addr),
                    uplink=None,
                    reachable=False,
                    reason="no_matching_prefix",
                    detail="该源地址不属于任一已录入的 /64 前缀，无对应上联",
                )
            name, link = matched
            if not link.online:
                return SourceRoute(
                    source=str(addr),
                    uplink=name,
                    reachable=False,
                    reason="uplink_offline",
                    detail=f"源地址属于 {name} 上联 {link.prefix}，但该上联当前离线",
                )
            if link.is_expired(self.now):
                return SourceRoute(
                    source=str(addr),
                    uplink=name,
                    reachable=False,
                    reason="prefix_expired",
                    detail=f"源地址属于 {name} 上联 {link.prefix}，但该前缀已过期撤下",
                )
            return SourceRoute(
                source=str(addr),
                uplink=name,
                reachable=True,
                reason=None,
                detail=f"经 {name} 上联 {link.prefix} 转发",
            )


# 进程内单例（演练为单实例内存态；uvicorn 单 worker 部署）
state = DrillState()
