import frappe

from frappe_s3_attachment.controller import (
    PRIVATE_URL_PREFIX,
    _escape_like,
    get_file_rows_for_key,
    is_trusted_row,
    parse_private_url,
)


def execute():
    """
    Only File rows with the S3 key as content_hash grant access to the object
    now. Saving an S3 File used to clear content_hash, so some uploads and
    copies lost it. Give it back to a row that is the only one using its
    object (the upload itself), or whose owner can read a row that carries it.
    """
    rows = frappe.db.sql(
        """SELECT name, owner, file_url FROM `tabFile`
        WHERE content_hash IS NULL AND file_url LIKE %s""",
        (_escape_like(PRIVATE_URL_PREFIX + '?') + '%',),
        as_dict=True,
    )
    for row in rows:
        key, _ = parse_private_url(row.file_url)
        if not key:
            continue
        carriers = [
            other.name for other in get_file_rows_for_key(key)
            if other.name != row.name and is_trusted_row(other, key)
        ]
        if carriers and not any(
            frappe.has_permission('File', 'read', doc=name, user=row.owner) for name in carriers
        ):
            continue
        frappe.db.set_value('File', row.name, 'content_hash', key, update_modified=False)
