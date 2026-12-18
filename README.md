# 挪威沿海邮轮余票监控（多客户版）

每 5 分钟查一次 **Hurtigruten 海达路德** 和 **Havila 哈维拉** 的港到港航线，发现符合客户条件的舱位就通过邮件 / 微信提醒。
两家走同一条 Bergen–Kirkenes 沿海航线、港口代码相同，客户可以只盯一家，也可以两家都盯。
**只提醒，不自动下单，不保证一定能订到。**

## 客户资料放在哪
> 现在的做法：客户资料加密存在 `customers.enc`，接单用工作流“录入/修改客户”（`customers.yml`），任何 agent 都能做，详见 HANDOVER.md 第 4 节。下面是旧说明。

客户明文、行程、联系方式不得写入仓库、提交说明或公开日志。先看 [安全说明](SAFETY.md)。
- 云端：以 `customers.enc` 为准。仅兼容旧部署的 `CUSTOMERS_JSON`。
- 本地：`customers.json`（已在 `.gitignore` 里，不会被提交）

格式见 [`customers.example.json`](customers.example.json)。每个客户：

| 字段 | 说明 |
|---|---|
| `id` | 客户编号，日志里只显示这个，如 `C001` |
| `note` | 备注（小红书昵称、订单号），只你自己看 |
| `operators` | 盯哪家：`["hurtigruten"]`（默认，不写就是这个）、`["havila"]`、或 `["hurtigruten", "havila"]` |
| `routes` | 航线，用港口代码，见下方港口表。`manage.py add` 里直接输入中文或挪威语港口名即可 |
| `dates` | 出发日期（挪威当地日期，可多个） |
| `adults` | 人数（同住一间），默认 2 |
| `categories` | 要盯的舱型：`PolarInside` 内舱无窗、`PolarOutside` 外舱有窗、`ArcticSuperior` 高级外舱、`ExpeditionSuite` 套房、`DECK` 大厅座位（两家通用，Havila 的对应关系见下表） |
| `accessible` | 只对 Havila：`true` = 无障碍舱（Interior/Seaview Accessible）也提醒，默认不提醒 |
| `notify` | 提醒渠道，填任意几个：`email`（列表）、`serverchan`（Server酱 SendKey）、`pushplus`（PushPlus token）、`wecom`（企业微信群机器人 key） |
| `expires` | 服务截止日，过了自动停，默认最后一个出发日 |
| `max_alerts` | 最多提醒几次，0 = 不限 |
| `paused` | `true` = 暂停（客户已订到 / 退款） |

## Havila 舱型怎么对应
Havila 港到港实测（2026-12）只卖下面几种，按官网返回的价格档位自动归类：

| Havila 舱型 | 归到 | 说明 |
|---|---|---|
| `DECK` Deck place | `DECK` | 甲板位，没有床，按人卖 |
| `CHR` Relax Chairs | `DECK` | 躺椅，没有床，按人卖 |
| `INT` Interior | `PolarInside` | 内舱无窗，最便宜的舱位 |
| `SSD` Seaview Superior Double / `SSK` Seaview Superior King | `PolarOutside` | 海景有窗（港到港只卖这一档海景，就是最便宜的有窗舱） |
| 名字带 Suite 的 | `ExpeditionSuite` | 套房 |
| `INA` / `SSA`（Accessible） | 同上各档 | 无障碍舱，客户 `accessible: true` 才提醒 |

甲板位/躺椅要剩余数量够所有人才算有票；舱位有一间就算。认不出的新舱型会在日志里打印“未识别的舱型”并跳过。

## 港口代码（海达路德沿海航线全部 35 港，南→北）
| 代码 | 挪威语 | 中文 |
|---|---|---|
| `BGO` | Bergen | 卑尔根 |
| `FRO` | Florø | 弗洛勒 |
| `MAL` | Måløy | 莫洛伊 |
| `TVK` | Torvik | 托尔维克 |
| `GEI` | Geiranger | 盖朗厄尔（仅夏季） |
| `AES` | Ålesund | 奥勒松 |
| `MOL` | Molde | 莫尔德 |
| `KSU` | Kristiansund | 克里斯蒂安松 |
| `TRD` | Trondheim | 特隆赫姆 |
| `RVK` | Rørvik | 勒维克 |
| `BNN` | Brønnøysund | 布伦讷于松 |
| `SSJ` | Sandnessjøen | 桑德内斯舍恩 |
| `NES` | Nesna | 内斯纳 |
| `ORS` | Ørnes | 厄尔内斯 |
| `BOO` | Bodø | 博德 |
| `STU` | Stamsund | 斯坦松德（罗弗敦） |
| `SVJ` | Svolvær | 斯沃尔维尔（罗弗敦） |
| `SKN` | Stokmarknes | 斯托克马克内斯 |
| `SRD` | Sortland | 索特兰 |
| `RIN` | Risøyhamn | 里索伊哈姆 |
| `HRD` | Harstad | 哈尔斯塔 |
| `FNS` | Finnsnes | 芬斯内斯 |
| `TOS` | Tromsø | 特罗姆瑟 |
| `SRY` | Skjervøy | 谢尔沃于 |
| `OKD` | Øksfjord | 厄克斯峡湾 |
| `HFT` | Hammerfest | 哈默菲斯特 |
| `HVS` | Havøysund | 哈沃于松 |
| `HVG` | Honningsvåg | 霍宁斯沃格（北角） |
| `KJD` | Kjøllefjord | 谢勒峡湾 |
| `MEH` | Mehamn | 梅哈姆 |
| `BVG` | Berlevåg | 贝勒沃格 |
| `BJF` | Båtsfjord | 博茨峡湾 |
| `VRD` | Vardø | 瓦尔德 |
| `VDS` | Vadsø | 瓦德瑟 |
| `KKN` | Kirkenes | 希尔克内斯 |

Havila 用的是同一套代码（另有夏季的 `HJF` Hjørundfjorden，未收录）。任意两个港口之间、南行北行都能监控。
可以先用 Actions 的 `selftest` 模式试查，target 填 `BGO-TRD@2027-01-20`；查 Havila 前面加 `havila:`，如 `havila:TOS-SVJ@2027-01-11`。

## 接单流程（全部在云端完成，不用手动设 Secret）
1. 让客户填问卷：航线、日期、人数、舱型偏好、几小时收一次报告，提醒留 **QQ 邮箱**（客户在微信里开“QQ邮箱提醒”，有邮件就在微信弹出）
2. 录入客户到 `customers.json`（`python manage.py add`），然后 `python manage.py seal` 加密成 `customers.enc`
3. 把 `customers.enc` 提交到 main：正在跑的监控每轮都会拉最新的 `customers.enc`，几分钟内自动生效，客户会收到“📌已开始监控”
4. 第一单时：把 `monitor.yml` 里 `schedule` 两行取消注释并提交
5. 客户订到后：`pause` → `seal` → 提交，客户会收到“🔚监控已结束”

### 客户资料怎么保密
- `customers.enc` 用公钥 `customers.pub` 加密（NaCl SealedBox），公开仓库里别人只能看到乱码
- 解密私钥不保存在任何地方，每次运行时由已有的 Secret `SMTP_PASS` 推算出来，所以**不需要新建 Secret**
- 换了 Gmail 应用密码后：Actions 里跑一次 `pubkey` 模式拿新公钥，更新 `customers.pub`，再 `seal` 一次
- `customers.json`（明文）不进仓库（已在 .gitignore）
- 仍兼容旧办法：没有 `customers.enc` 时读 Secret `CUSTOMERS_JSON`

## 需要的 Secrets（Settings → Secrets and variables → Actions）
| 名称 | 说明 |
|---|---|
| `CUSTOMERS_JSON` | 旧版兼容，不用于更新清单 |
| `SMTP_USER` / `SMTP_PASS` | 发件邮箱和 SMTP 授权码（用邮件渠道时需要） |
| `SMTP_HOST` / `SMTP_PORT` | 可选，默认 `smtp.gmail.com` / `465` |
| `ADMIN_NOTIFY` | 兼容原管理员私有备份、导出和测试。系统故障、恢复和日报仅向单独加密的管理员邮箱投递，无法投递时不转发。 |

## 给客户的邮件（让客户知道监控一直在跑）
标题开头就是状态，手机推送下拉栏一眼能看出有没有票：
- **🚨🚨🚨有票了！！！🚨🚨🚨 快去订 …**：一有新的符合条件的余票立刻发，正文最前面是订票直达链接和照着填的步骤
- **监控报告｜暂无余票｜…** / **✅现在有余票｜… 可订N项**：定时监控报告，按客户的 `report_hours`（如 3、6、12、24 小时，0=不发）发，写查了官网多少次、当前余票；夜里 23:00–08:00（北京时间）不发报告，有票提醒照发
- 客户邮件全部只发纯文字（实测 HTML 邮件在微信“QQ邮箱提醒”里不弹通知），用分段、小标题和符号排版；改样式后可在 Actions 手动运行 `preview-mail`（target 填客户编号或 admin），用编的余票把有票提醒和监控报告发到管理员邮箱看效果，不发客户
- 异常类提醒（【监控异常】【监控恢复】【发送失败】）发到 alerts.enc 里的邮箱：用 customers.pub 加密，地址不公开；改收件人就重新加密这个文件，解不开时退回管理员邮箱。测试：Actions 手动运行 `test-notify`，target 填 `alerts`。日报、备份、预览仍发管理员邮箱
- 有票时连发两封：先发一封短报警（标题不带 emoji、正文不带链接，实测这种微信能秒弹），再发带舱位、价格和官网链接的详情
- **📌已开始监控｜…**：客户第一次进入监控时自动发，写明航线、日期、公司、舱型、每 5 分钟一次的频率、截止日期和当前余票
- **🔚监控已结束｜…**：客户暂停或过了出发日期 / 截止日期时发一次；之后 `resume` 会重新发确认
- 都发到客户 `notify` 里的所有渠道；发送失败下一轮自动重试
- 官网搜索结果不带网址参数，没法一键打开具体航次，所以“直达链接”是官网港到港搜索页 + 港口、日期、人数的填写步骤

## 查询频率
- 不靠 GitHub 定时准点：每次运行在里面循环查约 2 小时，每 5 分钟一次（仓库 Variables 里 `CHECK_INTERVAL_MIN` 可改）
- 定时每 30 分钟启动一次只是接力：上一段还在跑时新的一段排队，调度延迟、漏跑或初始化耗时均可能造成空档
- 公开仓库 Actions 分钟数不限，一直跑不花钱

## 异常告警

> 自动预警和日报使用专用加密地址，不会采用旧版 `alerts.enc` 的回退地址。手动测试、订单备份和客户通知保持原有路由。

- 每天北京时间 9 点后发一条【日报】给管理员：运行次数、两家接口对照查询结果、每个客户的状态。未收到日报请排查调度及邮件，不能据此区分故障来源
- 官网返回格式变了（改版）也算查询失败，走下面的告警流程
- 程序本身出错（比如客户资料写坏）→ 立刻告警，之后每 1.5 小时提醒一次
- 两家分开查、分开计数：一家官网出问题不影响另一家的提醒
- 某家连续 3 次查询失败（官网改版、限流）→ 给管理员发告警，之后每 1.5 小时提醒一次，恢复后再通知
- 客户有票但所有渠道都发送失败 → 给管理员发告警，并在下一轮重试

## 对官网友好
- 所有客户的需求合并查询：同一航线 + 人数只请求一次，日期取并集
- 请求之间随机间隔，每轮间隔随机 ±20 秒
- 遇到限流（HTTP 429）立即停止本轮
- 如果 GitHub 服务器被官网拦截，在 Variables 里加 `USE_BROWSER=true`，改用无头浏览器查询

## 工作原理
- Hurtigruten：调用官网搜索页自己用的接口 `POST /nellie-coastal-v2/api/availability`。
- Havila：官网 Port-to-port 页面的 Book 按钮会打开订票系统 `prod.havilavoyages.com/touchhvl/`，
  监控调用它自己用的接口 `POST /touchhvl/rest/availability/pkgs`（不需要登录，价格按 NOK）。
  和海达路德一样，只返回还有可售舱位的航次，整班满了就不出现。
同一舱位只提醒一次，价格降了会再提醒。提醒记录在 Actions 中加密后写入缓存；迁移、持久存储选项和回退限制见 [安全说明](SAFETY.md)。
