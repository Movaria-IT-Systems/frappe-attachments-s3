from __future__ import unicode_literals

import datetime
import mimetypes
import os
import random
import re
import string
import unicodedata
from urllib.parse import parse_qs, quote, unquote, urlparse

import boto3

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
        Uploads a new file to S3.
        Strips the file extension to set the content_type in metadata.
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

        try:
            if is_private:
                self.S3_CLIENT.upload_file(
                    file_path, self.BUCKET, key, ExtraArgs=extra_args
                )
            else:
                try:
                    public_args = {**extra_args, "ACL": "public-read"}
                    self.S3_CLIENT.upload_file(
                        file_path, self.BUCKET, key, ExtraArgs=public_args
                    )
                except Exception:
                    self.S3_CLIENT.upload_file(
                        file_path, self.BUCKET, key, ExtraArgs=extra_args
                    )

        except Exception as e:
            frappe.log_error(
                title="S3 Upload Error",
                message="File: {}\nKey: {}\nError: {}".format(file_name, key, str(e)),
            )
            raise
        return key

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
            return "/api/method/{0}?key={1}&file_name={2}".format(
                "frappe_s3_attachment.controller.generate_file",
                quote(key, safe='/'),
                quote(file_name or '', safe=''),
            )
        return '{}/{}/{}'.format(
            self.S3_CLIENT.meta.endpoint_url,
            self.BUCKET,
            quote(key, safe='/'),
        )

    def get_key(self, file_url, content_hash=None):
        """
        S3 key of the object a File URL in this bucket points to, None for
        any other file. Copies made by amend have no content_hash, so the key
        is read from the URL then.
        """
        if not file_url:
            return None
        if file_url.startswith(PRIVATE_URL_PREFIX + '?'):
            return content_hash or parse_qs(urlparse(file_url).query).get('key', [None])[0]
        public_prefix = self.get_file_url('', None, False)
        if file_url.startswith(public_prefix):
            return content_hash or unquote(file_url[len(public_prefix):]) or None
        return None

    def set_acl(self, key, is_private):
        """
        Set the object ACL to match is_private. Returns False if the bucket
        does not support ACLs.
        """
        try:
            self.S3_CLIENT.put_object_acl(
                Bucket=self.BUCKET,
                Key=key,
                ACL='private' if is_private else 'public-read',
            )
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'AccessControlListNotSupported':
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

        key = s3_upload.upload_files_to_s3_with_key(
            file_path, doc.file_name,
            doc.is_private, parent_doctype,
            parent_name
        )

        file_url = s3_upload.get_file_url(key, doc.file_name, doc.is_private)
        os.remove(file_path)
        frappe.db.sql("""UPDATE `tabFile` SET file_url=%s, folder=%s,
            old_parent=%s, content_hash=%s WHERE name=%s""", (
            file_url, 'Home/Attachments', 'Home/Attachments', key, doc.name))

        doc.file_url = file_url

        if parent_doctype and frappe.get_meta(parent_doctype).get('image_field'):
            frappe.db.set_value(parent_doctype, parent_name, frappe.get_meta(parent_doctype).get('image_field'), file_url)

        frappe.db.commit()


@frappe.whitelist()
def generate_file(key=None, file_name=None):
    """
    Function to stream file from s3.
    Validates that the requesting user has permission to access the file.
    """
    if key:
        s3_upload = S3Operations()
        if not get_files_for_key(s3_upload, key):
            frappe.throw(
                frappe._("File not found."),
                frappe.DoesNotExistError
            )
        if not can_read_key(s3_upload, key):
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

        key = s3_upload.upload_files_to_s3_with_key(
            file_path, doc.file_name,
            doc.is_private, parent_doctype,
            parent_name
        )

        file_url = s3_upload.get_file_url(key, doc.file_name, doc.is_private)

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


def get_files_for_key(s3, key, exclude=None):
    """
    Names of the File rows that use the S3 object `key`: rows with the key as
    content_hash and copies that only carry it in their URL.
    """
    # Raw SQL because frappe.get_all escapes the backslashes of a LIKE pattern again.
    conditions = ['content_hash = %s']
    values = [key]
    for key_in_url in {key, quote(key, safe='/')}:
        private_url = '{}?key={}&'.format(PRIVATE_URL_PREFIX, key_in_url)
        conditions += ['file_url LIKE %s', 'file_url = %s']
        values += [_escape_like(private_url) + '%', s3.get_file_url('', None, False) + key_in_url]

    return frappe.db.sql_list(
        'SELECT name FROM `tabFile` WHERE ({}) AND name != %s'.format(' OR '.join(conditions)),
        values + [exclude or ''],
    )


def can_read_key(s3, key):
    """True if the session user may read any File row that uses the object."""
    return any(
        frappe.has_permission('File', 'read', doc=name)
        for name in get_files_for_key(s3, key)
    )


def sync_s3_privacy(doc, method):
    """
    Follow a change of is_private on a File stored in S3: set the object ACL
    and move the URL between the public object URL and generate_file.
    Making the object private moves every row that uses it, because the
    public URL stops working for all of them.
    """
    if doc.is_folder or not doc.get_doc_before_save() or not doc.has_value_changed('is_private'):
        return
    if not s3_file_regex_match(doc.file_url or ''):
        return

    s3 = S3Operations()
    key = s3.get_key(doc.file_url, doc.content_hash)
    if not key:
        return

    is_private = cint(doc.is_private)
    try:
        acl_set = s3.set_acl(key, is_private)
    except (ClientError, BotoCoreError) as e:
        frappe.log_error(
            title="S3 ACL Error",
            message="Key: {}\nError: {}".format(key, str(e)),
        )
        frappe.throw(frappe._("Could not change the S3 access of {0}.").format(doc.file_name))

    if is_private:
        for name in get_files_for_key(s3, key, exclude=doc.name):
            row = frappe.get_doc('File', name)
            _move_file_url(row, s3.get_file_url(key, row.file_name, True), 1)
        _move_file_url(doc, s3.get_file_url(key, doc.file_name, True), 1)
    elif acl_set:
        _move_file_url(doc, s3.get_file_url(key, doc.file_name, False), 0)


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


def inline_s3_images(html):
    """Convert S3 private image URLs to inline base64 so wkhtmltopdf
    can render them without needing a session cookie. Only images the
    session user may read are inlined."""
    import base64

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    s3 = None

    for img in soup.find_all("img"):
        src = img.get("src", "")
        if "/api/method/frappe_s3_attachment.controller.generate_file" not in src:
            continue

        parsed = urlparse(src.replace("&amp;", "&"))
        params = parse_qs(parsed.query)
        key = params.get("key", [None])[0]
        file_name = params.get("file_name", [None])[0]
        if not key:
            continue

        mime_type = mimetypes.guess_type(file_name or key)[0]
        if not mime_type or not mime_type.startswith("image/"):
            continue

        try:
            if s3 is None:
                s3 = S3Operations()
            if not can_read_key(s3, key):
                continue
            response = s3.read_file_from_s3(key)
            content = response["Body"].read()
            b64 = base64.b64encode(content).decode()
            img["src"] = "data:{};base64,{}".format(mime_type, b64)
        except Exception:
            pass

    return str(soup)


def delete_from_cloud(doc, method):
    """Delete file from s3 unless another File row still uses the object."""
    if doc.is_folder or not s3_file_regex_match(doc.file_url or ''):
        return
    s3 = S3Operations()
    key = s3.get_key(doc.file_url, doc.content_hash)
    if not key or get_files_for_key(s3, key, exclude=doc.name):
        return
    s3.delete_from_s3(key)


@frappe.whitelist()
def ping():
    """
    Test function to check if api function work.
    """
    return "pong"
