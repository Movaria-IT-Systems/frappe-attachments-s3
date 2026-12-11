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
        from frappe_s3_attachment.controller import can_read_key, is_trusted_row

        s3 = self._get_s3_for_url(self.file_url)
        if not s3:
            return
        key = s3.get_key(self.file_url)
        if not key:
            return

        if before is not None and s3.get_key(before.file_url) == key:
            self.content_hash = key if is_trusted_row(before, key) else None
            return

        user = frappe.session.user
        if user == "Administrator" or can_read_key(s3, key, exclude=self.name):
            self.content_hash = key
        elif self.flags.ignore_permissions and user != "Guest":
            # System code may link a file the user cannot read; the row then
            # stays a plain pointer that grants nothing.
            self.content_hash = None
        else:
            frappe.throw(
                frappe._("You do not have permission to access this file"),
                frappe.PermissionError,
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

            from frappe_s3_attachment.controller import S3Operations, can_read_key, is_trusted_row

            s3 = S3Operations()
            key = s3.get_key(self.file_url)
            if not key:
                frappe.throw(
                    frappe._("Could not fetch file {0} from S3").format(self.file_name)
                )
            if (
                not is_trusted_row(self, key)
                and frappe.session.user != "Administrator"
                and not can_read_key(s3, key)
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
