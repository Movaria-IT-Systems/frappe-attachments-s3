import frappe

from frappe_s3_attachment.controller import (
    PRIVATE_URL_PREFIX,
    S3Operations,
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
    Rows of an object that several rows use and none carries are left alone
    and listed in the Error Log for a manual check.
    """
    try:
        public_prefix = S3Operations().get_public_prefix()
    except Exception:
        public_prefix = None

    rows = frappe.db.sql(
        """SELECT name, owner, file_url FROM `tabFile`
        WHERE content_hash IS NULL AND file_url LIKE %s""",
        (_escape_like(PRIVATE_URL_PREFIX + '?') + '%',),
        as_dict=True,
    )
    unclear = []
    for row in rows:
        key, _ = parse_private_url(row.file_url)
        if not key:
            continue
        others = [other for other in get_file_rows_for_key(key, public_prefix) if other.name != row.name]
        carriers = [other.name for other in others if is_trusted_row(other, key)]
        if others and not any(
            frappe.has_permission('File', 'read', doc=name, user=row.owner) for name in carriers
        ):
            if not carriers:
                unclear.append(row.name)
            continue
        frappe.db.set_value('File', row.name, 'content_hash', key, update_modified=False)

    if unclear:
        frappe.log_error(
            title="S3 Files Without Access",
            message=(
                "These File rows share an S3 object that no row carries, so they "
                "grant no access. Set content_hash to the S3 key on the original "
                "upload if it is one of them:\n" + "\n".join(unclear)
            ),
        )
