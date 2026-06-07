"""
Optional Notification Module for OpsInsights
Sends alerts when new incidents are detected.

Usage:
  from notify import send_notifications
  
  if incident_detected:
      send_notifications(issue_dict, analysis_result_dict)

Configuration (in .env):
  SLACK_WEBHOOK_URL=https://hooks.slack.com/services/YOUR/WEBHOOK/URL
  EMAIL_SMTP_HOST=smtp.gmail.com
  EMAIL_SMTP_PORT=587
  EMAIL_FROM=opsinsights@example.com
  EMAIL_TO=dba-team@example.com
  EMAIL_PASSWORD=your_app_password
"""
import os
import json
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Dict, Any

try:
    import requests
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False


def send_slack_notification(issue: Dict[str, Any], analysis: Dict[str, Any]) -> bool:
    """
    Send incident notification to Slack webhook.
    Returns True if sent successfully, False otherwise.
    """
    webhook_url = os.getenv('SLACK_WEBHOOK_URL')
    if not webhook_url or not REQUESTS_AVAILABLE:
        return False
    
    # Build Slack message
    confidence_pct = analysis.get('confidence', 0) * 100
    root_cause = analysis.get('root_cause', 'Unknown')
    evidence = analysis.get('evidence', [])
    actions = analysis.get('recommended_actions', [])
    
    # Color based on confidence
    if confidence_pct >= 80:
        color = "#d9534f"  # red (high confidence = serious issue)
    elif confidence_pct >= 50:
        color = "#f0ad4e"  # orange
    else:
        color = "#5bc0de"  # blue (low confidence = uncertain)
    
    slack_payload = {
        "text": f"🚨 *SQL Performance Issue Detected*",
        "attachments": [
            {
                "color": color,
                "fields": [
                    {"title": "Issue Type", "value": issue['issue_type'], "short": True},
                    {"title": "Job Name", "value": issue['job_name'], "short": True},
                    {"title": "Root Cause", "value": root_cause, "short": False},
                    {"title": "Confidence", "value": f"{confidence_pct:.0f}%", "short": True},
                    {"title": "Duration Change", 
                     "value": f"{issue['current']:.0f}s (was {issue['baseline']:.0f}s)", 
                     "short": True},
                ],
                "text": f"*Evidence:*\n• " + "\n• ".join(evidence[:3]),
                "footer": "OpsInsights AI Diagnostic",
            }
        ]
    }
    
    try:
        response = requests.post(webhook_url, json=slack_payload, timeout=10)
        return response.status_code == 200
    except Exception as e:
        print(f"  ⚠️  Slack notification failed: {e}")
        return False


def send_email_notification(issue: Dict[str, Any], analysis: Dict[str, Any]) -> bool:
    """
    Send incident notification via email.
    Returns True if sent successfully, False otherwise.
    """
    smtp_host = os.getenv('EMAIL_SMTP_HOST')
    smtp_port = int(os.getenv('EMAIL_SMTP_PORT', '587'))
    from_addr = os.getenv('EMAIL_FROM')
    to_addr = os.getenv('EMAIL_TO')
    password = os.getenv('EMAIL_PASSWORD')
    
    if not all([smtp_host, from_addr, to_addr, password]):
        return False
    
    # Build email
    confidence_pct = analysis.get('confidence', 0) * 100
    root_cause = analysis.get('root_cause', 'Unknown')
    evidence = analysis.get('evidence', [])
    actions = analysis.get('recommended_actions', [])
    
    subject = f"🚨 SQL Alert: {issue['issue_type']} on {issue['job_name']}"
    
    body = f"""
SQL Performance Issue Detected

Issue Type: {issue['issue_type']}
Job Name: {issue['job_name']}
Current Duration: {issue['current']:.0f}s (baseline: {issue['baseline']:.0f}s)

Root Cause: {root_cause}
Confidence: {confidence_pct:.0f}%

Evidence:
{''.join(f'  • {e}' + chr(10) for e in evidence)}

Recommended Actions:
{''.join(f'  {i}. {a}' + chr(10) for i, a in enumerate(actions, 1))}

---
OpsInsights AI Diagnostic System
    """.strip()
    
    msg = MIMEMultipart()
    msg['From'] = from_addr
    msg['To'] = to_addr
    msg['Subject'] = subject
    msg.attach(MIMEText(body, 'plain'))
    
    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls()
            server.login(from_addr, password)
            server.send_message(msg)
        return True
    except Exception as e:
        print(f"  ⚠️  Email notification failed: {e}")
        return False


def send_notifications(issue: Dict[str, Any], analysis: Dict[str, Any]) -> None:
    """
    Send notifications via all configured channels.
    
    Args:
        issue: Issue dict from register_issue()
        analysis: Parsed JSON result from AI (with keys: root_cause, confidence, etc.)
    """
    sent_any = False
    
    if send_slack_notification(issue, analysis):
        print("  ✅ Slack notification sent")
        sent_any = True
    
    if send_email_notification(issue, analysis):
        print("  ✅ Email notification sent")
        sent_any = True
    
    if not sent_any:
        # No notifications configured - silent (not an error)
        pass
