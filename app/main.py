"""FastAPI 接口层：园区 IPv6 双上联切换演练（单网段）。

时间为可推进的虚拟时钟，全部状态保存在进程内存中。
启动后访问 /docs 可交互演示。
"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .state import DrillError, LinkName, state

app = FastAPI(
    title="园区 IPv6 双上联切换演练（单网段）",
    version="1.1.0",
    description=(
        "录入旧线/新线两条上联的 /64 前缀、租约截止与链路状态，"
        "从旧线正常通告开始；支持推进虚拟时间、续租、改链路状态、执行切换，"
        "并查询当前 RA 通告前缀/寿命与指定源地址的出口选路。\n\n"
        "**IPv6 分片试发**：用源地址开一笔试发，逐片提交字节偏移/长度/末片标记；"
        "收端从首片实际送达起等待 60 虚拟秒，到截止同刻仍未收齐即超时；"
        "末片先到也要等齐从偏移 0 到包尾的字节；送达分片重叠或与末片划定的包尾"
        "冲突则整包失败；上联掉线时丢失的片按同一片参数补发。"
    ),
)


class SetupRequest(BaseModel):
    old_prefix: str = Field(..., description="旧线上联的 /64 IPv6 前缀", examples=["2001:db8:1::/64"])
    old_lease_seconds: int = Field(..., gt=0, description="旧前缀租约有效时长（虚拟秒，从 0 时刻起）", examples=[3600])
    new_prefix: str = Field(..., description="新线上联的 /64 IPv6 前缀", examples=["2001:db8:2::/64"])
    new_lease_seconds: int = Field(..., gt=0, description="新前缀租约有效时长（虚拟秒，从 0 时刻起）", examples=[7200])


class AdvanceRequest(BaseModel):
    seconds: int = Field(..., ge=0, description="推进的虚拟秒数")


class RenewRequest(BaseModel):
    seconds: int = Field(..., gt=0, description="续租秒数，只延长有效期（首选寿命按规则处理）")


class LinkStateRequest(BaseModel):
    online: bool = Field(..., description="true=在线，false=离线")


class StartSendRequest(BaseModel):
    source: str = Field(
        ...,
        description="发起试发的 IPv6 源地址，必须属于已录入的某个 /64 前缀",
        examples=["2001:db8:1::abcd"],
    )


class FragmentRequest(BaseModel):
    offset: int = Field(..., description="该片在整包中的字节偏移（≥0）", examples=[0])
    length: int = Field(..., description="该片的字节长度（>0）", examples=[1200])
    last: bool = Field(..., description="是否为末片（末片决定整包包尾）", examples=[False])


@app.exception_handler(DrillError)
async def drill_error_handler(_request, exc: DrillError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.http_status,
        content={"error": exc.reason, "message": exc.message},
    )


def _snapshot_dict(name: LinkName) -> dict:
    return state.link_snapshots()[name].__dict__.copy()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.post("/setup", tags=["初始化"], summary="录入两条上联（重置演练，从旧线正常通告开始）")
def setup(req: SetupRequest) -> dict:
    state.setup(
        old_prefix=req.old_prefix,
        old_lease_seconds=req.old_lease_seconds,
        new_prefix=req.new_prefix,
        new_lease_seconds=req.new_lease_seconds,
    )
    return status(None)


@app.post("/time/advance", tags=["虚拟时钟"], summary="推进虚拟时间")
def advance_time(req: AdvanceRequest) -> dict:
    now = state.advance(req.seconds)
    return {"now": now, "advanced_seconds": req.seconds, **status(None)}


@app.post("/links/{name}/renew", tags=["上联管理"], summary="续租：到期前延长有效期")
def renew_link(name: LinkName, req: RenewRequest) -> dict:
    snap = state.renew(name, req.seconds)
    return {"renewed": name, "renew_seconds": req.seconds, "link": snap.__dict__, **status(None)}


@app.put("/links/{name}/state", tags=["上联管理"], summary="更改链路在线/离线状态")
def change_link_state(name: LinkName, req: LinkStateRequest) -> dict:
    snap = state.set_online(name, req.online)
    return {"changed": name, "online": req.online, "link": snap.__dict__, **status(None)}


@app.post("/switch", tags=["切换"], summary="执行上联切换（以生效瞬间状态为准，失败则原样退回）")
def switch_uplinks() -> dict:
    result = state.switch()
    return {**result, **status(None)}


@app.get("/status", tags=["查询"], summary="一次返回当前通告前缀/寿命及（可选）指定源地址的出口")
def status(
    source: Optional[str] = Query(
        default=None,
        description="可选：要查询出口的 IPv6 源地址，例如 2001:db8:1::1234",
    ),
) -> dict:
    payload: dict = {
        "now": state.now,
        "switched": state.switched,
        "initialized": state.initialized,
        "advertised_prefixes": state.advertised_prefixes() if state.initialized else [],
        "links": (
            {name: snap.__dict__ for name, snap in state.link_snapshots().items()}
            if state.initialized
            else {}
        ),
    }
    if source is not None:
        route = state.route_source(source)
        payload["source_route"] = route.__dict__
    return payload


@app.post("/reset", tags=["初始化"], summary="清空演练状态（原试发编号失效）")
def reset() -> dict:
    state.reset()
    return {"reset": True, "initialized": False, "now": 0, "switched": False}


# ---- IPv6 分片试发 -----------------------------------------------------


@app.post(
    "/sends",
    status_code=201,
    tags=["分片试发"],
    summary="用源地址开一笔分片试发",
)
def start_send(req: StartSendRequest) -> dict:
    send = state.start_fragment_send(req.source)
    return state.send_view(send)


@app.post(
    "/sends/{send_id}/fragments",
    tags=["分片试发"],
    summary="提交一片（按提交时源地址选路；掉线的片恢复后原样补发）",
)
def submit_fragment(send_id: str, req: FragmentRequest) -> dict:
    delivered, lost_reason, accepted, send = state.submit_fragment(
        send_id, req.offset, req.length, req.last
    )
    return {
        "send_id": send_id,
        "submitted": {
            "offset": req.offset,
            "length": req.length,
            "last": req.last,
        },
        "delivered": delivered,
        "lost_reason": lost_reason,
        "accepted": accepted,
        **state.send_view(send),
    }


@app.post(
    "/sends/{send_id}/resend",
    tags=["分片试发"],
    summary="把该试发记录中丢失的片按原偏移/长度/末片标记全部补发",
)
def resend_lost(send_id: str) -> dict:
    results, send = state.resend_lost_fragments(send_id)
    return {
        "send_id": send_id,
        "resent_count": len(results),
        "results": results,
        **state.send_view(send),
    }


@app.get(
    "/sends/{send_id}",
    tags=["分片试发"],
    summary="按试发编号查询重组状态、缺失范围与失败/超时原因",
)
def get_send(send_id: str) -> dict:
    return state.send_view(state.get_fragment_send(send_id))
