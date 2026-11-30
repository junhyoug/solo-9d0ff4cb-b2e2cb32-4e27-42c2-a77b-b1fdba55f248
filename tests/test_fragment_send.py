"""IPv6 分片试发：乱序收齐、掉线补发、到点超时、重叠/越界失败、编号失效。"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

OLD_PREFIX = "2001:db8:1::/64"
NEW_PREFIX = "2001:db8:2::/64"
OLD_ADDR = "2001:db8:1::abcd"
NEW_ADDR = "2001:db8:2::1234"
FOREIGN_ADDR = "2001:db8:9::1"


def setup():
    r = client.post(
        "/setup",
        json={
            "old_prefix": OLD_PREFIX,
            "old_lease_seconds": 3600,
            "new_prefix": NEW_PREFIX,
            "new_lease_seconds": 7200,
        },
    )
    assert r.status_code == 200, r.text


def start(source=OLD_ADDR):
    r = client.post("/sends", json={"source": source})
    assert r.status_code == 201, r.text
    return r.json()["send_id"]


def frag(send_id, offset, length, last, expect_status=200):
    r = client.post(
        f"/sends/{send_id}/fragments",
        json={"offset": offset, "length": length, "last": last},
    )
    assert r.status_code == expect_status, r.text
    return r.json()


def get(send_id, expect_status=200):
    r = client.get(f"/sends/{send_id}")
    assert r.status_code == expect_status, r.text
    return r.json()


def advance(seconds):
    r = client.post("/time/advance", json={"seconds": seconds})
    assert r.status_code == 200, r.text


def test_01_out_of_order_last_first_then_missing_ranges():
    setup()
    sid = start()
    # 末片先到：包尾 3600，但 0..3000 未到，不能完成
    data = frag(sid, 3000, 600, True)
    assert data["delivered"] is True
    assert data["status"] == "collecting"
    assert data["total_length"] == 3600
    assert data["missing_ranges"] == [{"offset": 0, "length": 3000}]
    # 中间片先到，仍然缺偏移 0 起的一段
    data = frag(sid, 1200, 1200, False)
    assert data["missing_ranges"] == [
        {"offset": 0, "length": 1200},
        {"offset": 2400, "length": 600},
    ]
    # 首片到，补齐 0..1200；仍缺 2400..3000
    data = frag(sid, 0, 1200, False)
    assert data["status"] == "collecting"
    assert data["missing_ranges"] == [{"offset": 2400, "length": 600}]
    # 最后一块空洞补上，整包完成
    data = frag(sid, 2400, 600, False)
    assert data["status"] == "complete"
    assert data["total_length"] == 3600
    assert data["received_bytes"] == 3600
    assert data["missing_ranges"] == []
    assert data["completed_at"] == 0
    assert data["failure_reason"] is None
    # 完成后不再接受分片
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": 0, "length": 1200, "last": False}
    )
    assert r.status_code == 409 and r.json()["error"] == "send_not_collecting"


def test_02_offline_fragment_lost_and_resent_after_recovery():
    setup()
    sid = start()
    # 首片送达，计时开始
    data = frag(sid, 0, 1200, False)
    assert data["first_delivered_at"] == 0
    assert data["timeout_deadline"] == 60
    # 旧线上联掉线：后续提交全部丢失，但仍是同一笔试发
    client.put("/links/old/state", json={"online": False})
    data = frag(sid, 1200, 1200, False)
    assert data["delivered"] is False
    assert data["lost_reason"] == "uplink_offline"
    assert data["status"] == "collecting"
    assert data["lost_fragments"] == [
        {
            "offset": 1200,
            "length": 1200,
            "last": False,
            "attempts": 1,
            "first_lost_at": 0,
            "last_lost_at": 0,
            "last_reason": "uplink_offline",
        }
    ]
    data = frag(sid, 2400, 1200, True)
    assert data["delivered"] is False and data["lost_reason"] == "uplink_offline"
    # 丢片期间末片未送达：包尾未知，不列缺失范围，也不开始超时计时
    assert data["total_length"] is None
    assert data["missing_ranges"] is None
    assert [x["offset"] for x in data["lost_fragments"]] == [1200, 2400]
    # 恢复在线后用同样的偏移/长度/末片标记补发
    client.put("/links/old/state", json={"online": True})
    data = frag(sid, 1200, 1200, False)
    assert data["delivered"] is True
    assert [x["offset"] for x in data["lost_fragments"]] == [2400]
    data = frag(sid, 2400, 1200, True)
    assert data["delivered"] is True
    assert data["status"] == "complete"
    assert data["lost_fragments"] == []
    assert data["missing_ranges"] == []


def test_02b_resend_lost_endpoint_replays_all_missing_fragments():
    setup()
    sid = start()
    frag(sid, 0, 1200, False)
    client.put("/links/old/state", json={"online": False})
    frag(sid, 1200, 1200, False)
    frag(sid, 2400, 1200, True)
    # 仍未恢复时补发：仍丢失，次数累加
    r = client.post(f"/sends/{sid}/resend")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["resent_count"] == 2
    assert all(x["delivered"] is False for x in data["results"])
    assert {x["attempts"] for x in data["lost_fragments"]} == {2}
    # 恢复后一键补发：两片都送达并收齐
    client.put("/links/old/state", json={"online": True})
    data = client.post(f"/sends/{sid}/resend").json()
    assert data["resent_count"] == 2
    assert all(x["delivered"] is True for x in data["results"])
    assert data["status"] == "complete"
    assert data["received_bytes"] == 3600
    # 完成后不能再补发
    r = client.post(f"/sends/{sid}/resend")
    assert r.status_code == 409 and r.json()["error"] == "send_not_collecting"


def test_03_timeout_exactly_at_deadline():
    setup()
    sid = start()
    frag(sid, 0, 1000, False)  # 首片送达于 t=0，截止 t=60
    advance(59)
    data = get(sid)
    assert data["status"] == "collecting"
    assert data["remaining_seconds"] == 1
    assert data["missing_ranges"] is None  # 末片还没到，包尾未知
    advance(1)  # t=60，到截止同刻即超时
    data = get(sid)
    assert data["status"] == "timed_out"
    assert data["failure_reason"] == "reassembly_timeout"
    assert data["timeout_deadline"] == 60
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": 1000, "length": 500, "last": True}
    )
    assert r.status_code == 409 and r.json()["error"] == "send_not_collecting"


def test_03b_fragment_arriving_at_deadline_instant_is_too_late():
    setup()
    sid = start()
    frag(sid, 0, 1000, False)  # 截止 t=60
    advance(60)
    # 恰在截止同刻送达的补齐片也被拒：先判超时，再处理提交
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": 1000, "length": 500, "last": True}
    )
    assert r.status_code == 409 and r.json()["error"] == "send_not_collecting"
    data = get(sid)
    assert data["status"] == "timed_out"
    # 超时前一刻补齐则能完成
    sid2 = start()
    frag(sid2, 0, 1000, False)
    advance(59)
    data = frag(sid2, 1000, 500, True)
    assert data["status"] == "complete"


def test_04_timeout_counts_from_first_actual_delivery_not_creation():
    setup()
    sid = start()
    advance(100)  # 开单后 100 秒仍未送达任何片：不开始计时
    data = get(sid)
    assert data["status"] == "collecting"
    assert data["timeout_deadline"] is None
    assert data["remaining_seconds"] is None
    # 首片在 t=100 送达，截止为 t=160
    data = frag(sid, 0, 100, False)
    assert data["timeout_deadline"] == 160
    advance(59)
    assert get(sid)["status"] == "collecting"
    advance(1)
    assert get(sid)["status"] == "timed_out"


def test_05_overlap_fails_whole_packet():
    setup()
    sid = start()
    frag(sid, 0, 1000, False)
    data = frag(sid, 500, 1000, False)  # 与 [0,1000) 重叠
    assert data["delivered"] is True
    assert data["accepted"] is False
    assert data["status"] == "failed"
    assert data["failure_reason"] == "fragment_overlap"
    # 失败后不再接受分片
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": 1000, "length": 100, "last": True}
    )
    assert r.status_code == 409 and r.json()["error"] == "send_not_collecting"


def test_06_conflict_with_last_fragment_boundary_fails():
    setup()
    sid = start()
    frag(sid, 1000, 500, True)  # 末片划定包尾 1500
    data = frag(sid, 1400, 500, False)  # 超出包尾的普通分片
    assert data["delivered"] is True and data["accepted"] is False
    assert data["status"] == "failed"
    assert data["failure_reason"] == "fragment_conflict"
    assert get(sid)["failure_detail"]

    # 另一个末片划出不同包尾也算冲突
    sid2 = start()
    frag(sid2, 1000, 500, True)
    data = frag(sid2, 1000, 600, True)
    assert data["status"] == "failed"
    assert data["failure_reason"] == "fragment_conflict"

    # 末片比已送达分片更早结束：冲突
    sid3 = start()
    frag(sid3, 800, 800, False)  # 已覆盖到 1600
    data = frag(sid3, 1200, 100, True)  # 末片包尾 1300 < 1600
    assert data["status"] == "failed"
    assert data["failure_reason"] == "fragment_conflict"


def test_07_send_id_invalid_after_setup_and_reset():
    setup()
    sid = start()
    setup()  # 重新录入上联
    r = client.get(f"/sends/{sid}")
    assert r.status_code == 404 and r.json()["error"] == "send_not_found"
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": 0, "length": 10, "last": True}
    )
    assert r.status_code == 404

    sid = start()
    client.post("/reset")
    r = client.get(f"/sends/{sid}")
    assert r.status_code == 404 and r.json()["error"] == "send_not_found"
    # 重置后未初始化，开新试发被拒
    r = client.post("/sends", json={"source": OLD_ADDR})
    assert r.status_code == 409 and r.json()["error"] == "not_initialized"


def test_08_start_and_fragment_validation():
    setup()
    r = client.post("/sends", json={"source": FOREIGN_ADDR})
    assert r.status_code == 409 and r.json()["error"] == "no_matching_prefix"
    r = client.post("/sends", json={"source": "not-an-ip"})
    assert r.status_code == 409 and r.json()["error"] == "invalid_address"
    sid = start()
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": -1, "length": 10, "last": False}
    )
    assert r.status_code == 409 and r.json()["error"] == "invalid_fragment"
    r = client.post(
        f"/sends/{sid}/fragments", json={"offset": 0, "length": 0, "last": False}
    )
    assert r.status_code == 409 and r.json()["error"] == "invalid_fragment"
    r = client.get("/sends/does-not-exist")
    assert r.status_code == 404 and r.json()["error"] == "send_not_found"


def test_09_source_route_decides_delivery_for_each_prefix():
    setup()
    sid_old = start(OLD_ADDR)
    sid_new = start(NEW_ADDR)
    data = frag(sid_old, 0, 100, False)
    assert data["delivered"] is True
    advance(30)
    # 新线掉线只影响新源地址的试发
    client.put("/links/new/state", json={"online": False})
    data = frag(sid_old, 100, 100, False)
    assert data["delivered"] is True
    data = frag(sid_new, 0, 100, False)
    assert data["delivered"] is False and data["lost_reason"] == "uplink_offline"
    # 旧前缀（租约 3600s）在 t=3600 过期；旧源试发到 t=60 已超时
    advance(3571)
    assert get(sid_old)["status"] == "timed_out"
    sid_old2 = start(OLD_ADDR)
    data = frag(sid_old2, 0, 100, False)
    assert data["delivered"] is False and data["lost_reason"] == "prefix_expired"
    # 新线仍离线，且新源试发从未收到任何片：不开始超时计时
    data = frag(sid_new, 100, 100, False)
    assert data["delivered"] is False and data["lost_reason"] == "uplink_offline"
    assert data["status"] == "collecting" and data["timeout_deadline"] is None
