# -*- coding: utf-8 -*-
from __future__ import unicode_literals

__version__ = '0.0.4'

try:
    import frappe.utils.pdf as _frappe_pdf

    _original_inline_private_images = _frappe_pdf.inline_private_images

    def _inline_with_s3(html):
        from frappe_s3_attachment.controller import inline_s3_images
        html = inline_s3_images(html)
        return _original_inline_private_images(html)

    _frappe_pdf.inline_private_images = _inline_with_s3
except Exception:
    pass

try:
    from functools import cached_property as _cached_property

    from frappe.email.doctype.email_queue.email_queue import SendMailContext as _SendMailContext

    _original_email_attachments = _SendMailContext.attachments.func

    def _email_attachments_as_sender(self):
        """
        The flush job renders prints attached to queued emails (attach
        document print, notifications) as Administrator; S3 images in them
        are decided with the permissions of the user who queued the email.
        """
        from frappe_s3_attachment.controller import email_queue_user, inline_images_as
        with inline_images_as(email_queue_user(self.queue_doc)):
            return _original_email_attachments(self)

    _email_attachments = _cached_property(_email_attachments_as_sender)
    _email_attachments.__set_name__(_SendMailContext, 'attachments')
    _SendMailContext.attachments = _email_attachments
except Exception:
    pass
