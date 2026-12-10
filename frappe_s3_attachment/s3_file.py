import frappe
from frappe.core.doctype.file.file import File


class S3File(File):
    def get_content(self, *args, **kwargs):
        """Fetch file content from S3 when the file is stored there,
        bypassing get_full_path() which can't resolve S3 API URLs."""
        if self._is_on_s3():
            if self.is_folder:
                frappe.throw(frappe._("Cannot get file contents of a Folder"))

            from frappe_s3_attachment.controller import S3Operations
            try:
                s3 = S3Operations()
                response = s3.read_file_from_s3(s3.get_key(self.file_url, self.content_hash))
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
