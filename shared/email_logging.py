"""Wrap the configured email transport without logging message content or recipients."""
import json
import logging

from django.conf import settings
from django.core.mail import get_connection
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger('dcm.email')


class LoggingEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently)
        self.transport = get_connection(settings.EMAIL_DELIVERY_BACKEND, fail_silently=fail_silently, **kwargs)

    def open(self):
        return self.transport.open()

    def close(self):
        return self.transport.close()

    def send_messages(self, email_messages):
        messages = list(email_messages or [])
        if not messages:
            return 0
        logger.info(json.dumps({'event': 'email_attempt', 'messages': len(messages)}))
        try:
            sent = self.transport.send_messages(messages)
        except Exception:
            # Provider exception text can contain addresses or credentials.
            logger.error(json.dumps({'event': 'email_failed', 'messages': len(messages)}))
            raise
        logger.log(logging.INFO if sent == len(messages) else logging.ERROR,
                   json.dumps({'event': 'email_transport_result', 'attempted': len(messages), 'accepted': sent}))
        return sent
