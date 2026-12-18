# 交接说明（给接手这个项目的 AI agent）

> 本仓库是**公开仓库**：这份文件和仓库里任何文件都不能写客户姓名、邮箱、行程、订单金额，也不能写任何密码或 Token。
> 最后更新：2026-12-18（加入“任何 agent 都能接单”的订单流程）

## 1. 这个项目是什么
一个“挪威沿海邮轮港到港余票监控提醒”服务，用户在小红书上售卖（对外说“余票监控提醒”，**不说“代抢”**，不自动下单，不保证订到）。
- 监控两家：**Hurtigruten 海达路德**、**Havila 哈维拉**，同一条 Bergen–Kirkenes 航线，35 个港口代码两家通用（见 README 港口表）。
- 客户可选只盯一家或两家都盯（客户字段 `operators`）。
- 发现符合客户条件（航线、日期、人数、舱型）的余票就发邮件提醒客户。

## 2. 架构一览
| 部分 | 说明 |
|---|---|
| 运行位置 | GitHub Actions，工作流 `.github/workflows/monitor.yml`（显示名“挪威邮轮余票监控”）。公开仓库 Actions 分钟不限，所以**不要转私有**（用户已决定保持公开） |
| 查询频率 | 每次运行在内部循环约 115 分钟，每 5 分钟查一次（仓库 Variable `CHECK_INTERVAL_MIN` 可改）；cron `7,37 * * * *` 每 30 分钟启动一次只是“接力”，`concurrency` 让新一段排队，不能保证无空档，见 [安全说明](SAFETY.md) |
| 定时开关 | 查看 `main` 上 `monitor.yml` 的有效 `schedule` 并核实运行记录；不要凭文档推断是否启用 |
| 海达路德接口 | `POST https://www.hurtigruten.com/nellie-coastal-v2/api/availability`（无需登录） |
| Havila 接口 | `POST https://prod.havilavoyages.com/touchhvl/rest/availability/pkgs?locale=en_GB`（无需登录） |
| 浏览器兜底 | 若官网拦截 GitHub 服务器，在仓库 Variables 设 `USE_BROWSER=true` 改用 Playwright。目前两家直连都正常，不需要 |
| 提醒记录 | 加密存在 Actions 缓存（`state/`），迁移及回退见 SAFETY.md，不提交到仓库；同一舱位只提醒一次，降价再提醒 |
| 保活 | 定时运行时每天提交一次 `heartbeat.txt`，防止公开仓库 60 天无提交被 GitHub 停掉定时任务 |

### 需要的 Secrets（用户已配好，不要动）
- `SMTP_USER` / `SMTP_PASS`：用户的 Gmail 和应用专用密码，所有邮件都从这里发。
- `SMTP_HOST` / `SMTP_PORT`：可选，默认 Gmail 465。
- 故障、恢复、间隔异常和日报只允许发到单独加密的管理员收件邮箱，不回退到发信邮箱；`ADMIN_NOTIFY` 仍用于原有的管理员备份、导出及手动测试，不影响客户通知。
- `CUSTOMERS_JSON`：旧办法，已不用（现在用 `customers.enc`，见下）。

## 3. 客户资料怎么存（重要）
```
明文 customers.json（不进仓库）
   │  python manage.py add / 直接编辑 JSON
   ▼
python manage.py seal  ──用公钥 customers.pub 加密（NaCl SealedBox）──►  customers.enc（进仓库，公开也只是乱码）
   │  合并到 main
   ▼
Actions 每轮 git fetch main，拿最新 customers.enc，用私钥解密
私钥 = sha256("hurtigruten-monitor/customers/v1|" + SMTP_PASS)，不单独保存，不需要新 Secret
```
- **唯一权威名单 = main 上的 `customers.enc`**。接单不需要任何本地明文名单：用下面第 4 节的“订单”流程，在 GitHub Actions 里解密、修改、重新加密。
- 每次改动后 Actions 会把**最新完整明文名单**发到管理员邮箱（`SMTP_USER`）当备份；也可随时手动运行 `monitor.yml` 的 `mode=export` 再发一份。
- 旧做法留下的明文副本在用户 Claude 项目文件夹 `/mnt/project-files/hurtigruten-monitor-private/customers.json`，**可能已过期，不要再以它为准**，也不要用它覆盖 `customers.enc`。
- 字段格式见 `customers.example.json` 和 README 的字段表。客户邮件相关字段：
  - `report_hours`：几小时发一次监控报告（默认 6；0 = 不发）。
  - 夜间免打扰：`quiet_hours: false` 关闭勿扰；默认北京时间 23:00–08:00 不发定时报告（有票提醒照发），环境变量 `QUIET_START` / `QUIET_END`。
  - `paused: true` = 停止（客户订到/退款），`expires` 过期也自动停。
- **换了 Gmail 应用密码后**（解密会失败并告警）：
  1. 手动运行 workflow，`mode=pubkey`，从日志 `PUBKEY=...` 拿新公钥；
  2. 更新仓库 `customers.pub`；
  3. 旧 `customers.enc` 已解不开：从管理员邮箱里最近一封【客户资料已更新】/【客户名单备份】拿明文，提交一个删除 `customers.enc` 的改动（用户确认合并），再按第 4 节用 `add`（带原 `id`）把客户逐个重新录入。

## 4. 接单流程（任何 agent 都能做：Claude / Codex / GPT…，只需要能访问本仓库）
用户手动把客户信息发给某个 agent，由这个 agent 完成全部步骤，**不需要用户做任何操作**，也不依赖其他 agent 的文件。

1. 克隆仓库，`pip install -r requirements.txt`（只用到 `pynacl`）。
2. 把客户信息写成“订单” JSON（明文只留在你自己的环境里，**不要提交、不要写进 PR/issue/commit 信息**）。格式（详见 `orders.py` 开头）：
   ```json
   {"action": "add", "customer": {
     "routes": ["特罗姆瑟 斯沃尔维尔"], "dates": ["2027-02-09"], "adults": 2,
     "operators": "两家", "categories": "1235",
     "email": ["客户QQ号@qq.com"], "report_hours": 6, "quiet_hours": true,
     "note": "小红书昵称/金额，只管理员看"}}
   ```
   - 不写 `id` 会自动编号（C002、C003…）；写了已存在的 `id` 就整条替换。
   - 修改：`{"action": "update", "id": "C001", "set": {"report_hours": 3}}`；暂停/恢复/删除：`{"action": "pause"|"resume"|"remove", "id": "C001"}`；多个操作可以放进一个列表。
   - 港口可写中文/挪威语/代码；`operators` 可写 `海达路德`/`havila`/`两家`；`categories` 可写数字 1 内舱 2 外舱 3 高级外舱 4 套房 5 大厅。字段全集见 README 字段表。
3. 加密并提交（二选一）：
   - **能调 GitHub 接口**（有 `gh` 或 `GH_TOKEN`）：`python manage.py order '<订单JSON>' --dispatch`。它会本地检查格式、用 `customers.pub` 加密，然后触发工作流 `customers.yml`（“录入/修改客户”）。不带 `--dispatch` 只打印加密串，可自己调 `POST repos/lukaphoto2024-alt/hurtigruten-monitor/actions/workflows/customers.yml/dispatches`，`inputs[order]=<加密串>`。
   - **只能提交代码/开 PR**：`python manage.py order '<订单JSON>' > orders/<时间戳>.enc`，开 PR。合并到 main 后工作流自动处理（合并前需用户确认）。
4. 工作流在 Actions 里：解密订单 + 现有名单 → 合并 → 重新加密 → 直接提交 `customers.enc` 到 main（提交信息不含客户信息）→ 给新客户发【测试】邮件 → 把最新完整名单发到管理员邮箱备份 → 清单模式仅打印汇总数量。
5. 看结果：`gh api 'repos/lukaphoto2024-alt/hurtigruten-monitor/actions/workflows/customers.yml/runs?per_page=1'`，`conclusion=success` 即完成；失败时日志第一行写明原因（订单有误时**不会改任何东西**）。公开日志只显示变更数量；编号以管理员私有记录为准。
6. **客户付款前不要开监控**。用户说“已付款/开始监控”后：开 PR 取消注释 `monitor.yml` 的 `schedule` 两行，用户确认后合并。首次 check 会自动给客户发“📌已开始监控”。**注意：如果定时已经开着，录入的客户马上进入监控**并收到“📌已开始监控”；客户还没付款时就先用 `"paused": true` 录入，付款后再 `resume`。
7. 客户订到后：`{"action": "pause", "id": "C00X"}`，客户会收到“🔚监控已结束”。没有任何活跃客户时，可以再把 `schedule` 注释掉。

> 多个 agent 同时接单也安全：工作流 `concurrency: customers` 会排队，一个处理完再处理下一个。
> 公开仓库注意：工作流输入、日志、提交都是公开的，只能出现加密串；邮箱/备注在日志里自动打码。
> `manage.py add/seal` + 本地 `customers.json` 的旧流程仍可用，但需要先拿到最新明文（用 `mode=export` 发到管理员邮箱），容易和别的 agent 冲突，**不推荐**。
> `manage.py push`（写 Secret）和 README 里提到的 `gh secret set` 是旧办法：云端代理会拦 GitHub Secrets 接口，**不要用**。

## 5. 发给客户的邮件
标题开头即状态，客户在微信“QQ邮箱提醒”的推送栏一眼能看到：
- 📌已开始监控｜… ：首次进入监控时发
- 监控报告｜暂无余票｜… / ✅现在有余票｜… ：按 `report_hours` 定时报告，夜里 23–8 点不发
- 客户邮件全部只发纯文字（实测 HTML 邮件在微信“QQ邮箱提醒”里不弹通知），用分段、小标题和符号排版；改样式后可在 Actions 手动运行 `preview-mail`（target 填客户编号或 admin），用编的余票把有票提醒和监控报告发到管理员邮箱看效果，不发客户
- 异常类提醒（【监控异常】【监控恢复】【发送失败】）发到 alerts.enc 里的邮箱：用 customers.pub 加密，地址不公开；改收件人就重新加密这个文件，解不开时退回管理员邮箱。测试：Actions 手动运行 `test-notify`，target 填 `alerts`。日报、备份、预览仍发管理员邮箱
- 有票时连发两封：先发一封短报警（标题不带 emoji、正文不带链接，实测这种微信能秒弹），再发带舱位、价格和官网链接的详情
- 🚨🚨🚨有票了！！！🚨🚨🚨 快去订 … ：一有新余票立刻发，附官网搜索页和填写步骤（官网搜索结果没有 URL 参数，无法深链到具体航次）
- 🔚监控已结束｜… ：暂停或过期时发一次

客户提醒渠道：**客户留 QQ 邮箱 + 在微信里开“QQ邮箱提醒”**。代码也支持 Server酱 / PushPlus / 企业微信，但用户决定不用。

## 6. 给管理员（用户）的

> 以本节为准：自动异常、恢复、发送失败、运行间隔预警及日报由专用加密地址接收，不沿用旧的渠道回退。`test-notify alerts` 仍是原来的手动测试，不能验证自动预警是否送达。`list` 已改为只输出汇总数量。

- 每天北京时间 9 点后一封【日报】：运行次数、两家接口对照查询、每个客户状态。未收到日报要核查调度及邮件。
- 某家连续 3 次查询失败、官网改版、程序出错、客户所有渠道都发送失败 → 立刻告警，之后每 1.5 小时提醒。

## 7. Actions 手动模式（workflow_dispatch）
| mode | target | 作用 |
|---|---|---|
| `check` | – | 正常查询（循环约 2 小时） |
| `test-notify` | `admin`、`alerts` 或客户编号 | 发测试邮件（alerts = 异常提醒邮箱） |
| `list` | – | 日志里列出客户（只显示编号和概况，邮箱自动打码） |
| `selftest` | 如 `BGO-TRD@2027-01-20`、`havila:TOS-SVJ@2027-01-11` | 检查官网接口是否正常 |
| `pubkey` | – | 打印加密公钥 |
| `export` | – | 把完整客户名单（明文）发到管理员邮箱备份，日志里不打印 |

另有工作流 `customers.yml`（“录入/修改客户”），见第 4 节。

## 8. 用户的偏好和规矩（务必遵守）
- 全程用**中文**交流，说人话，少术语。
- 用户**本地没有仓库、不跑命令、手机打不开 GitHub Secrets 页面**。原话：“最好不要让我手动操作填写什么东西”。设计任何流程都由 agent 在云端完成，不要给用户安排手动步骤。
- 用户反感反复的授权弹窗：不要用浏览器工具做非必要的尝试。
- 开/关监控、合并 PR 这类改变线上状态的操作，先让用户确认。客户没付款就不开监控。
- 推送频率很关键（用户强调过），不要随意调低查询频率。

## 9. 坑和注意事项
- Claude 云端容器的网络代理**不放行** `hurtigruten.com` 和 `prod.havilavoyages.com`，在云端没法直接测接口 → 用 Actions 的 `selftest` 模式测。
- 云端代理也拦 GitHub Secrets 接口，所以才有 `customers.enc` 方案。
- 接口只返回还有可售舱位的航次，整班满了直接不出现（返回空不是故障）。
- 用户 Claude 项目共享文件夹里的 `hurtigruten-monitor/` 是**很早的旧版本**，别用，以本仓库 main 为准。
- `README.md` 里“客户资料放在哪”“需要的 Secrets”段落还写着旧的 `CUSTOMERS_JSON` 办法，以本文件为准。
- 舱型对应：`PolarInside` 内舱无窗、`PolarOutside` 外舱有窗、`ArcticSuperior` 高级外舱、`ExpeditionSuite` 套房、`DECK` 大厅/甲板位。Havila 的映射见 README。
- 扩展方向（用户曾调研过）：下一个候选是芬兰玻璃屋，尚未开工。
