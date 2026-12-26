# -*- coding: utf-8 -*-
"""
Patches of Frappe functions that render PDFs, so S3 images in them follow
the permissions of the user the PDF is made for.

apply() runs when the package is imported and from the before_request and
before_job hooks: with developer_mode off, hooks come from the cache and a
forked RQ job may never import this app before it renders a print.
"""
from __future__ import unicode_literals

from functools import cached_property

import frappe

_MARK = "_frappe_s3_attachment"
# Function in frappe.utils.pdf and the value of `pdf_generator` it answers to (Frappe 16).
_OTHER_GENERATORS = (("get_chrome_pdf", "chrome"), ("get_plutoprint_pdf", "PlutoPrint"))


def apply():
    """Install every patch once per process. Safe to call repeatedly."""
    for patch in (_patch_pdf, _patch_email_queue, _patch_auto_repeat):
        try:
            patch()
        except Exception:
            frappe.logger("frappe_s3_attachment").exception("could not apply %s", patch.__name__)


def is_applied():
    import frappe.utils.pdf as pdf
    from frappe.automation.doctype.auto_repeat.auto_repeat import AutoRepeat
    from frappe.email.doctype.email_queue.email_queue import SendMailContext

    generators = [getattr(pdf, name) for name, _generator in _OTHER_GENERATORS if hasattr(pdf, name)]
    return all(
        getattr(func, _MARK, False)
        for func in (
            pdf.inline_private_images,
            SendMailContext.attachments.func,
            AutoRepeat.send_notification,
            *generators,
        )
    )


def _mark(func):
    setattr(func, _MARK, True)
    return func


def _patch_pdf():
    import frappe.utils.pdf as pdf

    original = pdf.inline_private_images
    if getattr(original, _MARK, False):
        return

    @_mark
    def inline_private_images(html):
        from frappe_s3_attachment.controller import inline_s3_images

        return original(inline_s3_images(html))

    pdf.inline_private_images = inline_private_images

    # Frappe 16 has two more PDF generators. They load images by their address and
    # never call inline_private_images, so a private S3 image would be missing.
    for name, generator_name in _OTHER_GENERATORS:
        generator = getattr(pdf, name, None)
        if generator is not None and not getattr(generator, _MARK, False):
            setattr(pdf, name, _with_s3_images(generator, generator_name))


def _with_s3_images(generator, generator_name):
    @_mark
    def render(print_format, html, options, output, pdf_generator=None):
        # Frappe asks every generator in turn; only the one that is meant renders.
        if pdf_generator == generator_name:
            from frappe_s3_attachment.controller import inline_s3_images

            html = inline_s3_images(html)
        return generator(print_format, html, options, output, pdf_generator=pdf_generator)

    render.__name__ = getattr(generator, "__name__", render.__name__)
    return render


def _patch_email_queue():
    from frappe.email.doctype.email_queue.email_queue import SendMailContext

    original = SendMailContext.attachments.func
    if getattr(original, _MARK, False):
        return

    @_mark
    def attachments(self):
        """
        The flush job renders prints attached to queued emails (attach
        document print, notifications) as Administrator; S3 images in them
        are decided with the permissions of the user who queued the email.
        """
        from frappe_s3_attachment.controller import email_queue_user, inline_images_as

        with inline_images_as(email_queue_user(self.queue_doc)):
            return original(self)

    prop = cached_property(attachments)
    prop.__set_name__(SendMailContext, "attachments")
    SendMailContext.attachments = prop


def _patch_auto_repeat():
    from frappe.automation.doctype.auto_repeat.auto_repeat import AutoRepeat

    original = AutoRepeat.send_notification
    if getattr(original, _MARK, False):
        return

    @_mark
    def send_notification(self, new_doc):
        """
        The daily scheduler job prints the new document as Administrator;
        S3 images in it follow the users who set up the Auto Repeat and its
        reference document.
        """
        from frappe_s3_attachment.controller import auto_repeat_users, inline_images_as

        with inline_images_as(auto_repeat_users(self)):
            return original(self, new_doc)

    AutoRepeat.send_notification = send_notification
