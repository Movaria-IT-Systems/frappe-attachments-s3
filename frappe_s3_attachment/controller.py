from __future__ import unicode_literals

import datetime
import mimetypes
import os
import random
import re
import string
import unicodedata
from contextlib import contextmanager
from urllib.parse import parse_qs, quote, unquote, urlparse

import boto3

from boto3.exceptions import S3UploadFailedError
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError

import frappe
from frappe.utils import cint


import magic


PRIVATE_URL_PREFIX = "/api/method/frappe_s3_attachment.controller.generate_file"

_TRANSLITERATION = str.maketrans({
    'ä': 'ae', 'ö': 'oe', 'ü': 'ue',
    'Ä': 'Ae', 'Ö': 'Oe', 'Ü': 'Ue',
    'ß': 'ss', 'ẞ': 'SS',
})


def to_ascii(file_name):
    """
    Transliterates a file name to ASCII. Normalises to NFC first so that
    decomposed names (as sent by macOS) give the same result.
    """
    file_name = unicodedata.normalize('NFC', file_name or '').translate(_TRANSLITERATION)
    file_name = unicodedata.normalize('NFKD', file_name)
    return file_name.encode('ascii', 'ignore').decode('ascii')


def ensure_base_name(file_name, default='file'):
    """
    Prefixes a default base name if nothing but the extension is left,
    e.g. '.pdf' -> 'file.pdf'.
    """
    if not re.search('[0-9a-zA-Z]', file_name.rsplit('.', 1)[0]):
        file_name = default + file_name
    return file_name


def content_disposition(file_name, disposition='attachment'):
    """
    Content-Disposition header for a download, with an ASCII fallback and
    the original name in RFC 5987 encoding.
    """
    fallback = re.sub(r'[^\x20-\x7e]|["\\]', '', to_ascii(file_name)).strip()
    fallback = ensure_base_name(fallback, default='download')
    return "{}; filename=\"{}\"; filename*=UTF-8''{}".format(
        disposition, fallback, quote(file_name, safe='')
    )


def private_file_url(key, file_name):
    """URL of the generate_file endpoint for an object, with key and name quoted."""
    return "{}?key={}&file_name={}".format(
        PRIVATE_URL_PREFIX,
        quote(key, safe='/'),
        quote(file_name or '', safe=''),
    )


def parse_private_url(file_url):
    """
    (key, file_name) of a generate_file URL, (None, None) for any other URL.
    Also reads URLs stored unquoted (older copies), where the file name may
    contain & # + or %, and old URLs without a file name.
    """
    if not file_url or not file_url.startswith(PRIVATE_URL_PREFIX + '?'):
        return None, None
    query = file_url[len(PRIVATE_URL_PREFIX) + 1:]
    if query.startswith('key='):
        key, sep, file_name = query[len('key='):].partition('&file_name=')
        return unquote(key) or None, unquote(file_name) if sep else None
    params = parse_qs(urlparse(file_url).query)
    return params.get('key', [None])[0], params.get('file_name', [None])[0]


def key_from_url(file_url, public_prefix=None):
    """S3 key a private or (with public_prefix) public File URL points to."""
    key, _ = parse_private_url(file_url)
    if key:
        return key
    if public_prefix and file_url and file_url.startswith(public_prefix):
        return unquote(file_url[len(public_prefix):]) or None
    return None


def get_bucket_name():
    return frappe.db.get_single_value('S3 File Attachment', 'bucket_name')


ACL_REFUSED_CODES = ('AccessControlListNotSupported', 'AccessDenied')


def s3_error_code(error):
    """
    S3 error code of a ClientError, or of the ClientError an
    S3UploadFailedError wraps. boto3 keeps it as context, and only in the
    message when the context is lost; the message also holds the file path
    and key, so only the last "An error occurred (<code>)" counts.
    """
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ClientError):
            return current.response.get('Error', {}).get('Code')
        current = current.__cause__ or current.__context__
    if isinstance(error, S3UploadFailedError):
        codes = re.findall(r'An error occurred \(([A-Za-z0-9.]+)\)', str(error))
        if codes:
            return codes[-1]
    return None


def acl_refused(error):
    """True if S3 refused an ACL: the bucket does not use ACLs or the request is denied."""
    return s3_error_code(error) in ACL_REFUSED_CODES


def log_acl_refused(file_name, key, error):
    """
    A public upload became a private object. A bucket without ACLs does
    this for every public upload, so that only goes to the app log;
    AccessDenied (missing s3:PutObjectAcl, Block Public Access) goes to the
    Error Log.
    """
    message = "File: {}\nKey: {}\nACL: public-read\nError: {}\n" \
        "Uploaded as a private object; the file keeps the generate_file URL.".format(
            file_name, key, str(error)
        )
    if s3_error_code(error) == 'AccessControlListNotSupported':
        frappe.logger("frappe_s3_attachment").info(message)
    else:
        frappe.log_error(title="S3 ACL Not Changed", message=message)


class S3Operations(object):

    def __init__(self):
        """
        Function to initialise the aws settings from frappe S3 File attachment
        doctype.
        """
        self.s3_settings_doc = frappe.get_doc(
            'S3 File Attachment',
            'S3 File Attachment',
        )
        if (
            self.s3_settings_doc.aws_key and
            self.s3_settings_doc.get_password('aws_secret')
        ):
            self.S3_CLIENT = boto3.client(
                's3',
                aws_access_key_id=self.s3_settings_doc.aws_key,
                aws_secret_access_key=self.s3_settings_doc.get_password('aws_secret'),
                region_name=self.s3_settings_doc.region_name,
                config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'})
            )
        else:
            self.S3_CLIENT = boto3.client(
                's3',
                region_name=self.s3_settings_doc.region_name,
                config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'})
            )
        self.BUCKET = self.s3_settings_doc.bucket_name
        self.folder_name = self.s3_settings_doc.folder_name

    def strip_special_chars(self, file_name):
        """
        Strips file charachters which doesnt match the regex.
        """
        regex = re.compile('[^0-9a-zA-Z._-]')
        file_name = regex.sub('', to_ascii(file_name))
        return file_name

    def key_generator(self, file_name, parent_doctype, parent_name):
        """
        Generate keys for s3 objects uploaded with file name attached.
        """
        hook_cmd = frappe.get_hooks().get("s3_key_generator")
        if hook_cmd:
            try:
                k = frappe.get_attr(hook_cmd[0])(
                    file_name=file_name,
                    parent_doctype=parent_doctype,
                    parent_name=parent_name
                )
                if k:
                    return k.rstrip('/').lstrip('/')
            except Exception:
                frappe.log_error(
                    title="S3 Key Generator Error",
                    message=frappe.get_traceback(),
                )

        file_name = file_name.replace(' ', '_')
        file_name = ensure_base_name(self.strip_special_chars(file_name))
        parent_doctype = parent_doctype.replace(' ', '_')
        key = ''.join(
            random.choice(
                string.ascii_uppercase + string.digits) for _ in range(8)
        )

        today = datetime.datetime.now()
        year = today.strftime("%Y")
        month = today.strftime("%m")
        day = today.strftime("%d")

        doc_path = None

        if not doc_path:
            if self.folder_name:
                final_key = self.folder_name + "/" + year + "/" + month + \
                    "/" + day + "/" + parent_doctype + "/" + key + "_" + \
                    file_name
            else:
                final_key = year + "/" + month + "/" + day + "/" + \
                    parent_doctype + "/" + key + "_" + file_name
            return final_key
        else:
            final_key = doc_path + '/' + key + "_" + file_name
            return final_key

    def upload_files_to_s3_with_key(
            self, file_path, file_name, is_private, parent_doctype, parent_name
    ):
        """
        Uploads a new file to S3 and returns its key. See upload_file.
        """
        return self.upload_file(
            file_path, file_name, is_private, parent_doctype, parent_name
        )[0]

    def upload_file(
            self, file_path, file_name, is_private, parent_doctype, parent_name
    ):
        """
        Uploads a new file to S3. Returns (key, public): public is True if
        the object was made public-read. A bucket that refuses the ACL
        (bucket owner enforced, Block Public Access, no s3:PutObjectAcl)
        gets a private object instead, which only the generate_file URL can
        serve.
        """
        try:
            mime_type = magic.from_file(file_path, mime=True)
        except Exception:
            mime_type = None
        content_type = (
            mime_type
            or mimetypes.guess_type(file_name)[0]
            or 'application/octet-stream'
        )
        key = self.key_generator(file_name, parent_doctype, parent_name)
        # S3 user metadata must be ASCII, so the original name is stored percent-encoded.
        extra_args = {
            "ContentType": content_type,
            "ContentDisposition": content_disposition(file_name, 'inline'),
            "Metadata": {
                "ContentType": content_type,
                "file_name": quote(file_name, safe=''),
            },
        }

        public = False
        acl_error = None
        try:
            if not is_private:
                try:
                    public_args = {**extra_args, "ACL": "public-read"}
                    self.S3_CLIENT.upload_file(
                        file_path, self.BUCKET, key, ExtraArgs=public_args
                    )
                    public = True
                except (ClientError, S3UploadFailedError) as e:
                    if not acl_refused(e):
                        raise
                    acl_error = e
            if not public:
                self.S3_CLIENT.upload_file(
                    file_path, self.BUCKET, key, ExtraArgs=extra_args
                )
                if acl_error is not None:
                    log_acl_refused(file_name, key, acl_error)

        except Exception as e:
            frappe.log_error(
                title="S3 Upload Error",
                message="File: {}\nKey: {}\nError: {}".format(file_name, key, str(e)),
            )
            raise
        return key, public

    def delete_from_s3(self, key):
        """ Delete file from s3"""
        if self.s3_settings_doc.delete_file_from_cloud:
            try:
                self.S3_CLIENT.delete_object(
                    Bucket=self.s3_settings_doc.bucket_name,
                    Key=key
                )
            except ClientError:
                frappe.throw(frappe._("Access denied: Could not delete file"))

    def read_file_from_s3(self, key):
        """
        Function to read file from a s3 file.
        """
        return self.S3_CLIENT.get_object(Bucket=self.BUCKET, Key=key)

    def get_url(self, key, file_name=None):
        """
        Return url.

        :param bucket: s3 bucket name
        :param key: s3 object key
        """
        if self.s3_settings_doc.signed_url_expiry_time:
            self.signed_url_expiry_time = self.s3_settings_doc.signed_url_expiry_time # noqa
        else:
            self.signed_url_expiry_time = 120
        params = {
                'Bucket': self.BUCKET,
                'Key': key,

        }
        if file_name:
            params['ResponseContentDisposition'] = content_disposition(file_name)

        url = self.S3_CLIENT.generate_presigned_url(
            'get_object',
            Params=params,
            ExpiresIn=self.signed_url_expiry_time,
        )

        return url

    def get_file_url(self, key, file_name, is_private):
        """
        URL stored in the File record: the generate_file endpoint for private
        files, the S3 object URL for public files.
        """
        if is_private:
            return private_file_url(key, file_name)
        return '{}/{}/{}'.format(
            self.S3_CLIENT.meta.endpoint_url,
            self.BUCKET,
            quote(key, safe='/'),
        )

    def get_public_prefix(self):
        return self.get_file_url('', None, False)

    def get_key(self, file_url):
        """
        S3 key of the object a File URL in this bucket points to, None for
        any other file. The URL is what gets served, so it decides.
        """
        return key_from_url(file_url, self.get_public_prefix())

    def set_acl(self, key, is_private):
        """
        Set the object ACL to match is_private. Returns False if ACLs cannot be
        changed: the bucket does not use them (bucket owner enforced), or S3
        refuses (no s3:PutObjectAcl permission, Block Public Access).
        """
        try:
            self.S3_CLIENT.put_object_acl(
                Bucket=self.BUCKET,
                Key=key,
                ACL='private' if is_private else 'public-read',
            )
        except ClientError as e:
            code = e.response.get('Error', {}).get('Code')
            if code in ACL_REFUSED_CODES:
                if code == 'AccessDenied':
                    frappe.log_error(
                        title="S3 ACL Not Changed",
                        message="Key: {}\nACL: {}\nError: {}".format(
                            key, 'private' if is_private else 'public-read', str(e)
                        ),
                    )
                return False
            raise
        return True


@frappe.whitelist()
def file_upload_to_s3(doc, method):
    """
    check and upload files to s3. the path check and
    """
    # Skip folders and records without a file URL (nothing to upload).
    if doc.is_folder or not doc.file_url:
        return

    # Skip if the URL already points to S3 (avoids re-uploading).
    if s3_file_regex_match(doc.file_url):
        return

    s3_upload = S3Operations()
    path = doc.file_url
    site_path = frappe.utils.get_site_path()
    parent_doctype = doc.attached_to_doctype or 'File'
    parent_name = doc.attached_to_name
    ignore_s3_upload_for_doctype = frappe.local.conf.get('ignore_s3_upload_for_doctype') or [
        'Data Import',
        'Prepared Report',
        'Repost Item Valuation',
    ]
    if parent_doctype not in ignore_s3_upload_for_doctype:
        if not doc.is_private:
            file_path = site_path + '/public' + path
        else:
            file_path = site_path + path

        if not os.path.exists(file_path):
            frappe.log_error(
                title="S3 Upload Skipped",
                message="Local file not found: {}".format(file_path),
            )
            return

        key, public = s3_upload.upload_file(
            file_path, doc.file_name,
            doc.is_private, parent_doctype,
            parent_name
        )

        # A public file whose object S3 kept private keeps is_private 0 and
        # the generate_file URL, like a privacy toggle without ACL support:
        # every logged-in user may read it, the bucket URL would answer 403.
        file_url = s3_upload.get_file_url(key, doc.file_name, not public)
        os.remove(file_path)
        frappe.db.sql("""UPDATE `tabFile` SET file_url=%s, folder=%s,
            old_parent=%s, content_hash=%s WHERE name=%s""", (
            file_url, 'Home/Attachments', 'Home/Attachments', key, doc.name))

        doc.file_url = file_url
        doc.content_hash = key

        # Only an upload for the image field itself is the new image; other
        # attachments (a datasheet PDF on an Item) must not replace it.
        image_field = frappe.get_meta(parent_doctype).get('image_field')
        if parent_name and image_field and doc.attached_to_field == image_field:
            frappe.db.set_value(
                parent_doctype, parent_name, image_field, file_url, update_modified=False
            )

        # Up to Frappe 15 the new URL is committed right here. Frappe 16 does not let
        # a document hook commit (it warns and ignores it): the request commits it.
        if not getattr(frappe.db, "_disable_transaction_control", 0):
            frappe.db.commit()


@frappe.whitelist()
def generate_file(key=None, file_name=None):
    """
    Function to stream file from s3.
    Validates that the requesting user has permission to access the file.
    """
    if key:
        s3_upload = S3Operations()
        rows = get_file_rows_for_key(key, s3_upload.get_public_prefix())
        if not rows:
            frappe.throw(
                frappe._("File not found."),
                frappe.DoesNotExistError
            )
        if not can_read_key(s3_upload, key, rows=rows):
            frappe.throw(frappe._("Not permitted"), frappe.PermissionError)

        signed_url = s3_upload.get_url(key, file_name)
        frappe.local.response["type"] = "redirect"
        frappe.local.response["location"] = signed_url
    else:
        frappe.local.response['body'] = "Key not found."
    return


def upload_existing_files_s3(name):
    """
    Function to upload all existing files.
    """
    file_doc_name = frappe.db.get_value('File', {'name': name})
    if file_doc_name:
        doc = frappe.get_doc('File', name)
        # Skip folders and records without a file URL.
        if doc.is_folder or not doc.file_url:
            return
        s3_upload = S3Operations()
        path = doc.file_url
        site_path = frappe.utils.get_site_path()
        parent_doctype = doc.attached_to_doctype or 'File'
        parent_name = doc.attached_to_name
        if not doc.is_private:
            file_path = site_path + '/public' + path
        else:
            file_path = site_path + path

        # File exists?
        if not os.path.exists(file_path):
            return

        key, public = s3_upload.upload_file(
            file_path, doc.file_name,
            doc.is_private, parent_doctype,
            parent_name
        )

        file_url = s3_upload.get_file_url(key, doc.file_name, not public)

        # Remove file from local.
        os.remove(file_path)

        frappe.db.sql(
            """UPDATE `tabFile` SET file_url=%s, folder=%s,
            old_parent=%s, content_hash=%s WHERE name=%s""",
            (file_url, "Home/Attachments", "Home/Attachments", key, doc.name),
        )
        frappe.db.commit()


def _escape_like(value):
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def get_file_rows_for_key(key, public_prefix=None):
    """
    File rows (name, file_url, content_hash) whose URL points at the S3 object
    `key`. One lookup on the file_url index; the exact key is compared here
    because LIKE ignores case.
    """
    # Raw SQL because frappe.get_all escapes the backslashes of a LIKE pattern again.
    conditions, values = [], []
    for key_in_url in {key, quote(key, safe='/')}:
        private_url = '{}?key={}'.format(PRIVATE_URL_PREFIX, key_in_url)
        conditions += ['file_url LIKE %s', 'file_url = %s']
        values += [_escape_like(private_url + '&') + '%', private_url]
        if public_prefix:
            conditions.append('file_url = %s')
            values.append(public_prefix + key_in_url)

    rows = frappe.db.sql(
        'SELECT name, file_url, content_hash FROM `tabFile` WHERE {}'.format(' OR '.join(conditions)),
        values,
        as_dict=True,
    )
    return [row for row in rows if key_from_url(row.file_url, public_prefix) == key]


def is_trusted_row(row, key):
    """
    A row that carries the object: the upload itself or a copy the app
    created for a user who could read the object, both with the key as
    content_hash. A row that only points its URL at the key grants nothing.
    """
    return bool(key) and row.content_hash == key


def get_files_for_key(s3, key, exclude=None):
    """Names of all File rows that use the S3 object `key`, copies included."""
    return [
        row.name for row in get_file_rows_for_key(key, s3.get_public_prefix())
        if row.name != exclude
    ]


def can_read_key(s3, key, exclude=None, rows=None, user=None):
    """True if the user (default: session user) may read a File row that carries the object."""
    if rows is None:
        rows = get_file_rows_for_key(key, s3.get_public_prefix())
    return any(
        frappe.has_permission('File', 'read', doc=row.name, user=user)
        for row in rows
        if row.name != exclude and is_trusted_row(row, key)
    )


def sync_s3_privacy(doc, method):
    """
    Follow a change of is_private on a File stored in S3: set the object ACL
    and move the URL between the public object URL and generate_file.
    Making the object private moves every row that uses it, because the
    public URL stops working for all of them. Only a row that carries the
    object may change its ACL or the other rows.
    """
    if doc.is_folder or not doc.get_doc_before_save() or not doc.has_value_changed('is_private'):
        return
    if not s3_file_regex_match(doc.file_url or ''):
        return

    s3 = S3Operations()
    key = s3.get_key(doc.file_url)
    if not key:
        return

    is_private = cint(doc.is_private)
    trusted = is_trusted_row(doc, key)
    acl_set = False
    if trusted:
        try:
            acl_set = s3.set_acl(key, is_private)
        except (ClientError, BotoCoreError) as e:
            frappe.log_error(
                title="S3 ACL Error",
                message="Key: {}\nError: {}".format(key, str(e)),
            )
            # Making a file private still works through the private URL;
            # making it public must not pretend to have worked.
            if not is_private:
                frappe.throw(frappe._("Could not change the S3 access of {0}.").format(doc.file_name))

    if is_private:
        if trusted:
            for name in get_files_for_key(s3, key, exclude=doc.name):
                row = frappe.get_doc('File', name)
                _move_file_url(row, s3.get_file_url(key, row.file_name, True), 1)
        _move_file_url(doc, s3.get_file_url(key, doc.file_name, True), 1)
    elif acl_set:
        _move_file_url(doc, s3.get_file_url(key, doc.file_name, False), 0)
    # Otherwise the object stays private in S3 and the row keeps the
    # generate_file URL; with is_private 0 every logged-in user may read it.


def _move_file_url(file_doc, file_url, is_private):
    old_url = file_doc.file_url
    if old_url == file_url and cint(file_doc.is_private) == is_private:
        return

    frappe.db.set_value(
        'File', file_doc.name,
        {'file_url': file_url, 'is_private': is_private},
        update_modified=False,
    )
    file_doc.file_url = file_url
    file_doc.is_private = is_private

    parent_doctype = file_doc.attached_to_doctype
    parent_name = file_doc.attached_to_name
    if old_url == file_url or not parent_doctype or not parent_name:
        return
    if not frappe.db.exists(parent_doctype, parent_name):
        return
    if not file_doc.fetch_attached_to_field(old_url):
        return
    if frappe.get_meta(parent_doctype).issingle:
        frappe.db.set_single_value(parent_doctype, file_doc.attached_to_field, file_url)
    else:
        frappe.db.set_value(
            parent_doctype, parent_name, file_doc.attached_to_field, file_url,
            update_modified=False,
        )


def s3_file_regex_match(file_url):
    """
    Match the public file regex match.
    """
    return re.match(
        r'^(https:|/api/method/frappe_s3_attachment.controller.generate_file)',
        file_url
    )


@frappe.whitelist()
def migrate_existing_files():
    """
    Enqueue the migration of existing files to s3 as a background job.
    """
    frappe.only_for('System Manager')

    frappe.enqueue(
        _migrate_existing_files_job,
        queue='long',
        timeout=3600,
    )
    frappe.msgprint(
        frappe._('File migration to S3 has been queued. You can track progress in the Error Log.'),
        alert=True,
    )
    return True


def _migrate_existing_files_job():
    """
    Background job that migrates existing local files to s3.
    """
    files_list = frappe.get_all(
        'File',
        fields=['name', 'file_url', 'is_folder'],
        filters={'is_folder': 0},
    )

    total = len(files_list)
    migrated = 0
    skipped = 0
    failed = 0

    for i, file in enumerate(files_list):
        try:
            if file['file_url'] and not s3_file_regex_match(file['file_url']):
                upload_existing_files_s3(file['name'])
                migrated += 1
            else:
                skipped += 1
        except Exception:
            failed += 1
            frappe.log_error(
                title='S3 Migration Error',
                message=frappe.get_traceback()
            )

        # Publish progress every 10 files.
        if (i + 1) % 10 == 0 or (i + 1) == total:
            frappe.publish_realtime(
                's3_migration_progress',
                {'current': i + 1, 'total': total},
            )

    frappe.log_error(
        title='S3 Migration Complete',
        message='Migrated: {}, Skipped: {}, Failed: {}, Total: {}'.format(
            migrated, skipped, failed, total
        ),
    )


# Transparent 1x1 GIF that stands in for an image a PDF must not show:
# wkhtmltopdf has nothing to fetch, and width, height and alt stay.
PLACEHOLDER_IMAGE = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


def _parse_image_src(src, public_prefix):
    """(key, file_name) of an <img> src that points at this bucket, else (None, None)."""
    src = src.replace("&amp;", "&")
    if PRIVATE_URL_PREFIX in src:
        # The src may carry the site URL in front of the endpoint.
        return parse_private_url(src[src.index(PRIVATE_URL_PREFIX):])
    return key_from_url(src, public_prefix), None


@contextmanager
def inline_images_as(users):
    """
    Decide which S3 images a PDF rendered inside this block may show with
    the permissions of `users` (a user or a list; each must be able to read
    the image) instead of the session user. Used where a job running as
    Administrator renders a print for someone else (email queue, Auto
    Repeat). None, Administrator or an empty list keeps the session user; a
    nested block adds its users to the outer ones.
    """
    if isinstance(users, str):
        users = [users]
    previous = getattr(frappe.local, "s3_inline_user", None)
    combined = list(previous or [])
    for user in users or []:
        if user and user != "Administrator" and user not in combined:
            combined.append(user)
    frappe.local.s3_inline_user = tuple(combined) or previous
    try:
        yield
    finally:
        frappe.local.s3_inline_user = previous


def get_inline_users():
    """Users whose permissions decide which S3 images a PDF may show."""
    return getattr(frappe.local, "s3_inline_user", None) or (frappe.session.user,)


def get_inline_user():
    """The first of get_inline_users()."""
    return get_inline_users()[0]


def email_queue_user(queue_doc):
    """
    User a print attached to a queued email is rendered for: the user who
    queued the email. The flush job runs as Administrator, so without this
    a user could mail themselves (or anyone) S3 images they may not read.
    Emails queued by Administrator (scheduler notifications) keep it.
    """
    owner = queue_doc.get("owner")
    if not owner or owner == "Administrator":
        return None
    return owner


def auto_repeat_users(auto_repeat):
    """
    Users an Auto Repeat print is rendered for: whoever created or last
    changed the Auto Repeat or its reference document. The scheduler job
    runs as Administrator.
    """
    users = [auto_repeat.get("owner"), auto_repeat.get("modified_by")]
    if auto_repeat.get("reference_doctype") and auto_repeat.get("reference_document"):
        reference = frappe.db.get_value(
            auto_repeat.reference_doctype, auto_repeat.reference_document,
            ["owner", "modified_by"], as_dict=True,
        )
        if reference:
            users += [reference.owner, reference.modified_by]
    return [user for user in users if user]


def _can_read_key_quietly(s3, key, rows):
    """can_read_key for get_inline_users() without the "no access" messages has_permission logs."""
    message_log = getattr(frappe.local, "message_log", None)
    count = len(message_log) if message_log is not None else 0
    try:
        return all(can_read_key(s3, key, rows=rows, user=user) for user in get_inline_users())
    finally:
        if message_log is not None:
            del message_log[count:]


def _hide_image(img):
    img["src"] = PLACEHOLDER_IMAGE
    if img.has_attr("srcset"):
        del img["srcset"]


def inline_s3_images(html):
    """
    Inline the S3 images of a page as base64 before wkhtmltopdf renders it.
    wkhtmltopdf fetches every remaining <img> URL, and Frappe's get_pdf
    fails the whole PDF ("broken image links", 417) if one of them fails.

    - generate_file URLs and bucket URLs of objects the user may read are
      inlined from S3, private objects behind a bucket URL too. The user is
      the session user, or the one set with inline_images_as (the sender of
      a queued email whose print the flush job renders as Administrator).
    - Images the user may not read, and objects that cannot be read, get a
      transparent placeholder, so the PDF renders without them. A user who
      may read a document does not see images that come from documents
      they may not read (e.g. Report 8D pictures in a publication).
    - Bucket URLs that no File row uses are left alone.

    Only the page body reaches this hook: Frappe moves the header and
    footer HTML (letter head) into separate files before it runs, so S3
    images there are still fetched by wkhtmltopdf. Virtual-hosted bucket
    URLs and CSS url() images are not handled either.
    """
    import base64

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    s3 = public_prefix = bucket = None

    for img in soup.find_all("img"):
        src = img.get("src") or ""
        is_private_url = PRIVATE_URL_PREFIX in src
        if not is_private_url:
            if "://" not in src:
                continue
            if bucket is None:
                try:
                    bucket = get_bucket_name() or ""
                except Exception:
                    bucket = ""
            if not bucket or bucket not in src:
                continue

        try:
            if s3 is None:
                s3 = S3Operations()
                public_prefix = s3.get_public_prefix()
            key, file_name = _parse_image_src(src, public_prefix)
            if not key:
                if is_private_url:
                    _hide_image(img)
                continue

            rows = get_file_rows_for_key(key, public_prefix)
            if not is_private_url and not rows:
                continue
            if not _can_read_key_quietly(s3, key, rows):
                _hide_image(img)
                continue

            mime_type = (file_name and mimetypes.guess_type(file_name)[0]) or mimetypes.guess_type(key)[0]
            if mime_type and not mime_type.startswith("image/"):
                # Readable, so wkhtmltopdf may fetch it as before.
                continue
            response = s3.read_file_from_s3(key)
            mime_type = mime_type or response.get("ContentType") or ""
            if not mime_type.startswith("image/"):
                response["Body"].close()
                continue
            content = response["Body"].read()
            img["src"] = "data:{};base64,{}".format(mime_type, base64.b64encode(content).decode())
            if img.has_attr("srcset"):
                del img["srcset"]
        except Exception:
            # S3 not reachable or the object is gone: the fetch would fail too.
            if is_private_url or s3 is not None:
                _hide_image(img)

    return str(soup)


def delete_from_cloud(doc, method):
    """Delete file from s3 unless another File row still uses the object."""
    if doc.is_folder or not s3_file_regex_match(doc.file_url or ''):
        return
    s3 = S3Operations()
    key = s3.get_key(doc.file_url)
    if not key or get_files_for_key(s3, key, exclude=doc.name):
        return
    s3.delete_from_s3(key)


@frappe.whitelist()
def ping():
    """
    Test function to check if api function work.
    """
    return "pong"
