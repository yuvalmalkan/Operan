"""Sending the verification codes by email."""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import List, Tuple

log = logging.getLogger("operan.server")


class Mailer:
    """Sends verification codes through the server's Gmail account. In dev mode the code goes to
    the server log (and to ``outbox``, for tests) instead of being sent."""

    def __init__(self, address: str = "", app_password: str = "", dev_mode: bool = True):
        self.address = address
        self.app_password = app_password
        self.dev_mode = dev_mode
        self.outbox: List[Tuple[str, str]] = []

    @classmethod
    def from_env(cls) -> "Mailer":
        """Settings come from the environment (loaded from a 0600 .env file), never from the code."""
        address, password = os.environ.get("OPERAN_GMAIL", ""), os.environ.get("OPERAN_GMAIL_APP_PASSWORD", "")
        return cls(address, password, dev_mode=not (address and password))

    def send_code(self, email: str, code: str) -> bool:
        if self.dev_mode:
            self.outbox.append((email, code))
            log.info("dev mode: verification code for %s is %s", email, code)
            return True
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.address, email, "Operan verification code"
        msg.set_content("Your Operan verification code is %s. It is valid for 10 minutes." % code)
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=10) as smtp:
                smtp.login(self.address, self.app_password)
                smtp.send_message(msg)
            return True
        except (smtplib.SMTPException, OSError) as e:
            log.warning("could not send a verification email: %s", e.__class__.__name__)
            return False
