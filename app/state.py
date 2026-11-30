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
import uuid
from dataclasses import dataclass, field
from typing import Literal, Optional

LinkName = Literal["old", "new"]
LINK_NAMES: tuple[LinkName, ...] = ("old", "new")

#: 分片试发：收端从首片实际送达起等待的虚拟秒数。
FRAGMENT_TIMEOUT_SECONDS = 60

#: 试发生命周期状态。
SEND_COLLECTING = "collecting"
SEND_COMPLETE = "complete"
SEND_FAILED = "failed"
SEND_TIMED_OUT = "timed_out"


class DrillError(Exception):
    """业务规则错误，携带稳定的 reason 码，由 API 层映射为 HTTP 409/404。"""

    def __init__(self, reason: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.http_status = http_status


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


def _parse_address(source: str) -> ipaddress.IPv6Address:
    """校验并解析一个 IPv6 地址。"""
    try:
        addr = ipaddress.ip_address(source)
    except ValueError as exc:
        raise DrillError("invalid_address", f"非法 IPv6 源地址: {source!r}") from exc
    if addr.version != 6:
        raise DrillError("invalid_address", f"仅支持 IPv6 源地址: {source!r}")
    return addr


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
class LostFragment:
    """一次未送达的分片提交（上联离线/前缀过期），需在恢复后补发。"""

    offset: int
    length: int
    is_last: bool
    attempts: int = 1
    first_lost_at: float = 0.0
    last_lost_at: float = 0.0
    last_reason: Optional[str] = None


@dataclass
class FragmentSend:
    """一笔 IPv6 分片试发在收端的重组状态。"""

    send_id: str
    source: str
    uplink: Optional[LinkName]
    created_at: float
    status: str = SEND_COLLECTING
    first_delivered_at: Optional[float] = None
    completed_at: Optional[float] = None
    delivered: list[dict] = field(default_factory=list)
    last_fragment: Optional[tuple[int, int]] = None
    lost_attempts: list[LostFragment] = field(default_factory=list)
    failure_reason: Optional[str] = None
    failure_detail: Optional[str] = None

    @property
    def deadline(self) -> Optional[float]:
        """超时截止时刻：第一片实际送达后 60 虚拟秒；尚未收到任何片则为 None。"""
        if self.first_delivered_at is None:
            return None
        return self.first_delivered_at + FRAGMENT_TIMEOUT_SECONDS


@dataclass
class DrillState:
    """演练全局状态：虚拟时钟 + 两条上联 + 切换标志 + 分片试发记录。"""

    now: float = 0.0
    switched: bool = False
    initialized: bool = False
    links: dict[LinkName, Link] = field(default_factory=dict)
    sends: dict[str, FragmentSend] = field(default_factory=dict)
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
            # 重新录入上联即作废此前所有试发编号。
            self.sends = {}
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
            # 重置后原有试发编号全部失效。
            self.sends = {}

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
        addr = _parse_address(source)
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

    # ---- IPv6 分片试发 -------------------------------------------------

    def _expire_sends(self) -> None:
        """把所有已过截止时刻、仍未收齐的试发置为超时（截止同刻即超时）。"""
        for send in self.sends.values():
            if (
                send.status == SEND_COLLECTING
                and send.first_delivered_at is not None
                and self.now >= send.first_delivered_at + FRAGMENT_TIMEOUT_SECONDS
            ):
                send.status = SEND_TIMED_OUT
                send.failure_reason = "reassembly_timeout"
                send.failure_detail = (
                    f"第一片于虚拟时刻 {send.first_delivered_at:g} 送达，"
                    f"等待 {FRAGMENT_TIMEOUT_SECONDS} 虚拟秒后仍未收齐，"
                    f"在截止时刻 {send.deadline:g} 超时"
                )

    def _get_send(self, send_id: str) -> FragmentSend:
        # 先查编号：重置或重录上联后记录已清空，编号一律视为不存在。
        send = self.sends.get(send_id)
        if send is None:
            raise DrillError(
                "send_not_found",
                f"试发编号 {send_id!r} 不存在（重录上联或重置后原编号失效）",
                http_status=404,
            )
        self._require_initialized()
        self._expire_sends()
        return send

    def start_fragment_send(self, source: str) -> FragmentSend:
        """用源地址开一笔试发；选路只用于决定后续每片能否送达。"""
        addr = _parse_address(source)
        with self._lock:
            self._require_initialized()
            self._expire_sends()
            route = self.route_source(str(addr))
            if route.uplink is None:
                raise DrillError(
                    "no_matching_prefix",
                    f"源地址 {addr} 不属于任一已录入的 /64 前缀，无法发起试发",
                )
            send = FragmentSend(
                send_id=uuid.uuid4().hex[:12],
                source=str(addr),
                uplink=route.uplink,
                created_at=self.now,
            )
            self.sends[send.send_id] = send
            return send

    @staticmethod
    def _ranges(send: FragmentSend) -> list[tuple[int, int]]:
        return sorted((f["offset"], f["offset"] + f["length"]) for f in send.delivered)

    @staticmethod
    def _covered_end(send: FragmentSend) -> int:
        """从偏移 0 起连续覆盖到的字节位置（无重叠已保证）。"""
        end = 0
        for start, stop in DrillState._ranges(send):
            if start > end:
                break
            end = max(end, stop)
        return end

    @classmethod
    def _missing_ranges(cls, send: FragmentSend) -> Optional[list[dict]]:
        """按末片划定的包尾列出缺口；末片未到则范围未知（返回 None）。"""
        if send.last_fragment is None:
            return None
        total = send.last_fragment[0] + send.last_fragment[1]
        missing: list[dict] = []
        pos = 0
        for start, stop in cls._ranges(send):
            start, stop = min(start, total), min(stop, total)
            if stop <= pos:
                continue
            if start > pos:
                missing.append({"offset": pos, "length": start - pos})
            pos = max(pos, stop)
            if pos >= total:
                break
        if pos < total:
            missing.append({"offset": pos, "length": total - pos})
        return missing

    def _fail_send(self, send: FragmentSend, reason: str, detail: str) -> None:
        send.status = SEND_FAILED
        send.failure_reason = reason
        send.failure_detail = detail

    def submit_fragment(
        self,
        send_id: str,
        offset: int,
        length: int,
        last: bool,
    ) -> tuple[bool, Optional[str], bool, FragmentSend]:
        """提交一片，按提交时的源地址选路模拟是否送达。

        返回 ``(delivered, lost_reason, accepted, send)``：
        * ``delivered``：这一片是否实际到达收端（掉线的片为 False）；
        * ``accepted``：到达的片是否被重组收下（与已收范围冲突时为 False，
          此时整包已 ``failed``）；
        * 未送达的片记入待补发列表，恢复上联后用同样的偏移/长度/末片标记
          重新提交即可补发。
        """
        if offset < 0 or length <= 0:
            raise DrillError("invalid_fragment", "分片偏移不能为负、长度必须为正")
        with self._lock:
            send = self._get_send(send_id)
            if send.status != SEND_COLLECTING:
                raise DrillError(
                    "send_not_collecting",
                    f"试发 {send_id} 当前状态为 {send.status}，不能再提交分片",
                    http_status=409,
                )
            route = self.route_source(send.source)
            if not route.reachable:
                key = (offset, length, last)
                lost = next(
                    (x for x in send.lost_attempts if (x.offset, x.length, x.is_last) == key),
                    None,
                )
                if lost is None:
                    lost = LostFragment(
                        offset=offset,
                        length=length,
                        is_last=last,
                        first_lost_at=self.now,
                    )
                    send.lost_attempts.append(lost)
                else:
                    lost.attempts += 1
                lost.last_lost_at = self.now
                lost.last_reason = route.reason
                return False, route.reason, False, send

            # ---- 送达：检查重叠与末片边界冲突 -------------------------
            total = (
                send.last_fragment[0] + send.last_fragment[1]
                if send.last_fragment is not None
                else None
            )
            # 先判与末片划定的范围冲突，再判分片间重叠。
            conflict: Optional[tuple[str, str]] = None
            if last and send.last_fragment is not None:
                conflict = (
                    "fragment_conflict",
                    f"已由末片 {send.last_fragment[0]}+{send.last_fragment[1]} "
                    f"划定包尾 {total}，又收到另一末片 {offset}+{length}",
                )
            elif total is not None and offset + length > total:
                conflict = (
                    "fragment_conflict",
                    f"分片 [{offset}, {offset + length}) 超出末片划定的包尾 {total}",
                )
            elif last:
                # 新末片可能比已送达分片更早结束，同样与既有范围冲突。
                for existing in send.delivered:
                    if existing["offset"] + existing["length"] > offset + length:
                        conflict = (
                            "fragment_conflict",
                            f"末片 [{offset}, {offset + length}) 早于已送达分片 "
                            f"[{existing['offset']}, "
                            f"{existing['offset'] + existing['length']}) 的包尾",
                        )
                        break
            if conflict is None:
                for existing in send.delivered:
                    estart, estop = existing["offset"], existing["offset"] + existing["length"]
                    if offset < estop and estart < offset + length:
                        conflict = (
                            "fragment_overlap",
                            f"分片 [{offset}, {offset + length}) 与已送达分片 "
                            f"[{estart}, {estop}) 重叠",
                        )
                        break

            if conflict is not None:
                self._fail_send(send, conflict[0], conflict[1])
                return True, None, False, send

            # ---- 正常收下 ---------------------------------------------
            send.delivered.append(
                {
                    "offset": offset,
                    "length": length,
                    "last": last,
                    "delivered_at": self.now,
                }
            )
            send.lost_attempts = [
                x
                for x in send.lost_attempts
                if (x.offset, x.length, x.is_last) != (offset, length, last)
            ]
            if send.first_delivered_at is None:
                send.first_delivered_at = self.now
            if last:
                send.last_fragment = (offset, length)
                total = offset + length
            # 只有从偏移 0 到包尾连续覆盖才算收齐（空洞由缺失区间保留）。
            if total is not None and self._covered_end(send) >= total:
                send.status = SEND_COMPLETE
                send.completed_at = self.now
            return True, None, True, send

    def resend_lost_fragments(
        self, send_id: str
    ) -> tuple[list[dict], FragmentSend]:
        """按记录中的偏移/长度/末片标记，依次补发所有丢失的片。

        每片仍按补发时的源地址选路；仍未恢复则保持丢失并累加尝试次数。
        一旦整包收齐、失败或超时即停止后续补发。
        """
        with self._lock:
            send = self._get_send(send_id)
            if send.status != SEND_COLLECTING:
                raise DrillError(
                    "send_not_collecting",
                    f"试发 {send_id} 当前状态为 {send.status}，不能补发",
                    http_status=409,
                )
            batch = [
                (x.offset, x.length, x.is_last)
                for x in sorted(
                    send.lost_attempts,
                    key=lambda x: (x.offset, x.length, x.is_last),
                )
            ]
            results: list[dict] = []
            for offset, length, last in batch:
                delivered, lost_reason, accepted, send = self.submit_fragment(
                    send_id, offset, length, last
                )
                results.append(
                    {
                        "offset": offset,
                        "length": length,
                        "last": last,
                        "delivered": delivered,
                        "lost_reason": lost_reason,
                        "accepted": accepted,
                    }
                )
                if send.status != SEND_COLLECTING:
                    break
            return results, send

    def get_fragment_send(self, send_id: str) -> FragmentSend:
        with self._lock:
            return self._get_send(send_id)

    def send_view(self, send: FragmentSend) -> dict:
        """对外呈现一笔试发的重组状态。"""
        with self._lock:
            self._expire_sends()
            total = (
                send.last_fragment[0] + send.last_fragment[1]
                if send.last_fragment is not None
                else None
            )
            missing = self._missing_ranges(send) if send.status != SEND_COMPLETE else []
            received = sum(f["length"] for f in send.delivered)
            remaining = (
                max(0.0, send.deadline - self.now)
                if send.status == SEND_COLLECTING and send.deadline is not None
                else None
            )

            def num(value: Optional[float]):
                if value is None:
                    return None
                return int(value) if float(value).is_integer() else value

            return {
                "send_id": send.send_id,
                "source": send.source,
                "uplink": send.uplink,
                "status": send.status,
                "created_at": num(send.created_at),
                "first_delivered_at": num(send.first_delivered_at),
                "timeout_deadline": num(send.deadline),
                "remaining_seconds": num(remaining),
                "completed_at": num(send.completed_at),
                "total_length": total,
                "received_bytes": received,
                "fragment_count": len(send.delivered),
                "last_fragment": (
                    {"offset": send.last_fragment[0], "length": send.last_fragment[1]}
                    if send.last_fragment is not None
                    else None
                ),
                "delivered_fragments": [
                    dict(f) for f in sorted(send.delivered, key=lambda f: f["offset"])
                ],
                "missing_ranges": missing,
                "lost_fragments": [
                    {
                        "offset": x.offset,
                        "length": x.length,
                        "last": x.is_last,
                        "attempts": x.attempts,
                        "first_lost_at": num(x.first_lost_at),
                        "last_lost_at": num(x.last_lost_at),
                        "last_reason": x.last_reason,
                    }
                    for x in sorted(
                        send.lost_attempts, key=lambda x: (x.offset, x.length)
                    )
                ],
                "failure_reason": send.failure_reason,
                "failure_detail": send.failure_detail,
            }


# 进程内单例（演练为单实例内存态；uvicorn 单 worker 部署）
state = DrillState()
