import asyncio
import html as html_lib
import logging
import smtplib
from email.mime.text import MIMEText
from typing import Optional
import httpx
from backend.app.core.config import settings

logger = logging.getLogger("estateflow.email")

RESEND_ENDPOINT = "https://api.resend.com/emails"


def _send_smtp_sync(to_email: str, subject: str, html_content: str) -> dict:
    from_addr = settings.SMTP_FROM_EMAIL or settings.SMTP_USER
    msg = MIMEText(html_content, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_email

    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=12) as server:
        server.starttls()
        server.login(settings.SMTP_USER, settings.SMTP_PASS)
        server.sendmail(from_addr, [to_email], msg.as_string())
    return {"provider": "smtp", "to": to_email}


async def send_email(to_email: str, subject: str, html_content: str) -> dict:
    """Send email via configured SMTP or Resend API."""
    if settings.SMTP_HOST and settings.SMTP_USER and settings.SMTP_PASS:
        res = await asyncio.to_thread(_send_smtp_sync, to_email, subject, html_content)
        logger.info(f"Email delivered via SMTP to {to_email}")
        return res
    return await send_resend_email(to_email, subject, html_content)


async def send_resend_email(to_email: str, subject: str, html_content: str) -> dict:
    """Dispatches a real transactional email via Resend API."""
    if not settings.RESEND_API_KEY:
        error_msg = "Resend API key is not configured in server environment."
        logger.error(error_msg)
        raise RuntimeError(error_msg)

    headers = {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "from": settings.RESEND_FROM_EMAIL,
        "to": [to_email],
        "subject": subject,
        "html": html_content,
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(RESEND_ENDPOINT, json=payload, headers=headers)
            if response.status_code not in [200, 201]:
                logger.error(f"Resend delivery failed: {response.status_code} - {response.text}")
                raise RuntimeError(f"Email delivery provider error: {response.text}")

            result = response.json()
            logger.info(f"Email successfully delivered via Resend. Message ID: {result.get('id')}")
            return result
        except httpx.RequestError as exc:
            logger.error(f"Network error while calling Resend: {exc}")
            raise RuntimeError(f"Email delivery network error: {exc}")


async def send_invitation_email(to_email: str, recipient_name: str, role: str, activation_token: str) -> dict:
    """Delivers account activation email with single-use expiring token link."""
    activation_url = f"{settings.WEB_URL}/activate?token={activation_token}&email={to_email}"
    subject = f"Invitation to join G² Brothers CRM as {role.capitalize()}"

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background-color: #F7F6F8; color: #292A3A; padding: 24px; }}
            .card {{ background-color: #FFFFFF; border-radius: 12px; border: 1px solid #E5E3EA; padding: 32px; max-width: 520px; margin: 0 auto; }}
            .brand {{ font-size: 20px; font-weight: 800; color: #292A3A; margin-bottom: 20px; }}
            .brand span {{ color: #72759A; }}
            .btn {{ display: inline-block; background-color: #72759A; color: #FFFFFF; text-decoration: none; padding: 12px 24px; border-radius: 6px; font-weight: 600; margin: 20px 0; }}
            .footer {{ font-size: 12px; color: #737487; margin-top: 24px; border-top: 1px solid #E5E3EA; padding-top: 16px; }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="brand">estate<span>flow</span> <span style="font-size: 11px; background: #E8E7F0; color: #4F5278; padding: 2px 6px; border-radius: 4px; font-weight: 700;">CRM</span></div>
            <h2>Welcome, {recipient_name}!</h2>
            <p>You have been invited to join the private company real estate CRM as <strong>{role.capitalize()}</strong>.</p>
            <p>Please activate your account and choose your secure password within 48 hours:</p>
            <a href="{activation_url}" class="btn" style="color: #ffffff;">Set Password & Activate Account</a>
            <p style="font-size: 12px; color: #737487;">If the button does not work, copy and paste this link in your browser:<br><code>{activation_url}</code></p>
            <div class="footer">
                This single-use activation link expires in 48 hours.<br>
                G² Brothers CRM • Company Internal System
            </div>
        </div>
    </body>
    </html>
    """
    return await send_email(to_email, subject, html)


async def send_password_reset_email(to_email: str, recipient_name: str, reset_token: str) -> dict:
    """Delivers password reset link with single-use expiring token."""
    reset_url = f"{settings.WEB_URL}/reset-password?token={reset_token}&email={to_email}"
    subject = "Password Reset Request - G² Brothers CRM"

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background-color: #F7F6F8; color: #292A3A; padding: 24px; }}
            .card {{ background-color: #FFFFFF; border-radius: 12px; border: 1px solid #E5E3EA; padding: 32px; max-width: 520px; margin: 0 auto; }}
            .brand {{ font-size: 20px; font-weight: 800; color: #292A3A; margin-bottom: 20px; }}
            .brand span {{ color: #72759A; }}
            .btn {{ display: inline-block; background-color: #4F5278; color: #FFFFFF; text-decoration: none; padding: 12px 24px; border-radius: 6px; font-weight: 600; margin: 20px 0; }}
            .footer {{ font-size: 12px; color: #737487; margin-top: 24px; border-top: 1px solid #E5E3EA; padding-top: 16px; }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="brand">estate<span>flow</span> <span style="font-size: 11px; background: #E8E7F0; color: #4F5278; padding: 2px 6px; border-radius: 4px; font-weight: 700;">CRM</span></div>
            <h2>Password Reset</h2>
            <p>Hello {recipient_name},</p>
            <p>A password reset was requested for your account by an authorized administrator.</p>
            <a href="{reset_url}" class="btn" style="color: #ffffff;">Set New Password</a>
            <div class="footer">
                If you did not expect this request, contact your Super Admin immediately.<br>
                G² Brothers CRM
            </div>
        </div>
    </body>
    </html>
    """
    return await send_email(to_email, subject, html)


async def send_task_assigned_email(
    to_email: str,
    assignee_name: str,
    assigner_name: str,
    task_id: str,
    title: str,
    priority: str = "medium",
    task_type: str = "general_task",
    due_minutes: int = 60,
    client_name: Optional[str] = None,
    client_phone: Optional[str] = None,
    property_id: Optional[str] = None,
    instructions: Optional[str] = None,
) -> dict:
    """Notify an executive/admin via email when a new task is assigned to them."""
    esc = html_lib.escape
    subject = f"New Task Assigned (#{task_id}): {title} — G² Brothers CRM"
    priority_label = priority.upper()
    priority_bg = "#FEE2E2" if priority in ("urgent", "high") else "#EFF6FF"
    priority_fg = "#B91C1C" if priority in ("urgent", "high") else "#1D4ED8"
    type_label = task_type.replace("_", " ").title()

    details_rows = ""
    if client_name:
        details_rows += f"<tr><td style='padding:6px 0;color:#64748B;'>Client</td><td style='padding:6px 0;font-weight:600;'>{esc(client_name)}</td></tr>"
    if client_phone:
        details_rows += f"<tr><td style='padding:6px 0;color:#64748B;'>Client Phone</td><td style='padding:6px 0;font-weight:600;'>{esc(client_phone)}</td></tr>"
    if property_id:
        details_rows += f"<tr><td style='padding:6px 0;color:#64748B;'>Property ID</td><td style='padding:6px 0;font-weight:600;'>#{esc(property_id)}</td></tr>"

    notes_block = ""
    if instructions:
        notes_block = f"""
        <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:12px;margin-top:14px;">
            <div style="font-size:11px;font-weight:700;color:#475569;margin-bottom:4px;">INSTRUCTIONS</div>
            <div style="font-size:13px;color:#1E293B;">{esc(instructions)}</div>
        </div>
        """

    html = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#F8FAFC;color:#0F172A;padding:24px;">
        <div style="background:#FFFFFF;border-radius:12px;border:1px solid #E2E8F0;padding:28px;max-width:540px;margin:0 auto;">
            <div style="font-size:18px;font-weight:800;color:#0F172A;margin-bottom:14px;">
                G² Brothers CRM <span style="font-size:11px;background:{priority_bg};color:{priority_fg};padding:3px 8px;border-radius:10px;margin-left:8px;">{priority_label}</span>
            </div>
            <h2 style="margin:0 0 8px 0;font-size:17px;color:#1D4ED8;">New Task Assigned: {esc(title)}</h2>
            <p style="margin:0 0 16px 0;font-size:13px;color:#475569;">
                Hello <strong>{esc(assignee_name)}</strong>, <strong>{esc(assigner_name)}</strong> assigned a new task to you.
            </p>
            <table style="width:100%;border-collapse:collapse;font-size:13px;border-top:1px solid #F1F5F9;">
                <tr><td style="padding:6px 0;color:#64748B;">Task ID</td><td style="padding:6px 0;font-weight:700;">#{esc(task_id)}</td></tr>
                <tr><td style="padding:6px 0;color:#64748B;">Type</td><td style="padding:6px 0;font-weight:600;">{esc(type_label)}</td></tr>
                <tr><td style="padding:6px 0;color:#64748B;">Time Limit</td><td style="padding:6px 0;font-weight:600;">{due_minutes} minutes</td></tr>
                {details_rows}
            </table>
            {notes_block}
            <div style="margin-top:20px;">
                <a href="{settings.WEB_URL}" style="display:inline-block;background:#1D4ED8;color:#FFFFFF;text-decoration:none;padding:10px 20px;border-radius:8px;font-weight:700;font-size:13px;">
                    Open G² Brothers CRM
                </a>
            </div>
            <div style="font-size:11px;color:#94A3B8;margin-top:20px;border-top:1px solid #F1F5F9;padding-top:12px;">
                Please open the mobile app or web portal to acknowledge and complete this task.
            </div>
        </div>
    </body>
    </html>
    """
    return await send_email(to_email, subject, html)


async def send_task_completed_email(
    to_email: str,
    assigner_name: str,
    completed_by_name: str,
    task_id: str,
    title: str,
    remarks: Optional[str] = None,
) -> dict:
    """Notify the assigner via email when an assigned task is completed."""
    esc = html_lib.escape
    subject = f"Task Completed (#{task_id}): {title} — G² Brothers CRM"
    remarks_html = f"<p style='background:#ECFDF5;border:1px solid #A7F3D0;padding:10px;border-radius:8px;font-size:13px;color:#065F46;'><strong>Remarks:</strong> {esc(remarks)}</p>" if remarks else ""

    html = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#F8FAFC;color:#0F172A;padding:24px;">
        <div style="background:#FFFFFF;border-radius:12px;border:1px solid #E2E8F0;padding:28px;max-width:540px;margin:0 auto;">
            <div style="font-size:18px;font-weight:800;color:#0F172A;margin-bottom:14px;">
                G² Brothers CRM <span style="font-size:11px;background:#DCFCE7;color:#166534;padding:3px 8px;border-radius:10px;margin-left:8px;">COMPLETED</span>
            </div>
            <h2 style="margin:0 0 8px 0;font-size:17px;color:#059669;">Task Completed: {esc(title)}</h2>
            <p style="margin:0 0 14px 0;font-size:13px;color:#475569;">
                Hello <strong>{esc(assigner_name)}</strong>, <strong>{esc(completed_by_name)}</strong> has marked Task <strong>#{esc(task_id)}</strong> as completed.
            </p>
            {remarks_html}
            <div style="margin-top:18px;">
                <a href="{settings.WEB_URL}" style="display:inline-block;background:#059669;color:#FFFFFF;text-decoration:none;padding:10px 20px;border-radius:8px;font-weight:700;font-size:13px;">
                    View in CRM
                </a>
            </div>
        </div>
    </body>
    </html>
    """
    return await send_email(to_email, subject, html)
