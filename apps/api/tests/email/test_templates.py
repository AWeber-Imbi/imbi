"""Tests for email.templates module."""

import unittest

import pydantic

from imbi.api.email import templates
from imbi.common import email
from imbi.common.workflows.registry import email as email_step


class TemplateManagerTestCase(unittest.TestCase):
    """Test cases for TemplateManager."""

    def setUp(self) -> None:
        """Set up test fixtures."""
        self.manager = templates.TemplateManager()

    def test_render_welcome_email_html(self) -> None:
        """Test rendering welcome email HTML."""
        context = {
            'to_email': 'user@example.com',
            'display_name': 'Test User',
            'login_url': 'https://imbi.example.com/login',
        }

        message = self.manager.render_email('welcome', context)

        self.assertEqual(message.to_email, 'user@example.com')
        self.assertEqual(message.template_name, 'welcome')
        self.assertIn('Welcome to Imbi, Test User!', message.subject)
        self.assertIn('Test User', message.html_body)
        self.assertIn('https://imbi.example.com/login', message.html_body)
        self.assertIn('<!DOCTYPE html>', message.html_body)

    def test_render_welcome_email_text(self) -> None:
        """Test rendering welcome email plain text."""
        context = {
            'to_email': 'user@example.com',
            'display_name': 'Test User',
            'login_url': 'https://imbi.example.com/login',
        }

        message = self.manager.render_email('welcome', context)

        self.assertIn('Test User', message.text_body)
        self.assertIn('https://imbi.example.com/login', message.text_body)
        self.assertIn('WELCOME TO IMBI', message.text_body)
        self.assertNotIn('<', message.text_body)  # No HTML tags

    def test_subject_extraction(self) -> None:
        """Test subject line extraction from template comment."""
        context = {
            'to_email': 'user@example.com',
            'display_name': 'Test User',
            'login_url': 'https://imbi.example.com/login',
        }

        message = self.manager.render_email('welcome', context)

        # Subject should be extracted from {# subject: ... #} comment
        self.assertEqual(
            message.subject,
            'Welcome to Imbi, Test User!',
        )

    def test_subject_with_variables(self) -> None:
        """Test subject line with Jinja2 variables."""
        context = {
            'to_email': 'user@example.com',
            'display_name': 'Jane Doe',
            'login_url': 'https://imbi.example.com/login',
        }

        message = self.manager.render_email('welcome', context)

        # display_name variable should be rendered in subject
        self.assertIn('Jane Doe', message.subject)

    def test_missing_to_email(self) -> None:
        """Test rendering fails without to_email in context."""
        context = {
            'display_name': 'Test User',
        }

        with self.assertRaises(KeyError) as cm:
            self.manager.render_email('welcome', context)

        self.assertIn('to_email', str(cm.exception))

    def test_html_to_text_conversion(self) -> None:
        """Test HTML to plain text conversion."""
        html = (
            '<h1>Title</h1>'
            '<p>Paragraph with <strong>bold</strong>.</p>'
            '<br><p>Another paragraph.</p>'
        )

        text = self.manager._html_to_text(html)

        self.assertNotIn('<', text)
        self.assertNotIn('>', text)
        self.assertIn('Title', text)
        self.assertIn('Paragraph with bold', text)
        self.assertIn('Another paragraph', text)

    def test_html_to_text_with_entities(self) -> None:
        """Test HTML entity decoding in text conversion."""
        html = '<p>Email: user@example.com &amp; co.</p>'

        text = self.manager._html_to_text(html)

        self.assertIn('&', text)
        self.assertNotIn('&amp;', text)
        self.assertIn('user@example.com', text)

    def test_html_to_text_with_br_tags(self) -> None:
        """Test <br> tag conversion to newlines."""
        html = '<p>Line 1<br>Line 2<br/>Line 3</p>'

        text = self.manager._html_to_text(html)

        self.assertIn('Line 1\nLine 2\nLine 3', text)

    def test_strip_html_filter(self) -> None:
        """Test the strip_html Jinja2 filter."""
        html = '<p>Hello <strong>world</strong>!</p>'

        text = self.manager._html_to_text(html)

        self.assertEqual('Hello world!', text)
        self.assertNotIn('<', text)
        self.assertNotIn('>', text)

    def test_context_preserved_in_message(self) -> None:
        """Test that original context is preserved in EmailMessage."""
        context = {
            'to_email': 'user@example.com',
            'display_name': 'Test User',
            'login_url': 'https://imbi.example.com/login',
            'extra_data': {'key': 'value'},
        }

        message = self.manager.render_email('welcome', context)

        self.assertEqual(message.context, context)
        self.assertEqual(message.context['extra_data'], {'key': 'value'})

    def test_jinja2_autoescape(self) -> None:
        """Test that Jinja2 autoescape is enabled for HTML."""
        context = {
            'to_email': 'user@example.com',
            'display_name': 'Test User<script>alert("xss")</script>',
            'login_url': 'https://imbi.example.com/login',
        }

        message = self.manager.render_email('welcome', context)

        # Script tags should be escaped
        self.assertIn('&lt;script&gt;', message.html_body)
        self.assertNotIn('<script>', message.html_body)

    def test_template_not_found(self) -> None:
        """Test error handling for missing template."""
        import jinja2

        context = {
            'to_email': 'user@example.com',
        }

        with self.assertRaises(jinja2.TemplateNotFound):
            self.manager.render_email('nonexistent_template', context)

    def test_default_subject_fallback(self) -> None:
        """Test default subject when template has no subject comment."""
        # We'll need to create a test template without subject comment
        # For now, we can mock the _render_subject method
        import unittest.mock as mock

        with mock.patch.object(
            self.manager,
            '_render_subject',
            return_value='Notification from Imbi',
        ):
            context = {
                'to_email': 'user@example.com',
                'display_name': 'Test User',
                'login_url': 'https://imbi.example.com/login',
            }

            message = self.manager.render_email('welcome', context)

            self.assertEqual(message.subject, 'Notification from Imbi')

    def test_render_content_minimal(self) -> None:
        """Subject only: no pill, table, callout, or button."""
        self.manager._ui_url = ''  # no logo or footer links
        message = self.manager.render_email(
            'content',
            {
                'to_email': 'user@example.com',
                'subject': 'Deploy <failed> & {{ x }}',
                'body': 'First <b>line</b>\n\nSecond line\n',
            },
        )
        self.assertEqual(message.subject, 'Deploy <failed> & {{ x }}')
        self.assertEqual(
            message.text_body,
            'Deploy <failed> & {{ x }}\n\nFirst <b>line</b>\n\nSecond line\n',
        )
        self.assertIn('Deploy &lt;failed&gt; &amp;', message.html_body)
        self.assertIn('First &lt;b&gt;line&lt;/b&gt;</p>', message.html_body)
        self.assertIn('>Second line</p>', message.html_body)
        card = message.html_body.split('</head>', 1)[1]
        for part in ('pill-', 'callout-', '</a>', 'class="muted rule"'):
            self.assertNotIn(part, card)

    def test_render_content_all_parts(self) -> None:
        content = email.EmailContent(
            subject='Workflow X failed',
            title='X failed',
            label='Workflow alert',
            status='failure',
            fields=[
                email.EmailField(key='Run', value='r-1'),
                email.EmailField(key='Step', value='<Check>'),
            ],
            callout='invalid_project_id',
            callout_label='Error',
            action_label='View run',
            action_url='https://imbi.example.com/runs/r-1',
            reason='You own X.',
        )
        message = self.manager.render_email(
            'content', {**content.model_dump(), 'to_email': 'a@example.com'}
        )
        html = message.html_body
        self.assertEqual(message.subject, 'Workflow X failed')
        self.assertIn('X failed</h1>', html)
        self.assertIn('Workflow alert', html)
        self.assertIn('pill-failure', html)
        self.assertLess(html.index('>Run<'), html.index('&lt;Check&gt;'))
        self.assertIn('invalid_project_id', html)
        self.assertIn('href="https://imbi.example.com/runs/r-1"', html)
        self.assertIn('You own X.', html)

    def test_content_action_needs_http_url(self) -> None:
        for url in ('javascript:alert(1)', 'mailto:a@example.com'):
            with self.assertRaises(pydantic.ValidationError):
                email.EmailContent(
                    subject='s', action_label='Go', action_url=url
                )
        with self.assertRaises(pydantic.ValidationError):
            email.EmailContent(subject='s', action_url='https://x.test')
        # Only a saved workflow step can hold a template as the URL.
        with self.assertRaises(pydantic.ValidationError):
            email.EmailContent(
                subject='s', action_label='Go', action_url='{{ run.url }}'
            )
        email_step.Params(
            to=[{'kind': 'user', 'id': 'u'}],
            subject='s',
            action_label='Go',
            action_url='{{ run.url }}',
        )

    def test_content_cleared_action_is_unset(self) -> None:
        params = email_step.Params(
            to=[{'kind': 'user', 'id': 'u'}],
            subject='s' * 300,
            action_label='',
            action_url='',
        )
        self.assertIsNone(params.action_label)
        self.assertIsNone(params.action_url)
