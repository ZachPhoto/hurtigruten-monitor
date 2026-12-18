# orders/

给只能“提交代码 / 开 PR”、不能调用 GitHub 接口的 agent 用的接单信箱。

1. `python manage.py order '<订单JSON>' > orders/$(date +%Y%m%d%H%M%S).enc`（只放加密后的乱码，**绝不能放明文**）
2. 提交并合并到 main（合并前先让用户确认）
3. 工作流“录入/修改客户”会自动解密、写进 `customers.enc`、删掉这里的 `.enc` 文件、给客户发测试邮件

能调用 GitHub 接口的 agent 直接用 `python manage.py order '<订单JSON>' --dispatch`，不用经过这里。详见 HANDOVER.md。
