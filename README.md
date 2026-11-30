# 园区 IPv6 双上联切换演练（单网段）

园区更换 IPv6 上联的演练服务：旧线、新线各持有一个 `/64` 前缀，新连接走新线、
仍用旧地址的连接留在旧线。基于 FastAPI 实现，时间为**可推进的虚拟时钟**，
状态保存在进程内存，适合在 `/docs` 页面手工演练。

另含 **IPv6 分片试发**：用源地址开一笔试发，逐片提交字节偏移/长度/末片标记，
按提交时的源地址选路模拟每片是否送达，验证上联迁移演练中“哪些分片没到、
整包还能不能拼齐”。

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
| `POST /reset` | 清空演练状态（原试发编号失效） |
| `POST /sends` | 用源地址开一笔 IPv6 分片试发，返回试发编号 |
| `POST /sends/{id}/fragments` | 提交一片：`offset`、`length`、`last`；返回是否送达及重组状态 |
| `POST /sends/{id}/resend` | 按记录原样补发所有丢失的片（仍按补发时选路判定） |
| `GET /sends/{id}` | 按试发编号查询重组状态、缺失字节范围与失败/超时原因 |
| `GET /docs` | Swagger UI 交互演示（根路径 `/` 自动跳转） |

## IPv6 分片试发规则

| 规则 | 说明 |
| --- | --- |
| 开单 | `POST /sends` 用源地址开试发；源地址不属于任一已录入 `/64` 前缀则拒绝 |
| 逐片选路 | 每片按**提交时**该源地址的选路模拟送达：上联离线 / 前缀过期即丢片 |
| 丢片补发 | 丢片不改状态、不占字节，记入 `lost_fragments`（含偏移/长度/末片/次数）；上联恢复后用同样的偏移、长度、末片标记重新提交即补发成功，也可 `POST /sends/{id}/resend` 一键按原参数补发 |
| 超时 | 收端从**首片实际送达**的虚拟时刻起等 60 秒；到截止同刻（`now >= 首片送达时刻+60`）仍未收齐即 `timed_out`。从未收到任何片则不开始计时 |
| 末片先到 | 末片决定包尾 `offset+length`；仅末片先到不算完成，必须等齐从偏移 0 到包尾的连续字节 |
| 重叠冲突 | 送达的分片与已送达分片重叠 → `fragment_overlap`；新末片与已固化包尾不同、普通片越过包尾、末片早于已送达范围 → `fragment_conflict`，整包直接 `failed` |
| 缺失范围 | 末片已到但未收齐时，`missing_ranges` 列出尚未收到的字节区间；末片未到时为 `null`（包尾未知） |
| 编号失效 | 重新录入上联（`POST /setup`）或 `POST /reset` 后，原试发编号一律 404 `send_not_found` |

试发状态：`collecting`（重组中）/ `complete`（已收齐）/ `failed`（重叠或越界）/
`timed_out`（到点未收齐）；后三者不再接受新分片（409 `send_not_collecting`）。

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
旧线续租后掉线、到期撤通告、源地址选路、输入校验、虚拟时钟寿命倒计时（9 个）；
以及分片试发：末片先到的乱序收齐与缺失范围、掉线丢片 + 恢复补发、截止同刻超时
（含截止瞬间送达的片被拒）、首片送达才起计时、重叠/越界整包失败、
重录/重置后编号失效、输入校验、一键补发丢失分片（11 个）。

## 推荐演示脚本（/docs 或 curl）

1. `POST /setup`：旧前缀 `2001:db8:1::/64` 租约 3600s，新前缀 `2001:db8:2::/64` 租约 7200s。
2. `GET /status?source=2001:db8:1::1234`：旧前缀首选，旧源地址经 old 上联可达。
3. `PUT /links/new/state` `{"online": false}` 后 `POST /switch`：409 `new_link_offline`，通告不变。
4. 恢复新线在线，`POST /switch`：新前缀首选、旧前缀首选寿命 0。
5. `POST /time/advance` 600s 后 `POST /links/old/renew` 1000s：旧前缀有效寿命延长、首选仍为 0。
6. `PUT /links/old/state` `{"online": false}`：旧前缀取消首选，旧源地址选路 `uplink_offline` 不可达。
7. 再 `POST /time/advance` 越过旧前缀有效期：旧前缀撤下通告，选路变为 `prefix_expired`。

## 分片试发演示脚本（/docs 或 curl）

1. `POST /setup` 正常录入两条上联。
2. `POST /sends` `{"source":"2001:db8:1::abcd"}`：得到 `send_id`。
3. `POST /sends/{id}/fragments` `{"offset":3000,"length":600,"last":true}`：末片先到，
   `status=collecting`、`total_length=3600`、`missing_ranges=[{"offset":0,"length":3000}]`。
4. 提交 `{"offset":1200,"length":1200,"last":false}`：仍缺 `0..1200` 与 `2400..3000`。
5. `PUT /links/old/state` `{"online":false}` 后提交 `{"offset":0,"length":1200,"last":false}`：
   `delivered=false`、`lost_reason=uplink_offline`，同时出现在 `lost_fragments`。
6. 恢复在线，用**同样参数**再提交偏移 0 的片：`delivered=true`，`lost_fragments` 清空；
   补齐 `2400..3000` 后 `status=complete`。也可在恢复后直接
   `POST /sends/{id}/resend` 一次补发全部丢片。
7. 另开一笔试发，只提交首片后 `POST /time/advance` 60 秒：`status=timed_out`、
   `failure_reason=reassembly_timeout`。
8. 提交与已送达片重叠的片（如先 `0..1000` 再 `500..1500`）：`status=failed`、
   `failure_reason=fragment_overlap`。
9. 再次 `POST /setup` 后 `GET /sends/{旧编号}`：404 `send_not_found`。
