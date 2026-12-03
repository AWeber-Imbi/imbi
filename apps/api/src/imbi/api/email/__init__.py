"""Email sending module for Imbi transactional emails.

This module provides email sending capabilities including:
- Password reset emails
- Welcome emails for new users
- Email verification
- Security alerts

The module uses SMTP for email delivery with retry logic. All emails are
rendered using Jinja2 templates with both HTML and plain text versions.
"""

import html
import logging
from urllib import parse

from imbi.api.auth import password
from imbi.common import graph, iggy

from .client import EmailClient
from .dependencies import InjectEmailClient, InjectTemplateManager
from .templates import TemplateManager

from . import models  # isort: skip

LOGGER = logging.getLogger(__name__)

__all__ = [
    'EmailClient',
    'InjectEmailClient',
    'InjectTemplateManager',
    'TemplateManager',
    'send_password_reset',
    'send_welcome_email',
    'send_workflow_email',
]


async def send_welcome_email(
    email_client: EmailClient,
    template_manager: TemplateManager,
    *,
    username: str,
    email: str,
    display_name: str,
    login_url: str,
) -> models.EmailAudit:
    """Send a welcome email to a new user.

    Args:
        email_client: SMTP client for sending emails.
        template_manager: Jinja2 template renderer.
        username: User's username
        email: User's email address
        display_name: User's display name for personalization
        login_url: URL for user to log in

    Returns:
        EmailAudit record with send status

    """
    LOGGER.info('Sending welcome email to %s', email)

    # Render template
    message = template_manager.render_email(
        'welcome',
        {
            'to_email': email,
            'username': username,
            'display_name': display_name,
            'login_url': login_url,
        },
    )

    # Send email
    audit = await email_client.send_email(message)

    # Save audit to ClickHouse
    await _save_audit(audit)

    LOGGER.info(
        'Welcome email to %s: status=%s',
        email,
        audit.status,
    )

    return audit


async def send_password_reset(
    email_client: EmailClient,
    template_manager: TemplateManager,
    db: graph.Graph,
    *,
    username: str,
    email: str,
    display_name: str,
    reset_url_base: str,
) -> tuple[models.PasswordResetToken, models.EmailAudit]:
    """Send a password reset email with a secure token.

    Args:
        email_client: SMTP client for sending emails.
        template_manager: Jinja2 template renderer.
        db: Graph database connection for storing the reset token.
        username: User's username
        email: User's email address
        display_name: User's display name for personalization
        reset_url_base: Base URL for password reset page (token appended)

    Returns:
        Tuple of (PasswordResetToken, EmailAudit)

    """
    LOGGER.info('Sending password reset email to %s', email)

    # Create password reset token
    token_model = models.PasswordResetToken.create(
        username=username,
        email=email,
    )

    # Store only the hash of the token. The email has the token.
    await db.merge(
        token_model.model_copy(
            update={'token': password.reset_token_hash(token_model.token)}
        )
    )
    LOGGER.debug('Password reset token stored in graph for %s', username)

    # Build reset URL with token (handle existing query params)
    parsed = parse.urlparse(reset_url_base)
    query_params = parse.parse_qs(parsed.query)
    query_params['token'] = [token_model.token]
    new_query = parse.urlencode(query_params, doseq=True)
    reset_url = parse.urlunparse(parsed._replace(query=new_query))

    # Render template
    message = template_manager.render_email(
        'password_reset',
        {
            'to_email': email,
            'display_name': display_name,
            'reset_url': reset_url,
        },
    )

    # Send email
    audit = await email_client.send_email(message)

    # Save audit to ClickHouse
    await _save_audit(audit)

    LOGGER.info(
        'Password reset email to %s: status=%s',
        email,
        audit.status,
    )

    return token_model, audit


async def send_workflow_email(
    email_client: EmailClient,
    *,
    to_email: str,
    subject: str,
    body: str,
    organization_id: str,
    template_name: str = 'workflow',
) -> models.EmailAudit:
    """Send the plain-text message of a workflow email step (ADR 0021).

    The caller resolves the recipients: Imbi users and teams of the
    workflow's organization only. Other plain-text notices use it with
    their own ``template_name``, which the audit record keeps.
    """
    audit = await email_client.send_email(
        models.EmailMessage(
            to_email=to_email,
            subject=subject,
            text_body=body,
            html_body='<pre>' + html.escape(body) + '</pre>',
            template_name=template_name,
        )
    )
    audit.organization_id = organization_id
    await _save_audit(audit)
    return audit


async def _save_audit(audit: models.EmailAudit) -> None:
    """Publish the email audit record to the ``email_audit`` stream.

    Args:
        audit: Email audit record to save

    """
    try:
        await iggy.publish('email_audit', 'email', [audit])
        LOGGER.debug('Email audit published: %s', audit.to_email)
    except iggy.PublishError as err:
        # Log error but don't fail the email send
        LOGGER.warning(
            'Failed to publish email audit: %s',
            err,
        )
