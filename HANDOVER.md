# 交接说明（给接手这个项目的 AI agent）

> 本仓库是**公开仓库**：这份文件和仓库里任何文件都不能写客户姓名、邮箱、行程、订单金额，也不能写任何密码或 Token。
> 最后更新：2026-12-18

## 1. 这个项目是什么
一个“挪威沿海邮轮港到港余票监控提醒”服务，用户在小红书上售卖（对外说“余票监控提醒”，**不说“代抢”**，不自动下单，不保证订到）。
- 监控两家：**Hurtigruten 海达路德**、**Havila 哈维拉**，同一条 Bergen–Kirkenes 航线，35 个港口代码两家通用（见 README 港口表）。
- 客户可选只盯一家或两家都盯（客户字段 `operators`）。
- 发现符合客户条件（航线、日期、人数、舱型）的余票就发邮件提醒客户。

## 2. 架构一览
| 部分 | 说明 |
|---|---|
| 运行位置 | GitHub Actions，工作流 `.github/workflows/monitor.yml`（显示名“挪威邮轮余票监控”）。公开仓库 Actions 分钟不限，所以**不要转私有**（用户已决定保持公开） |
| 查询频率 | 每次运行在内部循环约 115 分钟，每 5 分钟查一次（仓库 Variable `CHECK_INTERVAL_MIN` 可改）；cron `7,37 * * * *` 每 30 分钟启动一次只是“接力”，`concurrency` 让新一段排队，上一段结束立刻接上，不会断档 |
| 定时开关 | `monitor.yml` 里 `schedule:` 两行**目前是注释掉的**。只有用户明确说“客户已付款，开始监控”才取消注释 |
| 海达路德接口 | `POST https://www.hurtigruten.com/nellie-coastal-v2/api/availability`（无需登录） |
| Havila 接口 | `POST https://prod.havilavoyages.com/touchhvl/rest/availability/pkgs?locale=en_GB`（无需登录） |
| 浏览器兜底 | 若官网拦截 GitHub 服务器，在仓库 Variables 设 `USE_BROWSER=true` 改用 Playwright。目前两家直连都正常，不需要 |
| 提醒记录 | 存在 Actions 缓存（`state/`），不提交到仓库；同一舱位只提醒一次，降价再提醒 |
| 保活 | 定时运行时每天提交一次 `heartbeat.txt`，防止公开仓库 60 天无提交被 GitHub 停掉定时任务 |

### 需要的 Secrets（用户已配好，不要动）
- `SMTP_USER` / `SMTP_PASS`：用户的 Gmail 和应用专用密码，所有邮件都从这里发。
- `SMTP_HOST` / `SMTP_PORT`：可选，默认 Gmail 465。
- `ADMIN_NOTIFY`：可选，**目前为空**（用户说“微信先不要”），管理员告警和日报都发到 `SMTP_USER` 这个 Gmail。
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
- **明文清单存放位置**：用户 Claude 项目的共享文件夹 `/mnt/project-files/hurtigruten-monitor-private/customers.json`。改之前先重新读一遍（其他线程也可能写）。
- 字段格式见 `customers.example.json` 和 README 的字段表。客户邮件相关字段：
  - `report_hours`：几小时发一次监控报告（默认 6；0 = 不发）。
  - 夜间免打扰：北京时间 23:00–08:00 不发定时报告（有票提醒照发），环境变量 `QUIET_START` / `QUIET_END`。
  - `paused: true` = 停止（客户订到/退款），`expires` 过期也自动停。
- **换了 Gmail 应用密码后**（解密会失败并告警）：
  1. 手动运行 workflow，`mode=pubkey`，从日志 `PUBKEY=...` 拿新公钥；
  2. 更新仓库 `customers.pub`；
  3. 重新 `python manage.py seal`，提交新的 `customers.enc`。

## 4. 接单流程（全部由 agent 在云端做，用户只发客户信息）
1. 用户在项目里发来客户信息（航线、日期、人数、舱型、要盯哪家、客户 QQ 邮箱、报告频率）。
2. 在云端克隆仓库，`pip install -r requirements.txt`，把共享文件夹里的 `customers.json` 复制到仓库目录（它在 `.gitignore` 里，不会被提交）。
3. 新增客户：`manage.py add` 是交互式的，agent 也可以直接按 `customers.example.json` 的格式编辑 JSON（编号顺延，如 C002）。改完把 JSON 写回共享文件夹。
4. `python manage.py seal` 生成新的 `customers.enc`。
5. 开分支、提交 `customers.enc`、开 PR。**合并到 main 必须先得到用户确认**（自动模式会拦合并）。
6. 合并后用 `gh api -X POST repos/lukaphoto2024-alt/hurtigruten-monitor/actions/workflows/monitor.yml/dispatches -f ref=main -f inputs[mode]=test-notify -f inputs[target]=C00X` 发测试邮件，确认客户能收到。
7. **客户付款前不要开监控**。用户说“已付款/开始监控”后：开 PR 取消注释 `monitor.yml` 的 `schedule` 两行，用户确认后合并。首次 check 会自动给客户发“📌已开始监控”。（如果定时已经开着，只要新 `customers.enc` 合并到 main，几分钟内自动生效。）
8. 客户订到后：把该客户 `paused` 设为 `true` → seal → PR → 合并，客户会收到“🔚监控已结束”。没有任何活跃客户时，可以再把 `schedule` 注释掉。

> `manage.py push`（写 Secret）和 README 里提到的 `gh secret set` 是旧办法：云端代理会拦 GitHub Secrets 接口，用户手机也打不开 Secret 页面，**不要用**。

## 5. 发给客户的邮件
标题开头即状态，客户在微信“QQ邮箱提醒”的推送栏一眼能看到：
- 📌已开始监控｜… ：首次进入监控时发
- ⏳暂无余票·监控中｜… 已查N次 / ✅现在有余票｜… ：按 `report_hours` 定时报告，夜里 23–8 点不发
- 🎉有票！快去订｜… ：一有新余票立刻发，附官网搜索页和填写步骤（官网搜索结果没有 URL 参数，无法深链到具体航次）
- 🔚监控已结束｜… ：暂停或过期时发一次

客户提醒渠道：**客户留 QQ 邮箱 + 在微信里开“QQ邮箱提醒”**。代码也支持 Server酱 / PushPlus / 企业微信，但用户决定不用。

## 6. 给管理员（用户）的
- 每天北京时间 9 点后一封【日报】：运行次数、两家接口对照查询、每个客户状态。**哪天没收到日报 = 监控停了**。
- 某家连续 3 次查询失败、官网改版、程序出错、客户所有渠道都发送失败 → 立刻告警，之后每 1.5 小时提醒。

## 7. Actions 手动模式（workflow_dispatch）
| mode | target | 作用 |
|---|---|---|
| `check` | – | 正常查询（循环约 2 小时） |
| `test-notify` | `admin` 或客户编号 | 发测试邮件 |
| `list` | – | 日志里列出客户（只显示编号和概况，邮箱自动打码） |
| `selftest` | 如 `BGO-TRD@2027-01-20`、`havila:TOS-SVJ@2027-01-11` | 检查官网接口是否正常 |
| `pubkey` | – | 打印加密公钥 |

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
