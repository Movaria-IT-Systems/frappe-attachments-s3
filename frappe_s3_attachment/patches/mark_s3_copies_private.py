import frappe

from frappe_s3_attachment.controller import PRIVATE_URL_PREFIX, _escape_like


def execute():
    """
    Files served through generate_file are private S3 objects, but copies made
    by amend or create_attachment_copy were saved with is_private 0, which lets
    every user read them.
    """
    frappe.db.sql(
        """UPDATE `tabFile` SET is_private=1
        WHERE is_private=0 AND file_url LIKE %s""",
        (_escape_like(PRIVATE_URL_PREFIX + '?') + '%',),
    )
