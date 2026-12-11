import frappe
from frappe.core.doctype.file.file import File


class S3File(File):
    def before_insert(self):
        """Frappe unquotes file_url and takes the file name from its last path
        segment, which garbles a generate_file URL whose name contains & # + or %.
        Take the name from the URL and keep the URL quoted."""
        from frappe_s3_attachment.controller import parse_private_url, private_file_url

        key, url_file_name = parse_private_url(self.file_url)
        if key and not self.file_name:
            self.file_name = url_file_name or key.rsplit('/', 1)[-1]
        super().before_insert()
        if key:
            self.file_url = private_file_url(key, url_file_name or self.file_name)

    def validate(self):
        before = self.get_doc_before_save()
        file_url = self.file_url
        super().validate()
        if self.is_folder:
            return
        if before is None or file_url != before.file_url:
            self._quote_s3_url(file_url)
        self.validate_s3_object_access(before)

    def _quote_s3_url(self, file_url):
        from frappe_s3_attachment.controller import parse_private_url, private_file_url

        key, url_file_name = parse_private_url(file_url)
        if key:
            self.file_url = private_file_url(key, url_file_name or self.file_name)

    def validate_s3_object_access(self, before):
        """
        A File row that points at an S3 object grants read access to it
        (generate_file, inline images, get_content) only if it carries the key
        as content_hash. Uploads get it from file_upload_to_s3; a new or moved
        URL gets it only if the user may already read the object, otherwise
        the save is refused. Frappe clears content_hash of remote files on
        every save, so an unchanged row keeps the value it had.
        """
        from frappe_s3_attachment.controller import can_read_key, get_file_rows_for_key, is_trusted_row

        s3 = self._get_s3_for_url(self.file_url)
        if not s3:
            return
        key = s3.get_key(self.file_url)
        if not key:
            return

        if before is not None and s3.get_key(before.file_url) == key:
            if is_trusted_row(before, key):
                self.content_hash = key
                return
            if self.file_url == before.file_url:
                self.content_hash = None
                return
            # A row that does not carry the object and changes its URL is
            # checked like a new one.

        public_prefix = s3.get_public_prefix()
        rows = get_file_rows_for_key(key, public_prefix)
        user = frappe.session.user
        # Administrator in a background job or other non-interactive code
        # often saves values that users typed (Attach fields of duplicated or
        # repeated documents), so only an interactive Administrator may link
        # an object nobody can read yet.
        interactive_admin = user == "Administrator" and getattr(frappe.local, "request", None) is not None
        if interactive_admin or can_read_key(s3, key, exclude=self.name, rows=rows):
            self.content_hash = key if self._may_carry(key, rows, public_prefix) else None
        elif (self.flags.ignore_permissions or user == "Administrator") and user != "Guest":
            # System code may link a file the user cannot read; the row then
            # stays a plain pointer that grants nothing.
            self.content_hash = None
        else:
            frappe.throw(
                frappe._("You do not have permission to access this file"),
                frappe.PermissionError,
            )

    def _may_carry(self, key, rows, public_prefix):
        """
        The public bucket URL works only while the object is public-read,
        that is while another row that carries it uses that URL. A row with
        the public URL of a private object would get is_private 0 and make
        the object readable for every user through generate_file.
        """
        from frappe_s3_attachment.controller import is_trusted_row

        if not self.file_url.startswith(public_prefix):
            return True
        return any(
            row.name != self.name and is_trusted_row(row, key) and row.file_url.startswith(public_prefix)
            for row in rows
        )

    @staticmethod
    def _get_s3_for_url(file_url):
        """S3Operations if file_url may point into the bucket, else None."""
        from frappe_s3_attachment.controller import PRIVATE_URL_PREFIX, S3Operations, get_bucket_name

        if not file_url:
            return None
        if file_url.startswith(PRIVATE_URL_PREFIX + '?'):
            return S3Operations()
        if file_url.startswith('https://'):
            bucket = get_bucket_name()
            if bucket and bucket in file_url:
                return S3Operations()
        return None

    def get_content(self, *args, **kwargs):
        """Fetch file content from S3 when the file is stored there,
        bypassing get_full_path() which can't resolve S3 API URLs."""
        if self._is_on_s3():
            if self.is_folder:
                frappe.throw(frappe._("Cannot get file contents of a Folder"))

            from frappe_s3_attachment.controller import S3Operations, can_read_key

            s3 = S3Operations()
            key = s3.get_key(self.file_url)
            if not key:
                frappe.throw(
                    frappe._("Could not fetch file {0} from S3").format(self.file_name)
                )
            # Background jobs such as the email queue run as Administrator
            # and read the File a user picked, so Administrator gets the
            # content only from a row that carries the object.
            if not self._carries_object(s3, key) and (
                frappe.session.user == "Administrator" or not can_read_key(s3, key)
            ):
                frappe.throw(
                    frappe._("You do not have permission to access this file"),
                    frappe.PermissionError,
                )
            try:
                response = s3.read_file_from_s3(key)
                self._content = response["Body"].read()
                return self._content
            except Exception:
                frappe.throw(
                    frappe._("Could not fetch file {0} from S3").format(self.file_name)
                )

        return super().get_content(*args, **kwargs)

    def _carries_object(self, s3, key):
        """True if the saved row carries the object; the values in memory may
        not be the ones saved."""
        from frappe_s3_attachment.controller import is_trusted_row

        if not self.name:
            return False
        row = frappe.db.get_value("File", self.name, ["file_url", "content_hash"], as_dict=True)
        return bool(row) and is_trusted_row(row, key) and s3.get_key(row.file_url) == key

    def set_is_private(self):
        """Copies of private S3 files (amend, create_attachment_copy) stay private;
        Frappe would mark them public because the URL does not start with /private."""
        if self._is_on_s3():
            self.is_private = 1
            return
        super().set_is_private()

    def _is_on_s3(self):
        from frappe_s3_attachment.controller import PRIVATE_URL_PREFIX

        return bool(self.file_url and self.file_url.startswith(PRIVATE_URL_PREFIX))
