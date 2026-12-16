"""SMTP 发送验证码邮件。"""
import base64
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid

from .config import get_config


def _rfc2047_encode(text: str) -> str:
    """中文文本编码为 RFC2047 头（=?utf-8?b?...?=），纯 ASCII 原样返回。

    手动编码以保证 Python 3.11 / 3.13、任意 locale 下行为一致。
    """
    if not text or text.isascii():
        return text
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"=?utf-8?b?{b64}?="


def send_code(email: str, code: str) -> None:
    """发送 6 位登录验证码。465 走 SSL，587 走 STARTTLS。

    发件人邮箱用 SMTP_USER（同域通过 SPF），SMTP_FROM 作为显示名。
    措辞避开「验证码」等风控敏感词（163 等邮箱会定向拦截），用「登录码」。
    """
    cfg = get_config()
    text = f"您好，您的登录码：{code}（5 分钟内有效）。如果不是您本人操作，请忽略。"
    html = f"""<html>
<body style="margin:0;padding:24px;background:#f5f6f8;font-family:system-ui,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #d0d7de;border-radius:8px;padding:28px;">
    <p style="margin:0 0 16px;font-size:15px;color:#57606a;">您好，您的登录码是：</p>
    <p style="margin:0 0 16px;font-size:36px;font-weight:bold;letter-spacing:8px;color:#1f2328;">{code}</p>
    <p style="margin:0;font-size:13px;color:#57606a;">5 分钟内有效。如果不是您本人操作，请忽略此邮件。</p>
  </div>
</body>
</html>"""
    msg = MIMEMultipart("alternative")
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    msg["Subject"] = _rfc2047_encode("清霜书签登录验证码")
    if cfg.smtp_from:
        msg["From"] = f"{_rfc2047_encode(cfg.smtp_from)} <{cfg.smtp_user}>"
    else:
        msg["From"] = cfg.smtp_user
    msg["To"] = email
    # nodemailer 默认生成标准 Message-ID/Date；Python email 库不会自动加，
    # 缺失会被 163 等判定为低质量邮件拦截，需手动补全
    domain = cfg.smtp_user.rsplit("@", 1)[-1]
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Date"] = formatdate(localtime=True)

    if cfg.smtp_port == 465:
        server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=10)
    else:
        server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=10)
        server.starttls()
    try:
        server.login(cfg.smtp_user, cfg.smtp_pass)
        # envelope 发件人必须用纯地址（MAIL FROM），msg["From"] 含编码显示名会导致 SPF/DKIM 校验失败
        server.sendmail(cfg.smtp_user, [email], msg.as_string())
    finally:
        server.quit()