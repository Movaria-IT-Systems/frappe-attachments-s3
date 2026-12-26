import base64
import copy
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch
from urllib.parse import quote, unquote

import frappe
from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import ClientError, EndpointConnectionError
from frappe.tests.utils import FrappeTestCase

from frappe_s3_attachment import controller
from frappe_s3_attachment.patches import set_s3_content_hash
from frappe_s3_attachment.s3_file import S3File

ENDPOINT = "https://s3.eu-central-1.amazonaws.com"
KEY = "dms/2026/05/01/ToDo/AB12CD34_Bericht_Maerz.png"
FILE_NAME = "Bericht März.png"
ODD_NAME = "ZZTEST a&b #c +d %e 😀.png"
PORTAL_USER = "test-bench-visitor@example.com"
DESK_USER = "test1@example.com"
# 1x1 PNG, so wkhtmltopdf can render the inlined image
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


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

        for patcher in (
            patch.object(controller.S3Operations, "__init__", fake_init),
            patch.object(controller, "get_bucket_name", return_value="bucket"),
            # Error Log rows are written outside the test transaction
            patch.object(frappe, "log_error"),
        ):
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

    def _insert_file(self, file_url, file_name=None, parent=None, ignore_permissions=False):
        """Insert a File row the way upload_file and the REST API do."""
        values = {"doctype": "File", "file_url": file_url, "is_private": 1}
        if file_name:
            values["file_name"] = file_name
        if parent:
            values.update(attached_to_doctype=parent.doctype, attached_to_name=parent.name)
        return frappe.get_doc(values).insert(ignore_permissions=ignore_permissions)

    def test_get_key(self):
        s3 = self._s3()
        self.assertEqual(s3.get_key(private_url()), KEY)
        self.assertEqual(s3.get_key(unquote(private_url(file_name=ODD_NAME))), KEY)
        self.assertEqual(s3.get_key(controller.PRIVATE_URL_PREFIX + "?key=" + KEY), KEY)
        self.assertEqual(s3.get_key(public_url()), KEY)
        self.assertIsNone(s3.get_key("https://example.com/bucket/" + KEY))
        self.assertIsNone(s3.get_key("/private/files/x.png"))

    def test_parse_private_url(self):
        self.assertEqual(controller.parse_private_url(private_url(file_name=ODD_NAME)), (KEY, ODD_NAME))
        # copies stored by Frappe's before_insert are unquoted
        self.assertEqual(controller.parse_private_url(unquote(private_url(file_name=ODD_NAME))), (KEY, ODD_NAME))
        self.assertEqual(controller.parse_private_url(controller.PRIVATE_URL_PREFIX + "?key=" + KEY), (KEY, None))
        self.assertEqual(controller.parse_private_url("/private/files/x.png"), (None, None))

    def test_files_for_key_include_copies_and_escape_wildcards(self):
        original = self._file(private_url(), KEY)
        attachment_copy = self._file(private_url(), KEY)
        amend_copy = self._file(unquote(private_url()), None)
        public_copy = self._file(public_url(), None, is_private=0)
        old_format = self._file(controller.PRIVATE_URL_PREFIX + "?key=" + KEY, KEY)
        other_key = KEY.replace("CD34_", "CD34x")
        self._file(private_url(other_key), None)
        # LIKE ignores case; a key that differs only in case is another object
        self._file(private_url(KEY.replace("AB12CD34", "ab12cd34")), None)

        names = controller.get_files_for_key(self._s3(), KEY)
        self.assertCountEqual(
            names, [original.name, attachment_copy.name, amend_copy.name, public_copy.name, old_format.name]
        )
        self.assertCountEqual(
            controller.get_files_for_key(self._s3(), KEY, exclude=original.name),
            [attachment_copy.name, amend_copy.name, public_copy.name, old_format.name],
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

    def _generate_file(self, file_name=FILE_NAME):
        frappe.local.response = frappe._dict()
        controller.generate_file(KEY, file_name)
        return frappe.local.response.location

    def test_generate_file_checks_permission_on_rows_with_the_object(self):
        self._file(private_url(), KEY)

        frappe.set_user(PORTAL_USER)
        with self.assertRaises(frappe.PermissionError):
            controller.generate_file(KEY, FILE_NAME)

        frappe.set_user(DESK_USER)
        with self.assertRaises(frappe.PermissionError):
            controller.generate_file(KEY, FILE_NAME)

        frappe.set_user("Administrator")
        self._file(unquote(private_url()), KEY, parent=self.desk_todo)
        frappe.set_user(DESK_USER)
        self.assertEqual(self._generate_file(), "https://signed.example.com/object")

    def test_generate_file_not_found(self):
        with self.assertRaises(frappe.DoesNotExistError):
            controller.generate_file(KEY, FILE_NAME)

    def test_pointer_row_grants_no_access(self):
        """A row that only points its URL at the key (content_hash empty) is not
        enough, even for its owner (finding N1)."""
        self._file(private_url(), KEY)
        frappe.set_user(DESK_USER)
        pointer = self._file(private_url(file_name="ZZTEST-bypass.png"), None, parent=self.desk_todo)
        frappe.db.set_value("File", pointer.name, "owner", DESK_USER)

        for user in (DESK_USER, PORTAL_USER):
            frappe.set_user(user)
            with self.assertRaises(frappe.PermissionError):
                controller.generate_file(KEY, "ZZTEST-bypass.png")
            html = '<img src="{}">'.format(private_url(file_name="ZZTEST-bypass.png"))
            self.assertIn(controller.PLACEHOLDER_IMAGE, controller.inline_s3_images(html))

        frappe.set_user(DESK_USER)
        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc("File", pointer.name).get_content()
        self.client.get_object.assert_not_called()

    def test_user_without_read_cannot_insert_pointer_row(self):
        self._file(private_url(), KEY)
        for user in (DESK_USER, PORTAL_USER):
            frappe.set_user(user)
            for file_url in (
                private_url(file_name="ZZTEST-bypass.png"),
                unquote(private_url(file_name="ZZTEST bypass.png")),
                controller.PRIVATE_URL_PREFIX + "?key=" + KEY,
                public_url(),
            ):
                with self.assertRaises(frappe.PermissionError):
                    self._insert_file(file_url, "ZZTEST-bypass.png")
        frappe.set_user("Administrator")
        self.assertEqual(len(controller.get_files_for_key(self._s3(), KEY)), 1)

    def test_user_without_read_cannot_point_own_row_at_key(self):
        self._file(private_url(), KEY)
        frappe.set_user(DESK_USER)
        own = self._file(private_url(KEY.replace("CD34_", "CD35_"), "mine.png"), None, parent=self.desk_todo)
        frappe.db.set_value("File", own.name, "owner", DESK_USER)
        own = frappe.get_doc("File", own.name)
        own.file_url = private_url(file_name="mine.png")
        with self.assertRaises(frappe.PermissionError):
            own.save()

    def test_saving_pointer_row_cannot_set_content_hash(self):
        self._file(private_url(), KEY)
        pointer = self._file(private_url(file_name="ZZTEST-bypass.png"), None, parent=self.desk_todo)
        frappe.db.set_value("File", pointer.name, "owner", DESK_USER)
        frappe.set_user(DESK_USER)
        pointer = frappe.get_doc("File", pointer.name)
        pointer.content_hash = KEY
        pointer.save()
        self.assertIsNone(frappe.db.get_value("File", pointer.name, "content_hash"))

    def test_saving_upload_keeps_content_hash(self):
        """Frappe clears content_hash of remote files on save; the upload must keep it."""
        original = self._file(private_url(), KEY, parent=self.desk_todo)
        frappe.set_user(DESK_USER)
        original = frappe.get_doc("File", original.name)
        original.file_name = "Bericht April.png"
        original.save()
        self.assertEqual(frappe.db.get_value("File", original.name, "content_hash"), KEY)
        self.assertEqual(self._generate_file(), "https://signed.example.com/object")

    def test_reader_can_copy_and_copy_grants_access(self):
        """Attach existing / upload_file(file_url=...) by a user who can read the file."""
        self._file(private_url(), KEY, parent=self.desk_todo)
        frappe.set_user(DESK_USER)
        attachment_copy = self._insert_file(unquote(private_url()), FILE_NAME, parent=self.desk_todo)
        self.assertEqual(attachment_copy.content_hash, KEY)
        self.assertEqual(attachment_copy.file_url, private_url())
        self.assertEqual(attachment_copy.is_private, 1)

        # the copy alone carries the object for its readers
        frappe.set_user("Administrator")
        frappe.db.set_value("File", attachment_copy.name, "attached_to_name", self.desk_todo.name)
        frappe.db.delete("File", {"content_hash": KEY, "name": ("!=", attachment_copy.name)})
        frappe.set_user(DESK_USER)
        self.assertEqual(self._generate_file(), "https://signed.example.com/object")

    def test_create_attachment_copy_and_amend_copy(self):
        original = self._file(private_url(file_name=ODD_NAME), KEY, file_name=ODD_NAME)
        attachment_copy = frappe.get_doc("File", original.name).create_attachment_copy("ToDo", self.desk_todo.name)
        # Document.copy_attachments_from_amended_from
        amend_copy = frappe.get_doc(
            {
                "doctype": "File",
                "file_url": original.file_url,
                "file_name": original.file_name,
                "attached_to_doctype": "ToDo",
                "attached_to_name": self.desk_todo.name,
                "folder": "Home/Attachments",
                "is_private": 1,
            }
        )
        amend_copy.save()
        for row in (attachment_copy, amend_copy):
            row = frappe.db.get_value("File", row.name, ["file_url", "file_name", "content_hash", "is_private"], as_dict=True)
            self.assertEqual(row, {"file_url": private_url(file_name=ODD_NAME), "file_name": ODD_NAME, "content_hash": KEY, "is_private": 1})

        frappe.set_user(DESK_USER)
        self.assertEqual(self._generate_file(ODD_NAME), "https://signed.example.com/object")

    def test_copy_from_url_keeps_quoted_url_and_name(self):
        """upload_file(file_url=...) without a file name, for names with & # + %."""
        self._file(private_url(file_name=ODD_NAME), KEY, file_name=ODD_NAME)
        for file_url in (private_url(file_name=ODD_NAME), unquote(private_url(file_name=ODD_NAME))):
            attachment_copy = self._insert_file(file_url, parent=self.desk_todo)
            self.assertEqual(attachment_copy.file_name, ODD_NAME)
            self.assertEqual(attachment_copy.file_url, private_url(file_name=ODD_NAME))
            self.assertEqual(frappe.db.get_value("File", attachment_copy.name, "file_url"), private_url(file_name=ODD_NAME))
            self.assertEqual(attachment_copy.file_type, "PNG")

    def test_system_copy_without_read_stays_a_pointer(self):
        """Code that inserts with ignore_permissions is not refused, but the row grants nothing."""
        self._file(private_url(), KEY)
        frappe.set_user(DESK_USER)
        pointer = self._insert_file(private_url(file_name="x.png"), "x.png", ignore_permissions=True)
        self.assertIsNone(pointer.content_hash)
        with self.assertRaises(frappe.PermissionError):
            controller.generate_file(KEY, "x.png")

        frappe.set_user("Guest")
        with self.assertRaises(frappe.PermissionError):
            self._insert_file(private_url(file_name="y.png"), "y.png", ignore_permissions=True)

    def test_patch_restores_content_hash(self):
        upload_without_hash = self._file(private_url(), None)
        other_key = KEY.replace("CD34_", "CD35_")
        self._file(private_url(other_key), other_key)
        readable_copy = self._file(private_url(other_key), None, parent=self.desk_todo)
        unreadable_copy = self._file(private_url(other_key), None, parent=self.desk_todo)
        frappe.db.set_value("File", readable_copy.name, "owner", "Administrator")
        frappe.db.set_value("File", unreadable_copy.name, "owner", PORTAL_USER)
        # several rows and none carries the object: which one is the upload is unclear
        unclear_key = KEY.replace("CD34_", "CD36_")
        unclear = [self._file(private_url(unclear_key), None), self._file(public_url(unclear_key), None, is_private=0)]
        unclear.append(self._file(private_url(unclear_key, "copy.png"), None, parent=self.desk_todo))
        frappe.db.set_value("File", unclear[2].name, "owner", "Administrator")

        set_s3_content_hash.execute()
        set_s3_content_hash.execute()

        hashes = dict(frappe.get_all(
            "File",
            filters={"name": ("in", [upload_without_hash.name, readable_copy.name, unreadable_copy.name] + [row.name for row in unclear])},
            fields=["name", "content_hash"],
            as_list=True,
        ))
        self.assertEqual(hashes[upload_without_hash.name], KEY)
        self.assertEqual(hashes[readable_copy.name], other_key)
        self.assertIsNone(hashes[unreadable_copy.name])
        for row in unclear:
            self.assertIsNone(hashes[row.name])
        message = frappe.log_error.call_args.kwargs["message"]
        self.assertIn(unclear[0].name, message)
        self.assertIn(unclear[2].name, message)

    def test_administrator_reads_only_rows_that_carry_the_object(self):
        """The email queue reads attachments as Administrator in a background job
        (review of N1): a pointer row must not hand out the object there."""
        original = self._file(private_url(), KEY)
        pointer = self._file(private_url(file_name="ZZTEST-bypass.png"), None, parent=self.desk_todo)

        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc("File", pointer.name).get_content()
        forged = frappe.get_doc("File", pointer.name)
        forged.content_hash = KEY
        with self.assertRaises(frappe.PermissionError):
            forged.get_content()
        unsaved = S3File({"doctype": "File", "file_url": private_url(), "content_hash": KEY})
        with self.assertRaises(frappe.PermissionError):
            unsaved.get_content()
        self.client.get_object.assert_not_called()

        self.assertEqual(frappe.get_doc("File", original.name).get_content(), b"PNGDATA")
        # a user who can read the object may still read it through any row
        frappe.db.set_value("File", original.name, "attached_to_name", self.desk_todo.name)
        frappe.set_user(DESK_USER)
        self.assertEqual(frappe.get_doc("File", pointer.name).get_content(), b"PNGDATA")

    def test_pointer_row_cannot_change_url_form(self):
        """A pointer from an Attach field (public URL, ignore_permissions) cannot be
        moved to the private URL of the same object by a user who cannot read it."""
        self._file(private_url(), KEY)
        frappe.set_user(DESK_USER)
        pointer = self._insert_file(public_url(), "x.png", parent=self.desk_todo, ignore_permissions=True)
        self.assertIsNone(pointer.content_hash)
        pointer = frappe.get_doc("File", pointer.name)
        pointer.file_url = private_url(file_name="x.png")
        with self.assertRaises(frappe.PermissionError):
            pointer.save()
        pointer.reload()
        pointer.file_url = private_url(file_name="x.png")
        pointer.flags.ignore_permissions = True
        pointer.save()
        self.assertIsNone(frappe.db.get_value("File", pointer.name, "content_hash"))

    def test_public_url_of_private_object_never_carries_it(self):
        """Administrator code saving a user's public-URL value must not create a
        row with is_private 0 that opens the private object to every user."""
        self._file(private_url(), KEY)
        for request in (None, frappe._dict()):
            with patch.object(frappe.local, "request", request, create=True):
                row = self._insert_file(public_url(), "x.png", parent=self.desk_todo)
            # What matters is that the row does not carry the object. is_private is
            # Frappe's: up to 15 it follows the URL (0), Frappe 16 keeps the 1 passed in.
            self.assertIsNone(row.content_hash)
        frappe.set_user(DESK_USER)
        with self.assertRaises(frappe.PermissionError):
            controller.generate_file(KEY, FILE_NAME)

        # a public object: copies of its public URL carry it
        frappe.set_user("Administrator")
        other_key = KEY.replace("CD34_", "CD35_")
        self._file(public_url(other_key), other_key, is_private=0)
        frappe.set_user(DESK_USER)
        row = self._insert_file(public_url(other_key), "y.png", parent=self.desk_todo)
        self.assertEqual(row.content_hash, other_key)

    def test_background_administrator_cannot_trust_an_object_nobody_carries(self):
        """Only an interactive Administrator may link an object that no row carries."""
        self._file(private_url(), None)
        row = self._insert_file(private_url(file_name="a.png"), "a.png")
        self.assertIsNone(row.content_hash)
        with patch.object(frappe.local, "request", frappe._dict(), create=True):
            row = self._insert_file(private_url(file_name="b.png"), "b.png")
        self.assertEqual(row.content_hash, KEY)

    def test_inline_only_readable_images(self):
        self._file(private_url(), KEY)
        html = '<p><img src="{}"></p>'.format(private_url().replace("&", "&amp;"))

        frappe.set_user(PORTAL_USER)
        self.assertNotIn("data:image/png;base64", controller.inline_s3_images(html))
        self.client.get_object.assert_not_called()

        frappe.set_user("Administrator")
        self.assertIn("data:image/png;base64,UE5HREFUQQ==", controller.inline_s3_images(html))
        self.client.get_object.assert_called_once_with(Bucket="bucket", Key=KEY)

        html = '<img src="https://erp.example.com{}">'.format(private_url(file_name=ODD_NAME))
        self.assertIn("data:image/png;base64,UE5HREFUQQ==", controller.inline_s3_images(html))

    def test_unreadable_image_gets_placeholder(self):
        """wkhtmltopdf must not fetch an image the user may not read: the fetch
        fails and get_pdf throws 417 "broken image links" (live finding: a
        Documentation Reader could not download a publication with a Report 8D
        picture). The image is replaced, not inlined, and no messages remain."""
        self._file(private_url(), KEY)
        html = '<p><img src="https://erp.example.com{}" width="120" height="80" alt="Bild"></p>'.format(
            private_url().replace("&", "&amp;")
        )
        frappe.set_user(DESK_USER)
        frappe.clear_messages()
        result = controller.inline_s3_images(html)
        self.assertNotIn(controller.PRIVATE_URL_PREFIX, result)
        self.assertIn('src="{}"'.format(controller.PLACEHOLDER_IMAGE), result)
        for attribute in ('width="120"', 'height="80"', 'alt="Bild"'):
            self.assertIn(attribute, result)
        self.assertFalse(frappe.local.message_log)
        self.client.get_object.assert_not_called()

        # also when the name does not look like an image, and for broken URLs
        for src in (
            private_url(file_name="Bericht.pdf"),
            controller.PRIVATE_URL_PREFIX + "?file_name=x.png",
        ):
            result = controller.inline_s3_images('<img src="{}">'.format(src))
            self.assertNotIn(controller.PRIVATE_URL_PREFIX, result)
            self.assertIn(controller.PLACEHOLDER_IMAGE, result)

    def test_unreadable_object_gets_placeholder(self):
        """A missing object or an S3 error must not fail the whole PDF either."""
        self._file(private_url(), KEY)
        html = '<img src="{}">'.format(private_url())
        self.client.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        self.assertIn(controller.PLACEHOLDER_IMAGE, controller.inline_s3_images(html))

        with patch.object(controller.S3Operations, "__init__", side_effect=Exception("no S3 settings")):
            result = controller.inline_s3_images(html + '<img src="https://example.com/logo.png">')
        self.assertIn(controller.PLACEHOLDER_IMAGE, result)
        self.assertIn('src="https://example.com/logo.png"', result)

    def test_bucket_url_images(self):
        """Bucket URLs of objects with a File row are inlined for readers and
        replaced for everyone else (a private object would answer 403)."""
        self._file(private_url(), KEY)
        html = '<img src="{}">'.format(public_url())
        self.assertIn("data:image/png;base64,UE5HREFUQQ==", controller.inline_s3_images(html))

        frappe.set_user(DESK_USER)
        result = controller.inline_s3_images(html)
        self.assertNotIn(public_url(), result)
        self.assertIn(controller.PLACEHOLDER_IMAGE, result)

        # objects no File row uses and other sites stay as they are
        other = public_url(KEY.replace("CD34_", "CD36_"))
        for src in (other, "https://example.com/logo.png", "/files/logo.png"):
            self.assertIn('src="{}"'.format(src), controller.inline_s3_images('<img src="{}">'.format(src)))

    def test_pdf_with_unreadable_image_renders(self):
        """get_pdf renders without the image instead of failing on the 403
        that generate_file answers for it."""
        from frappe.utils.pdf import get_pdf

        class Forbidden(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(403)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Forbidden)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        self._file(private_url(), KEY)
        frappe.set_user(DESK_USER)
        html = '<html><body><p>ZZTEST</p><img src="http://127.0.0.1:{}{}"></body></html>'.format(
            server.server_port, private_url()
        )
        self.assertTrue(get_pdf(html).startswith(b"%PDF"))

    def _email_queue(self, owner, parent):
        """An Email Queue row the way Communication/make with attach_document_print stores it."""
        return frappe.get_doc(
            {
                "doctype": "Email Queue",
                "owner": owner,
                "attachments": json.dumps(
                    [
                        {
                            "print_format_attachment": 1,
                            "doctype": parent.doctype,
                            "name": parent.name,
                            "print_format": "Standard",
                            "print_letterhead": False,
                        }
                    ]
                ),
            }
        )

    def _email_print(self, queue):
        """Build the attachments like the email flush job (as Administrator)."""
        from frappe.email.doctype.email_queue.email_queue import SendMailContext

        frappe.set_user("Administrator")
        with patch.object(SendMailContext, "_store_file"):
            return SendMailContext(queue).attachments

    def test_email_print_shows_only_images_the_sender_may_read(self):
        """The flush job renders prints of queued emails as Administrator; S3
        images in them follow the permissions of the user who queued the
        email (live finding: a Projects User mailed a Task print with a
        Report 8D picture)."""
        self._file(private_url(), KEY)
        html = '<p><img src="{}"></p>'.format(private_url().replace("&", "&amp;"))
        seen = []

        def fake_attach_print(**kwargs):
            seen.append(controller.get_inline_user())
            from frappe.utils.pdf import inline_private_images

            return {"fname": "x.pdf", "fcontent": inline_private_images(html)}

        with patch.object(frappe, "attach_print", side_effect=fake_attach_print):
            attachments = self._email_print(self._email_queue(DESK_USER, self.desk_todo))
            self.assertIn(controller.PLACEHOLDER_IMAGE, attachments[0]["fcontent"])
            self.client.get_object.assert_not_called()

            # mails queued by Administrator (notifications) keep the images
            attachments = self._email_print(self._email_queue("Administrator", self.desk_todo))
            self.assertIn("data:image/png;base64,UE5HREFUQQ==", attachments[0]["fcontent"])

            # a sender who may read the image still gets it
            self._file(private_url(), KEY, parent=self.desk_todo)
            attachments = self._email_print(self._email_queue(DESK_USER, self.desk_todo))
            self.assertIn("data:image/png;base64,UE5HREFUQQ==", attachments[0]["fcontent"])

        self.assertEqual(seen, [DESK_USER, "Administrator", DESK_USER])
        self.assertIsNone(getattr(frappe.local, "s3_inline_user", None))
        self.assertEqual(controller.get_inline_user(), "Administrator")

    def test_email_print_pdf_is_rendered_for_the_sender(self):
        """The same through frappe.attach_print and get_pdf."""
        self.client.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=PNG))}
        self._file(private_url(), KEY)
        self.desk_todo.db_set("description", '<p>ZZTEST</p><img src="{}">'.format(private_url()))

        attachments = self._email_print(self._email_queue(DESK_USER, self.desk_todo))
        self.assertTrue(attachments[0]["fcontent"].startswith(b"%PDF"))
        self.client.get_object.assert_not_called()

        attachments = self._email_print(self._email_queue("Administrator", self.desk_todo))
        self.assertTrue(attachments[0]["fcontent"].startswith(b"%PDF"))
        self.client.get_object.assert_called_once_with(Bucket="bucket", Key=KEY)

    def test_overrides_are_applied_by_request_and_job_hooks(self):
        """With developer_mode off, hooks come from the cache and a forked RQ
        job never imports this app before it renders a print (review
        finding): the before_job and before_request hooks apply the patches."""
        import frappe.utils.pdf as pdf
        from functools import cached_property

        from frappe.automation.doctype.auto_repeat.auto_repeat import AutoRepeat
        from frappe.email.doctype.email_queue.email_queue import SendMailContext

        from frappe_s3_attachment import overrides

        stock_attachments = cached_property(lambda self: [])
        stock_attachments.__set_name__(SendMailContext, "attachments")
        with patch.object(pdf, "inline_private_images", lambda html: html), patch.object(
            SendMailContext, "attachments", stock_attachments
        ), patch.object(AutoRepeat, "send_notification", lambda self, new_doc: None):
            self.assertFalse(overrides.is_applied())
            for hook in ("before_job", "before_request"):
                self.assertIn("frappe_s3_attachment.overrides.apply", frappe.get_hooks(hook))
            # Only this app's hooks: Frappe 16 has before_request hooks of its own that need a request.
            for task in frappe.get_hooks("before_job", app_name="frappe_s3_attachment"):
                frappe.call(task, method="x", kwargs={}, transaction_type="job")
            self.assertTrue(overrides.is_applied())

            # idempotent: a second call does not wrap again
            patched = (pdf.inline_private_images, SendMailContext.attachments, AutoRepeat.send_notification)
            for task in frappe.get_hooks("before_request", app_name="frappe_s3_attachment"):
                frappe.call(task)
            self.assertEqual(
                patched, (pdf.inline_private_images, SendMailContext.attachments, AutoRepeat.send_notification)
            )
        self.assertTrue(overrides.is_applied())

    def test_chrome_and_plutoprint_get_the_image_in_the_page(self):
        """Frappe 16's other generators load images by address; the page they get has it inline."""
        from frappe_s3_attachment import overrides

        self.client.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=PNG))}
        self._file(private_url(), KEY)
        page = '<img src="{}">'.format(private_url())
        seen = []

        def generator(print_format, html, options, output, pdf_generator=None):
            seen.append(html)
            return b"%PDF"

        render = overrides._with_s3_images(generator, "chrome")
        # asked for another generator: nothing is read from S3
        render(None, page, {}, None, pdf_generator="wkhtmltopdf")
        self.client.get_object.assert_not_called()
        self.assertEqual(render(None, page, {}, None, pdf_generator="chrome"), b"%PDF")
        self.assertIn("data:image/png;base64,", seen[-1])
        self.assertNotIn(controller.PRIVATE_URL_PREFIX, seen[-1])

    def test_auto_repeat_print_shows_only_images_its_users_may_read(self):
        """The daily Auto Repeat job prints as Administrator; S3 images follow
        the users of the Auto Repeat and its reference document."""
        self._file(private_url(), KEY)
        html = '<p><img src="{}"></p>'.format(private_url().replace("&", "&amp;"))
        seen = []

        def fake_attach_print(*args, **kwargs):
            seen.append(controller.get_inline_users())
            from frappe.utils.pdf import inline_private_images

            return {"fname": "x.pdf", "fcontent": inline_private_images(html)}

        def notify(owner, reference):
            auto_repeat = frappe.get_doc(
                {
                    "doctype": "Auto Repeat",
                    "reference_doctype": "ToDo",
                    "reference_document": reference.name,
                    "owner": owner,
                    "modified_by": owner,
                    "recipients": "zztest@example.com",
                }
            )
            sent = MagicMock()
            with patch.object(frappe, "attach_print", side_effect=fake_attach_print), patch(
                "frappe.automation.doctype.auto_repeat.auto_repeat.make", sent
            ):
                auto_repeat.send_notification(reference)
            return sent.call_args.kwargs["attachments"][0]["fcontent"]

        frappe.set_user("Administrator")
        self.assertIn(controller.PLACEHOLDER_IMAGE, notify(DESK_USER, self.todo))
        self.client.get_object.assert_not_called()
        # a reference document a user without access last changed
        self.todo.db_set("modified_by", DESK_USER, update_modified=False)
        self.assertIn(controller.PLACEHOLDER_IMAGE, notify("Administrator", self.todo))
        self.todo.db_set("modified_by", "Administrator", update_modified=False)
        self.assertIn("data:image/png;base64,UE5HREFUQQ==", notify("Administrator", self.todo))

        self.assertEqual(seen, [(DESK_USER,), (DESK_USER,), ("Administrator",)])
        self.assertIsNone(getattr(frappe.local, "s3_inline_user", None))

    def test_inline_images_as_several_users_and_nested(self):
        with controller.inline_images_as(["Administrator", DESK_USER, None]):
            self.assertEqual(controller.get_inline_users(), (DESK_USER,))
            with controller.inline_images_as(PORTAL_USER):
                self.assertEqual(controller.get_inline_users(), (DESK_USER, PORTAL_USER))
            with controller.inline_images_as(None):
                self.assertEqual(controller.get_inline_users(), (DESK_USER,))
        self.assertEqual(controller.get_inline_users(), ("Administrator",))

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
        for code in ("AccessControlListNotSupported", "AccessDenied"):
            original = self._file(private_url(), KEY)
            self.client.put_object_acl.side_effect = ClientError({"Error": {"Code": code}}, "PutObjectAcl")
            self._toggle(original, 0)
            row = frappe.db.get_value("File", original.name, ["file_url", "is_private"], as_dict=True)
            self.assertEqual((row.file_url, row.is_private), (private_url(), 0))
            frappe.db.delete("File", original.name)

    def test_acl_error_does_not_block_making_private(self):
        """Without s3:PutObjectAcl the file still moves to the private URL."""
        for error in (
            ClientError({"Error": {"Code": "AccessDenied"}}, "PutObjectAcl"),
            EndpointConnectionError(endpoint_url=ENDPOINT),
        ):
            original = self._file(public_url(), KEY, is_private=0)
            self.client.put_object_acl.side_effect = error
            frappe.log_error.reset_mock()
            self._toggle(original, 1)
            row = frappe.db.get_value("File", original.name, ["file_url", "is_private"], as_dict=True)
            self.assertEqual((row.file_url, row.is_private), (private_url(), 1))
            frappe.log_error.assert_called_once()
            frappe.db.delete("File", original.name)

    def test_unexpected_acl_error_blocks_making_public(self):
        original = self._file(private_url(), KEY)
        self.client.put_object_acl.side_effect = ClientError({"Error": {"Code": "InternalError"}}, "PutObjectAcl")
        with self.assertRaises(frappe.ValidationError):
            self._toggle(original, 0)

    def test_pointer_row_cannot_change_acl_or_other_rows(self):
        original = self._file(public_url(), KEY, is_private=0)
        pointer = self._file(public_url(), None, is_private=0)
        self._toggle(pointer, 1)
        self.client.put_object_acl.assert_not_called()
        self.assertEqual(frappe.db.get_value("File", original.name, "file_url"), public_url())

        pointer = self._file(private_url(), None)
        self._toggle(pointer, 0)
        self.client.put_object_acl.assert_not_called()
        self.assertEqual(frappe.db.get_value("File", pointer.name, "file_url"), private_url())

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
        saved_copy = self._file(unquote(private_url()), KEY)
        self.assertEqual(frappe.get_doc("File", saved_copy.name).get_content(), b"PNGDATA")
        self.client.get_object.assert_called_once_with(Bucket="bucket", Key=KEY)

        local = S3File({"doctype": "File", "file_url": "/files/x.png"})
        local.set_is_private()
        self.assertEqual(local.is_private, 0)

    def _upload(self, attached_to_field, file_name, is_private=1):
        contact = frappe.get_doc({"doctype": "Contact", "first_name": "ZZTEST S3", "image": "/files/old.png"})
        contact.name = "ZZTEST-" + frappe.generate_hash(length=8)
        contact.db_insert()
        local_name = "zztest-{}-{}".format(frappe.generate_hash(length=6), file_name)
        folder = ("private", "files") if is_private else ("public", "files")
        local_path = frappe.get_site_path(*folder, local_name)
        with open(local_path, "wb") as f:
            f.write(b"data")
        self.addCleanup(lambda: os.path.exists(local_path) and os.remove(local_path))
        doc = frappe._dict(
            name="ZZTEST-none", is_folder=0, is_private=is_private, file_name=file_name,
            file_url=("/private/files/" if is_private else "/files/") + local_name,
            attached_to_doctype="Contact", attached_to_name=contact.name, attached_to_field=attached_to_field,
        )
        with patch.object(frappe.db, "commit"):
            controller.file_upload_to_s3(doc, "after_insert")
        return frappe.db.get_value("Contact", contact.name, "image"), doc

    def test_upload_sets_image_field_only_for_that_field(self):
        image, doc = self._upload(None, "datasheet.pdf")
        self.assertEqual(image, "/files/old.png")
        self.assertTrue(doc.file_url.startswith(controller.PRIVATE_URL_PREFIX))

        image, doc = self._upload("image", "photo.png")
        self.assertEqual(image, doc.file_url)

    def test_public_upload_with_acl_gets_public_url(self):
        _, doc = self._upload(None, "public.png", is_private=0)
        self.assertEqual(doc.file_url, public_url(doc.content_hash))
        self.assertEqual(self.client.upload_file.call_count, 1)
        self.assertEqual(self.client.upload_file.call_args.kwargs["ExtraArgs"]["ACL"], "public-read")

    def test_public_upload_without_acl_support_keeps_private_url(self):
        """A bucket that refuses public-read gets a private object; the bucket
        URL would answer 403 for everyone (live finding), so the row keeps
        is_private 0 with the generate_file URL, like a privacy toggle."""
        for error, error_log in (
            (
                S3UploadFailedError(
                    "Failed to upload x to bucket/key: An error occurred (AccessControlListNotSupported) "
                    "when calling the PutObject operation: The bucket does not allow ACLs"
                ),
                False,
            ),
            (ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject"), True),
        ):
            self.client.upload_file.reset_mock()
            self.client.upload_file.side_effect = [error, None]
            frappe.log_error.reset_mock()
            _, doc = self._upload(None, "public.png", is_private=0)

            self.assertEqual(doc.file_url, private_url(doc.content_hash, "public.png"))
            self.assertEqual(self.client.upload_file.call_count, 2)
            self.assertNotIn("ACL", self.client.upload_file.call_args.kwargs["ExtraArgs"])
            # a bucket without ACLs refuses every public upload: app log only
            if error_log:
                frappe.log_error.assert_called_once()
                self.assertEqual(frappe.log_error.call_args.kwargs["title"], "S3 ACL Not Changed")
            else:
                frappe.log_error.assert_not_called()

    def test_acl_refused_private_retry_failure_is_an_upload_error(self):
        """S3 ACL Not Changed is only logged once the private object exists."""
        denied = ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        self.client.upload_file.side_effect = [denied, denied]
        with self.assertRaises(ClientError):
            self._upload(None, "public.png", is_private=0)
        self.assertEqual(
            [c.kwargs["title"] for c in frappe.log_error.call_args_list], ["S3 Upload Error"]
        )

    def test_acl_refused_reads_the_s3_error_not_the_file_name(self):
        """The S3UploadFailedError message holds the file path and key; an
        upload error of a file named "(AccessDenied)" is no ACL refusal."""
        try:
            try:
                raise ClientError({"Error": {"Code": "InternalError"}}, "PutObject")
            except ClientError as e:
                raise S3UploadFailedError(
                    "Failed to upload /tmp/x (AccessDenied).png to bucket/x (AccessDenied).png: {}".format(e)
                )
        except S3UploadFailedError as e:
            chained = e
        self.assertFalse(controller.acl_refused(chained))
        self.assertFalse(
            controller.acl_refused(
                S3UploadFailedError(
                    "Failed to upload An error occurred (AccessDenied).png to bucket/key: "
                    "An error occurred (SlowDown) when calling the PutObject operation"
                )
            )
        )
        self.assertTrue(
            controller.acl_refused(
                S3UploadFailedError(
                    "Failed to upload x (y).png to bucket/key: An error occurred "
                    "(AccessControlListNotSupported) when calling the PutObject operation"
                )
            )
        )

    def test_unexpected_upload_error_is_not_swallowed(self):
        """Only a refused ACL falls back to a private object."""
        self.client.upload_file.side_effect = S3UploadFailedError(
            "Failed to upload x to bucket/key: An error occurred (InternalError) when calling the PutObject operation"
        )
        with self.assertRaises(S3UploadFailedError):
            self._upload(None, "public.png", is_private=0)
        self.assertEqual(self.client.upload_file.call_count, 1)
        self.assertEqual(frappe.log_error.call_args.kwargs["title"], "S3 Upload Error")
