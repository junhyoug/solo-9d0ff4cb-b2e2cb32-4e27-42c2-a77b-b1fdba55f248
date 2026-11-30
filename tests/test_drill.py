"""端到端自测：通过 FastAPI TestClient 覆盖全部演练规则。

重点场景：
1. 初始化后旧线正常通告、新线不参与首选；
2. 切换失败（新线离线 / 新前缀过期）后原通告与选路照旧；
3. 切换成功后新前缀首选、旧前缀首选寿命归零，续租只延长有效期；
4. 旧线续租后掉线：续租生效，掉线后取消首选且旧源地址不可达；
5. 前缀到期撤下通告、源地址选路不可达；
6. 源地址只走自己的上联。
"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

OLD_PREFIX = "2001:db8:1::/64"
NEW_PREFIX = "2001:db8:2::/64"
OLD_ADDR = "2001:db8:1::abcd"
NEW_ADDR = "2001:db8:2::1234"
FOREIGN_ADDR = "2001:db8:9::1"


def setup(old_lease=3600, new_lease=7200):
    r = client.post(
        "/setup",
        json={
            "old_prefix": OLD_PREFIX,
            "old_lease_seconds": old_lease,
            "new_prefix": NEW_PREFIX,
            "new_lease_seconds": new_lease,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_01_initial_state_old_line_normal_advertisement():
    data = setup()
    assert data["now"] == 0 and data["switched"] is False
    adv = data["advertised_prefixes"]
    assert len(adv) == 2
    by_name = {p["uplink"]: p for p in adv}
    # 旧线正常通告且首选
    assert by_name["old"]["prefix"] == OLD_PREFIX
    assert by_name["old"]["preferred"] is True
    assert by_name["old"]["preferred_lifetime"] == 3600
    assert by_name["old"]["valid_lifetime"] == 3600
    # 新线已录入但不参与首选（preferred_lifetime=0，仍通告有效寿命）
    assert by_name["new"]["preferred"] is False
    assert by_name["new"]["preferred_lifetime"] == 0
    assert by_name["new"]["valid_lifetime"] == 7200
    # 源地址各走各的上联
    r = client.get("/status", params={"source": OLD_ADDR})
    sr = r.json()["source_route"]
    assert sr["reachable"] is True and sr["uplink"] == "old"
    r = client.get("/status", params={"source": NEW_ADDR})
    sr = r.json()["source_route"]
    assert sr["reachable"] is True and sr["uplink"] == "new"
    r = client.get("/status", params={"source": FOREIGN_ADDR})
    sr = r.json()["source_route"]
    assert sr["reachable"] is False and sr["reason"] == "no_matching_prefix"


def test_02_switch_fails_when_new_line_offline_and_everything_unchanged():
    setup()
    r = client.put("/links/new/state", json={"online": False})
    assert r.status_code == 200
    before = client.get("/status").json()
    r = client.post("/switch")
    assert r.status_code == 409
    assert r.json()["error"] == "new_link_offline"
    after = client.get("/status").json()
    # 原通告和选路照旧
    assert after["switched"] is False
    assert after["advertised_prefixes"] == before["advertised_prefixes"]
    sr = client.get("/status", params={"source": NEW_ADDR}).json()["source_route"]
    # 新线离线 -> 新源地址不可达
    assert sr["reachable"] is False and sr["reason"] == "uplink_offline"
    # 旧源地址仍走旧线
    sr = client.get("/status", params={"source": OLD_ADDR}).json()["source_route"]
    assert sr["reachable"] is True and sr["uplink"] == "old"
    # 恢复在线后可正常切换
    client.put("/links/new/state", json={"online": True})
    r = client.post("/switch")
    assert r.status_code == 200 and r.json()["success"] is True


def test_03_switch_fails_when_new_lease_expired():
    setup(old_lease=3600, new_lease=100)
    # 新前缀先过期，旧前缀仍有效
    client.post("/time/advance", json={"seconds": 200})
    r = client.post("/switch")
    assert r.status_code == 409
    assert r.json()["error"] == "new_lease_invalid"
    data = client.get("/status").json()
    assert data["switched"] is False
    # 新前缀已撤下通告，只剩旧前缀
    assert [p["uplink"] for p in data["advertised_prefixes"]] == ["old"]
    # 新源地址因前缀过期不可达
    sr = client.get("/status", params={"source": NEW_ADDR}).json()["source_route"]
    assert sr["reachable"] is False and sr["reason"] == "prefix_expired"
    # 过期前缀不能续租
    r = client.post("/links/new/renew", json={"seconds": 500})
    assert r.status_code == 409 and r.json()["error"] == "lease_expired"


def test_04_successful_switch_new_preferred_old_deprecated_renew_keeps_deprecated():
    setup()
    r = client.post("/switch")
    assert r.status_code == 200
    data = client.get("/status").json()
    by_name = {p["uplink"]: p for p in data["advertised_prefixes"]}
    # 新前缀成为首选
    assert by_name["new"]["preferred"] is True
    assert by_name["new"]["preferred_lifetime"] == by_name["new"]["valid_lifetime"] == 7200
    # 旧前缀首选寿命归零，仍在通告有效期
    assert by_name["old"]["preferred"] is False
    assert by_name["old"]["preferred_lifetime"] == 0
    assert by_name["old"]["valid_lifetime"] == 3600
    # 重复切换被拒绝
    r = client.post("/switch")
    assert r.status_code == 409 and r.json()["error"] == "already_switched"
    # 时间推进 600 秒
    client.post("/time/advance", json={"seconds": 600})
    # 旧前缀续租 1000 秒：只延长有效期，首选仍为 0
    r = client.post("/links/old/renew", json={"seconds": 1000})
    assert r.status_code == 200
    data = client.get("/status").json()
    old = data["links"]["old"]
    assert old["valid_lifetime"] == 3600 - 600 + 1000
    assert old["preferred_lifetime"] == 0
    # 新前缀续租同时延长首选寿命
    client.post("/links/new/renew", json={"seconds": 500})
    new = client.get("/status").json()["links"]["new"]
    assert new["valid_lifetime"] == 7200 - 600 + 500
    assert new["preferred_lifetime"] == new["valid_lifetime"]
    # 切换不改变源地址选路：旧地址仍走旧线、新地址仍走新线
    sr = client.get("/status", params={"source": OLD_ADDR}).json()["source_route"]
    assert sr["uplink"] == "old" and sr["reachable"] is True
    sr = client.get("/status", params={"source": NEW_ADDR}).json()["source_route"]
    assert sr["uplink"] == "new" and sr["reachable"] is True


def test_05_old_line_renew_then_go_offline():
    """需求指定场景：旧线续租后掉线。"""
    setup()
    # 旧线先正常续租 900 秒
    r = client.post("/links/old/renew", json={"seconds": 900})
    assert r.status_code == 200
    old = r.json()["link"]
    assert old["valid_lifetime"] == 4500 and old["preferred_lifetime"] == 4500
    # 旧线掉线
    r = client.put("/links/old/state", json={"online": False})
    assert r.status_code == 200
    data = client.get("/status").json()
    old = data["links"]["old"]
    # 离线后取消首选：首选寿命 0；前缀未过期仍通告有效寿命
    assert old["online"] is False
    assert old["preferred_lifetime"] == 0
    assert old["valid_lifetime"] == 4500
    assert old["advertised"] is True
    # 旧源地址不可达（上联离线）
    sr = client.get("/status", params={"source": OLD_ADDR}).json()["source_route"]
    assert sr["reachable"] is False and sr["reason"] == "uplink_offline"
    # 新线不受影响
    sr = client.get("/status", params={"source": NEW_ADDR}).json()["source_route"]
    assert sr["reachable"] is True and sr["uplink"] == "new"
    # 旧线恢复在线 -> 首选恢复（尚未切换，preferred_until 记录仍在）
    client.put("/links/old/state", json={"online": True})
    old = client.get("/status").json()["links"]["old"]
    assert old["preferred_lifetime"] == 4500 and old["preferred"] is True
    sr = client.get("/status", params={"source": OLD_ADDR}).json()["source_route"]
    assert sr["reachable"] is True


def test_06_expired_prefix_withdrawn_and_routing_unreachable():
    setup(old_lease=100, new_lease=7200)
    client.post("/time/advance", json={"seconds": 100})
    data = client.get("/status").json()
    # 旧前缀到期撤下通告
    assert [p["uplink"] for p in data["advertised_prefixes"]] == ["new"]
    old = data["links"]["old"]
    assert old["expired"] is True and old["advertised"] is False
    assert old["valid_lifetime"] == 0 and old["preferred_lifetime"] == 0
    # 旧源地址不可达（前缀过期）
    sr = client.get("/status", params={"source": OLD_ADDR}).json()["source_route"]
    assert sr["reachable"] is False and sr["reason"] == "prefix_expired"
    # 新线仍可达
    sr = client.get("/status", params={"source": NEW_ADDR}).json()["source_route"]
    assert sr["reachable"] is True


def test_07_offline_cancels_preferred_but_valid_lifetime_keeps_advertising():
    """切换后新线短暂离线：取消首选但不撤通告，恢复后重新首选。"""
    setup()
    client.post("/switch")
    client.put("/links/new/state", json={"online": False})
    new = client.get("/status").json()["links"]["new"]
    assert new["preferred_lifetime"] == 0
    assert new["advertised"] is True and new["valid_lifetime"] > 0
    # 离线期间新源不可达
    sr = client.get("/status", params={"source": NEW_ADDR}).json()["source_route"]
    assert sr["reachable"] is False and sr["reason"] == "uplink_offline"
    client.put("/links/new/state", json={"online": True})
    new = client.get("/status").json()["links"]["new"]
    assert new["preferred"] is True and new["preferred_lifetime"] == new["valid_lifetime"]


def test_08_input_validation():
    client.post("/reset")
    # 未初始化
    r = client.get("/status")
    assert r.status_code == 200 and r.json()["initialized"] is False
    r = client.post("/switch")
    assert r.status_code == 409 and r.json()["error"] == "not_initialized"
    # 非 /64 前缀
    r = client.post(
        "/setup",
        json={
            "old_prefix": "2001:db8:1::/48",
            "old_lease_seconds": 100,
            "new_prefix": NEW_PREFIX,
            "new_lease_seconds": 200,
        },
    )
    assert r.status_code == 409 and r.json()["error"] == "invalid_prefix"
    # 非法源地址
    setup()
    r = client.get("/status", params={"source": "not-an-ip"})
    assert r.status_code == 409 and r.json()["error"] == "invalid_address"


def test_09_lifetimes_count_down_with_virtual_clock():
    setup()
    client.post("/time/advance", json={"seconds": 1234})
    data = client.get("/status").json()
    assert data["now"] == 1234
    assert data["links"]["old"]["valid_lifetime"] == 3600 - 1234
    assert data["links"]["new"]["valid_lifetime"] == 7200 - 1234
