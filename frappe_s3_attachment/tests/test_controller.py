import copy
from unittest.mock import MagicMock, patch
from urllib.parse import quote, unquote

import frappe
from botocore.exceptions import ClientError
from frappe.tests.utils import FrappeTestCase

from frappe_s3_attachment import controller
from frappe_s3_attachment.s3_file import S3File

ENDPOINT = "https://s3.eu-central-1.amazonaws.com"
KEY = "dms/2026/05/01/ToDo/AB12CD34_Bericht_Maerz.png"
FILE_NAME = "Bericht März.png"
PORTAL_USER = "test-bench-visitor@example.com"
DESK_USER = "test1@example.com"


def private_url(key=KEY, file_name=FILE_NAME):
    return "{}?key={}&file_name={}".format(
        controller.PRIVATE_URL_PREFIX, quote(key, safe="/"), quote(file_name, safe="")
    )


def public_url(key=KEY):
    return "{}/bucket/{}".format(ENDPOINT, quote(key, safe="/"))


class TestS3Controller(FrappeTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.meta.endpoint_url = ENDPOINT
        self.client.generate_presigned_url.return_value = "https://signed.example.com/object"
        self.client.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"PNGDATA"))}
        client = self.client

        def fake_init(s3):
            s3.s3_settings_doc = frappe._dict(
                delete_file_from_cloud=1, bucket_name="bucket", signed_url_expiry_time=60
            )
            s3.S3_CLIENT = client
            s3.BUCKET = "bucket"
            s3.folder_name = "dms"

        patcher = patch.object(controller.S3Operations, "__init__", fake_init)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(frappe.db.rollback)
        self.addCleanup(frappe.set_user, "Administrator")

        self.todo = self._todo(owner="Administrator", description="private todo")
        self.desk_todo = self._todo(owner=DESK_USER, allocated_to=DESK_USER, description="desk user todo")

    def _todo(self, **values):
        todo = frappe.get_doc({"doctype": "ToDo", "status": "Open", **values})
        todo.name = frappe.generate_hash(length=10)
        todo.db_insert()
        return todo

    def _file(self, file_url, content_hash=None, is_private=1, parent=None, file_name=FILE_NAME):
        parent = parent or self.todo
        doc = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": file_name,
                "file_url": file_url,
                "content_hash": content_hash,
                "is_private": is_private,
                "attached_to_doctype": parent.doctype,
                "attached_to_name": parent.name,
                "folder": "Home/Attachments",
            }
        )
        doc.name = frappe.generate_hash(length=10)
        doc.db_insert()
        return doc

    def _s3(self):
        return controller.S3Operations()

    def test_get_key(self):
        s3 = self._s3()
        self.assertEqual(s3.get_key(private_url(), KEY), KEY)
        self.assertEqual(s3.get_key(private_url(), None), KEY)
        self.assertEqual(s3.get_key(public_url(), None), KEY)
        self.assertIsNone(s3.get_key("https://example.com/bucket/" + KEY, None))
        self.assertIsNone(s3.get_key("/private/files/x.png", "0123abcd"))

    def test_files_for_key_include_copies_and_escape_wildcards(self):
        original = self._file(private_url(), KEY)
        attachment_copy = self._file(private_url(), KEY)
        amend_copy = self._file(unquote(private_url()), None)
        public_copy = self._file(public_url(), None, is_private=0)
        other_key = KEY.replace("CD34_", "CD34x")
        self._file(private_url(other_key), None)

        names = controller.get_files_for_key(self._s3(), KEY)
        self.assertCountEqual(names, [original.name, attachment_copy.name, amend_copy.name, public_copy.name])
        self.assertCountEqual(
            controller.get_files_for_key(self._s3(), KEY, exclude=original.name),
            [attachment_copy.name, amend_copy.name, public_copy.name],
        )

    def test_deleting_copy_keeps_object(self):
        original = self._file(private_url(), KEY)
        amend_copy = self._file(unquote(private_url()), None)

        controller.delete_from_cloud(amend_copy, "on_trash")
        self.client.delete_object.assert_not_called()
        frappe.db.delete("File", amend_copy.name)

        controller.delete_from_cloud(original, "on_trash")
        self.client.delete_object.assert_called_once_with(Bucket="bucket", Key=KEY)

    def test_deleting_original_keeps_object_for_copy(self):
        original = self._file(private_url(), KEY)
        self._file(unquote(private_url()), None)

        controller.delete_from_cloud(original, "on_trash")
        self.client.delete_object.assert_not_called()

    def test_delete_skips_files_not_in_bucket(self):
        for file_url, content_hash in (
            ("/private/files/local.png", "0123abcd"),
            ("https://example.com/remote.png", None),
        ):
            controller.delete_from_cloud(self._file(file_url, content_hash), "on_trash")
        folder = frappe._dict(is_folder=1, file_url=None, content_hash=None, name="x")
        controller.delete_from_cloud(folder, "on_trash")
        self.client.delete_object.assert_not_called()

    def test_generate_file_checks_permission_on_all_rows(self):
        self._file(private_url(), KEY)

        frappe.set_user(PORTAL_USER)
        with self.assertRaises(frappe.PermissionError):
            controller.generate_file(KEY, FILE_NAME)

        frappe.set_user(DESK_USER)
        with self.assertRaises(frappe.PermissionError):
            controller.generate_file(KEY, FILE_NAME)

        frappe.set_user("Administrator")
        self._file(unquote(private_url()), None, parent=self.desk_todo)
        frappe.set_user(DESK_USER)
        frappe.local.response = frappe._dict()
        controller.generate_file(KEY, FILE_NAME)
        self.assertEqual(frappe.local.response.location, "https://signed.example.com/object")

    def test_inline_only_readable_images(self):
        self._file(private_url(), KEY)
        html = '<p><img src="{}"></p>'.format(private_url().replace("&", "&amp;"))

        frappe.set_user(PORTAL_USER)
        self.assertNotIn("data:image/png;base64", controller.inline_s3_images(html))
        self.client.get_object.assert_not_called()

        frappe.set_user("Administrator")
        self.assertIn("data:image/png;base64,UE5HREFUQQ==", controller.inline_s3_images(html))
        self.client.get_object.assert_called_once_with(Bucket="bucket", Key=KEY)

    def _toggle(self, file_doc, is_private):
        file_doc = frappe.get_doc("File", file_doc.name)
        file_doc._doc_before_save = copy.deepcopy(file_doc)
        file_doc.is_private = is_private
        frappe.db.set_value("File", file_doc.name, "is_private", is_private)
        controller.sync_s3_privacy(file_doc, "on_update")
        return file_doc

    def test_making_public_file_private_removes_public_acl(self):
        self.todo.db_set("description", public_url())
        original = self._file(public_url(), KEY, is_private=0)
        attachment_copy = self._file(public_url(), KEY, is_private=0)

        self._toggle(original, 1)

        self.client.put_object_acl.assert_called_once_with(Bucket="bucket", Key=KEY, ACL="private")
        for name in (original.name, attachment_copy.name):
            row = frappe.db.get_value("File", name, ["file_url", "is_private"], as_dict=True)
            self.assertEqual(row.file_url, private_url())
            self.assertEqual(row.is_private, 1)
        self.assertEqual(frappe.db.get_value("ToDo", self.todo.name, "description"), private_url())

    def test_making_private_file_public(self):
        original = self._file(private_url(), KEY)
        self._toggle(original, 0)
        self.client.put_object_acl.assert_called_once_with(Bucket="bucket", Key=KEY, ACL="public-read")
        self.assertEqual(frappe.db.get_value("File", original.name, "file_url"), public_url())

    def test_making_public_without_acl_support_keeps_private_url(self):
        original = self._file(private_url(), KEY)
        self.client.put_object_acl.side_effect = ClientError(
            {"Error": {"Code": "AccessControlListNotSupported"}}, "PutObjectAcl"
        )
        self._toggle(original, 0)
        row = frappe.db.get_value("File", original.name, ["file_url", "is_private"], as_dict=True)
        self.assertEqual((row.file_url, row.is_private), (private_url(), 0))

    def test_acl_error_blocks_making_private(self):
        original = self._file(public_url(), KEY, is_private=0)
        self.client.put_object_acl.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "PutObjectAcl")
        with self.assertRaises(frappe.ValidationError):
            self._toggle(original, 1)
        self.assertEqual(frappe.db.get_value("File", original.name, "file_url"), public_url())

    def test_toggle_ignores_local_files_and_inserts(self):
        local = self._file("/private/files/local.png", "0123abcd")
        self._toggle(local, 0)
        new_doc = frappe.get_doc(
            {"doctype": "File", "file_url": public_url(), "content_hash": KEY, "is_private": 1}
        )
        controller.sync_s3_privacy(new_doc, "on_update")
        self.client.put_object_acl.assert_not_called()

    def test_s3_file_copy_stays_private_and_reads_key_from_url(self):
        amend_copy = S3File(
            {"doctype": "File", "file_name": FILE_NAME, "file_url": unquote(private_url())}
        )
        amend_copy.set_is_private()
        self.assertEqual(amend_copy.is_private, 1)
        self.assertEqual(amend_copy.get_content(), b"PNGDATA")
        self.client.get_object.assert_called_once_with(Bucket="bucket", Key=KEY)

        local = S3File({"doctype": "File", "file_url": "/files/x.png"})
        local.set_is_private()
        self.assertEqual(local.is_private, 0)
