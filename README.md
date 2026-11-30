# 园区 IPv6 双上联切换演练（单网段）

园区更换 IPv6 上联的演练服务：旧线、新线各持有一个 `/64` 前缀，新连接走新线、
仍用旧地址的连接留在旧线。基于 FastAPI 实现，时间为**可推进的虚拟时钟**，
状态保存在进程内存，适合在 `/docs` 页面手工演练。

## 模型与规则

| 概念 | 说明 |
| --- | --- |
| 上联 | 固定两条：`old`（旧线）、`new`（新线），各一个 `/64` 前缀 |
| 租约 | 录入时给出有效时长（虚拟秒），内部以绝对截止时刻 `valid_until` 保存 |
| 有效寿命 valid lifetime | `valid_until - now`，归零即前缀过期、**撤下通告** |
| 首选寿命 preferred lifetime | RA 实际通告值，按下方规则动态计算 |
| 链路状态 | `online` 可随时切换；离线后其前缀**取消首选**（首选寿命通告 0），但未过期仍通告有效寿命 |
| 选路 | 源地址属于哪个前缀就只走对应上联；上联离线或前缀过期即报不可达 |

### 通告与首选寿命规则

1. **初始状态**：旧线在线、正常通告且为首选（首选=有效寿命）；新线已录入租约但不参与首选（首选寿命 0）。
2. **切换（`POST /switch`）以生效瞬间的状态为准**：新线离线或新前缀租约已过期则失败退回，原通告和选路完全不变（HTTP 409，带 `error` 原因码）。
3. **切换成功**：新前缀成为首选（首选寿命取剩余有效寿命）；旧前缀首选寿命归零（deprecated），有效寿命内继续通告。
4. **续租**：只能在到期前进行；延长有效寿命。首选中的前缀同步延长首选寿命；已弃用（首选寿命为 0）的前缀续租**只延长有效期，不恢复首选**。已过期前缀拒绝续租。
5. **上联离线**：其前缀取消首选（通告首选寿命 0），有效寿命照常通告；恢复在线后，只要首选截止记录仍有效即恢复首选（切换后的旧前缀除外，永久弃用）。
6. **前缀到期**：撤下通告，不再出现在 `advertised_prefixes` 中；属于该前缀的源地址选路返回 `prefix_expired` 不可达。
7. **源地址选路与通告偏好解耦**：切换不改变源地址归属，旧地址永远走旧线、新地址永远走新线；仅在对应上联离线或前缀过期时不可达。

## 接口

| 方法/路径 | 作用 |
| --- | --- |
| `POST /setup` | 录入两条上联的 `/64` 前缀与租约时长（同时重置演练，从旧线正常通告开始） |
| `POST /time/advance` | 推进虚拟时钟（秒） |
| `POST /links/{old|new}/renew` | 到期前续租 |
| `PUT /links/{old|new}/state` | 更改链路在线/离线状态 |
| `POST /switch` | 执行切换；失败返回 409 且状态不变 |
| `GET /status?source=<IPv6>` | 一次返回当前通告前缀及寿命；带 `source` 时同时返回该源地址出口选路 |
| `POST /reset` | 清空演练状态 |
| `GET /docs` | Swagger UI 交互演示（根路径 `/` 自动跳转） |

## Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

## 本地无 Docker 时的运行方式

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

## 自测

```bash
pip install -r requirements.txt pytest httpx
pytest -v
```

覆盖：初始通告、切换失败（新线离线 / 新租约过期）、切换成功后的首选与弃用、
旧线续租后掉线、到期撤通告、源地址选路、输入校验、虚拟时钟寿命倒计时，共 9 个用例。

## 推荐演示脚本（/docs 或 curl）

1. `POST /setup`：旧前缀 `2001:db8:1::/64` 租约 3600s，新前缀 `2001:db8:2::/64` 租约 7200s。
2. `GET /status?source=2001:db8:1::1234`：旧前缀首选，旧源地址经 old 上联可达。
3. `PUT /links/new/state` `{"online": false}` 后 `POST /switch`：409 `new_link_offline`，通告不变。
4. 恢复新线在线，`POST /switch`：新前缀首选、旧前缀首选寿命 0。
5. `POST /time/advance` 600s 后 `POST /links/old/renew` 1000s：旧前缀有效寿命延长、首选仍为 0。
6. `PUT /links/old/state` `{"online": false}`：旧前缀取消首选，旧源地址选路 `uplink_offline` 不可达。
7. 再 `POST /time/advance` 越过旧前缀有效期：旧前缀撤下通告，选路变为 `prefix_expired`。
