"""客户邮件的 HTML 版（有票提醒、定时监控报告）。

邮箱客户端（QQ 邮箱、Gmail、微信里的 QQ 邮箱提醒）只认很基础的 HTML：
这里全部用表格布局 + 内联样式，不用 <style>、外部字体、SVG、details/summary。
纯文本版仍然一起发（multipart/alternative），看不了 HTML 的客户端自动显示纯文本。
"""
from html import escape as _e

FONT = "-apple-system,'Helvetica Neue','PingFang SC','Microsoft YaHei',Arial,sans-serif"
RED = "#c8102e"
INK = "#1c1414"
MUTED = "#9a8a87"


def _page(inner, bg):
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:{bg};">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{bg}" '
        f'style="background:{bg};"><tr><td align="center" style="padding:16px 8px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="max-width:600px;background:#ffffff;border-radius:14px;overflow:hidden;font-family:{FONT};">'
        f"{inner}</table></td></tr></table></body></html>"
    )


def _offer_card(o):
    """一个舱位卡片：公司·船名 / 舱名 + 红色价格 / 小标签 / 黑色预订按钮 / 灰色小字步骤。"""
    tags = "".join(
        f'<span style="display:inline-block;margin:6px 6px 0 0;padding:2px 8px;border-radius:6px;font-size:12px;'
        + ('background:%s;color:#ffffff;' % RED if hot else "background:#f5efed;color:#5c4f4c;")
        + f'">{_e(t)}</span>'
        for t, hot in o["tags"]
    )
    return (
        '<tr><td style="padding:0 0 14px 0;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background:#ffffff;border:1px solid #ece4e2;border-radius:14px;overflow:hidden;">'
        '<tr><td style="padding:16px 16px 4px 16px;">'
        f'<div style="font-size:11px;letter-spacing:1px;color:{MUTED};">{_e(o["op_line"])}</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        f'<td valign="bottom" style="font-size:19px;font-weight:700;color:{INK};padding-top:4px;">{_e(o["name"])}</td>'
        f'<td align="right" valign="bottom" style="white-space:nowrap;padding-left:12px;">'
        f'<div style="font-size:24px;font-weight:800;color:{RED};line-height:1.1;">{_e(o["price"])}</div>'
        f'<div style="font-size:11px;color:{MUTED};">NOK / 人</div></td>'
        "</tr></table>"
        f'<div style="padding-bottom:10px;">{tags}</div>'
        "</td></tr>"
        f'<tr><td align="center" bgcolor="{INK}" style="background:{INK};">'
        f'<a href="{_e(o["url"], quote=True)}" target="_blank" '
        'style="display:block;padding:13px;color:#ffffff;text-decoration:none;font-size:15px;font-weight:700;">'
        f'{_e(o["button"])}</a></td></tr>'
        f'<tr><td style="padding:8px 16px 12px 16px;font-size:12px;line-height:1.6;color:#7a6b68;">'
        f'官网怎么选：{_e(o["steps"])}</td></tr>'
        "</table></td></tr>"
    )


def _offer_list(offers, more):
    rows = "".join(_offer_card(o) for o in offers)
    if more:
        rows += (f'<tr><td style="padding:0 4px 14px 4px;font-size:13px;color:#7a6b68;">'
                 f'还有 {more} 项可订，上面是最便宜、最想要的几项。</td></tr>')
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
            f"{rows}</table>")


def alert_html(d):
    """有票提醒。d: route_from / route_from_no / route_to / route_to_no / when / found_at / count / offers / more / footer"""
    top = (
        f'<tr><td bgcolor="{RED}" style="background:{RED};color:#ffffff;padding:26px 24px 22px 24px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        '<td style="font-size:12px;color:#ffffff;">挪威邮轮余票监控</td>'
        f'<td align="right"><span style="background:#ffffff;color:{RED};border-radius:99px;padding:3px 10px;'
        'font-size:12px;font-weight:700;">请尽快下单</span></td></tr></table>'
        '<div style="font-size:38px;font-weight:800;line-height:1.15;margin:18px 0;color:#ffffff;">有票了，<br>快去订！</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        f'<td valign="bottom" style="white-space:nowrap;"><div style="font-size:22px;font-weight:700;color:#ffffff;line-height:1.1;">{_e(d["route_from"])}</div>'
        f'<div style="font-size:12px;color:#f3c3cb;">{_e(d["route_from_no"])}</div></td>'
        '<td valign="middle" style="padding:0 12px;"><div style="border-top:2px dashed #f08a9b;height:0;line-height:0;font-size:0;">&nbsp;</div></td>'
        f'<td align="right" valign="bottom" style="white-space:nowrap;"><div style="font-size:22px;font-weight:700;color:#ffffff;line-height:1.1;">{_e(d["route_to"])}</div>'
        f'<div style="font-size:12px;color:#f3c3cb;">{_e(d["route_to_no"])}</div></td>'
        "</tr></table>"
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin-top:16px;border-top:1px solid #d9586c;"><tr>'
        f'<td style="padding-top:12px;font-size:13px;color:#ffffff;">{_e(d["when"])}</td>'
        f'<td align="right" style="padding-top:12px;font-size:13px;color:#ffffff;white-space:nowrap;">发现于 {_e(d["found_at"])}</td>'
        "</tr></table></td></tr>"
    )
    body = (
        '<tr><td bgcolor="#faf7f6" style="background:#faf7f6;padding:20px 16px 6px 16px;">'
        f'<div style="font-size:13px;color:#7a6b68;margin:0 4px 12px 4px;">找到 {d["count"]} 个可订舱位，余票随时可能被别人订走</div>'
        f'{_offer_list(d["offers"], d["more"])}</td></tr>'
        f'<tr><td bgcolor="#faf7f6" align="center" style="background:#faf7f6;padding:6px 20px 22px 20px;font-size:12px;line-height:1.7;color:#97a3a8;">'
        f'{_e(d["footer"])}<br>本提醒只查询和提醒，不代下单，不保证一定能订到。</td></tr>'
    )
    return _page(top + body, "#e6ebee")


def report_html(d):
    """定时监控报告。d: number / headline(list of 2 lines) / route_line / live / stats(list of (value,label))
    / info(list of (label,value)) / offers / more / next_text"""
    lines = "<br>".join(_e(x) for x in d["headline"])
    top = (
        '<tr><td bgcolor="#d9eaf0" style="background:#d9eaf0;background-image:linear-gradient(180deg,#cfe4ec 0%,#e9f3f6 100%);'
        'padding:26px 24px 22px 24px;">'
        f'<div style="font-size:12px;color:#3f6f7d;font-weight:600;">挪威邮轮余票监控 · 第 {d["number"]} 期报告</div>'
        f'<div style="font-size:28px;font-weight:700;color:#0f3540;line-height:1.25;margin:8px 0 6px 0;">{lines}</div>'
        f'<div style="font-size:15px;color:#3f6f7d;">{_e(d["route_line"])}</div>'
        '<div style="margin-top:14px;"><span style="display:inline-block;background:#ffffff;color:#1f7a5a;font-size:12px;'
        'font-weight:600;padding:5px 11px;border-radius:99px;">'
        f'<span style="color:#2fb37f;">●</span> {_e(d["live"])}</span></div>'
        "</td></tr>"
        # 两条色带代替山和海（邮箱里 SVG 常被屏蔽）
        '<tr><td bgcolor="#6fa3b3" style="background:#6fa3b3;height:8px;line-height:8px;font-size:0;">&nbsp;</td></tr>'
        '<tr><td bgcolor="#3f7d8f" style="background:#3f7d8f;height:6px;line-height:6px;font-size:0;">&nbsp;</td></tr>'
    )
    offers = ""
    if d.get("offers"):
        offers = (f'<tr><td bgcolor="#faf7f6" style="background:#faf7f6;padding:18px 16px 4px 16px;">'
                  f'{_offer_list(d["offers"], d["more"])}</td></tr>')
    cells = "".join(
        '<td width="33%" valign="top" style="padding:0 5px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background:#f4f8f9;border-radius:12px;"><tr><td align="center" style="padding:12px 4px;">'
        f'<div style="font-size:22px;font-weight:700;color:#0f3540;">{_e(v)}</div>'
        f'<div style="font-size:12px;color:#6b8790;">{_e(lab)}</div></td></tr></table></td>'
        for v, lab in d["stats"]
    )
    stats = ('<tr><td style="padding:18px 15px 4px 15px;">'
             '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
             f"<tr>{cells}</tr></table></td></tr>")
    rows = "".join(
        '<tr>'
        f'<td valign="top" style="padding:9px 0;font-size:14px;color:#6b8790;white-space:nowrap;'
        f'{"border-bottom:1px solid #eef3f4;" if i < len(d["info"]) - 1 else ""}">{_e(k)}</td>'
        f'<td align="right" valign="top" style="padding:9px 0 9px 12px;font-size:14px;font-weight:600;color:#14202a;'
        f'{"border-bottom:1px solid #eef3f4;" if i < len(d["info"]) - 1 else ""}">{_e(v)}</td></tr>'
        for i, (k, v) in enumerate(d["info"])
    )
    info = ('<tr><td style="padding:14px 20px 18px 20px;">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
            f"{rows}</table></td></tr>")
    nxt = ('<tr><td style="padding:0 20px 18px 20px;">'
           '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
           'bgcolor="#0f3540" style="background:#0f3540;border-radius:12px;"><tr>'
           f'<td style="padding:12px 14px;font-size:13px;color:#e6f2f5;">{_e(d["next_text"])}</td></tr></table></td></tr>')
    foot = ('<tr><td align="center" style="padding:14px 20px 20px 20px;border-top:1px solid #eef1f3;font-size:12px;color:#97a3a8;">'
            "本服务只查询和提醒，不代下单，不保证一定能订到。</td></tr>")
    return _page(top + offers + stats + info + nxt + foot, "#e6ebee")
