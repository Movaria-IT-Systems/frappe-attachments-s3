<a href="https://zerodha.tech"><img src="https://zerodha.tech/static/images/github-badge.svg" align="right" /></a>

## Frappe S3 Attachment

Frappe app to make file upload automatically upload and read from s3.

#### Features.

1. Upload both public and private files to s3.
2. Stream files from S3, when file is viewed everytime.
3. Lets you add S3 credentials
    (aws key, aws secret, bucket name, folder name) through ui and migrate existing
    files.
4. Deletes from s3 whenever a file is deleted in ui.
5. Files are uploaded categorically in the format.
    {s3_folder_path}/{year}/{month}/{day}/{doctype}/{file_hash}

#### Installation.

1. bench get-app https://github.com/zerodhatech/Frappe-attachments-s3.git
2. bench install-app frappe_s3_attachment

#### Configuration Setup.

1. Open single doctype "s3 File Attachment"
2. Enter (Bucket Name, AWS key, AWS secret, S3 bucket Region name, Folder Name)
    Folder Name- folder name is the default folder path in s3.
3. Migrate existing files lets all the existing files in private and public folders
    to be migrated to s3.
4. Delete From Cloud when selected deletes the file form s3 bucket whenever a file
    is deleted from ui. By default the Delete from cloud will be unchecked.

#### Public files

A public file is uploaded with the `public-read` ACL and served from its
bucket URL. If the bucket refuses the ACL (ACLs disabled, Block Public
Access, no `s3:PutObjectAcl`), the object is uploaded private and the file
keeps is_private 0 with the generate_file URL: every logged-in user may
download it, as after making a file public in such a bucket. AccessDenied
writes an "S3 ACL Not Changed" entry to the Error Log; a bucket without
ACLs (AccessControlListNotSupported) only logs to the app log
(`frappe_s3_attachment.log`), since every public upload hits it.

#### Images in PDFs

wkhtmltopdf fetches every image URL left in a page, and Frappe fails the
whole PDF ("broken image links", 417) if one fetch fails. Before rendering,
the app therefore replaces S3 images in the page body (`<img src>` with a
generate_file URL, or a path-style bucket URL of an object a File row uses):

- an image the user may read (a File row that carries the object) is
  inlined from S3;
- an image the user may not read, or an object that cannot be read, becomes
  a transparent placeholder with the same width, height and alt text.

A user who may read a document does not see images that come from documents
they may not read. Example: a Documentation Reader without Report 8D read
gets the publication PDF of an 8D report without the Report 8D pictures.
To show those pictures, give the role read access to the source doctype;
the PDF never widens access.

Prints attached to queued emails (attach document print, notifications)
are rendered later by the email job, which runs as Administrator. Their S3
images follow the permissions of the user who queued the email, so a user
cannot mail out (or get back as the stored PDF) images they may not read.
Emails queued by Administrator, such as scheduled notifications, keep all
images. Emails queued by Guest (a notification with print triggered by a
web form or portal submission) only get private S3 images Guest may read,
i.e. placeholders, even for internal recipients. Auto Repeat notifications
(daily scheduler job) show only images that every user who created or
last changed the Auto Repeat or its reference document may read; earlier
editors are not checked. Other background
jobs a user starts (e.g. multi-document PDF downloads) already run as that
user.

These patches of Frappe are applied when the app is imported and, through
the `before_request` and `before_job` hooks, in every request and
background job (with developer_mode off nothing else imports the app in a
forked worker job). After an update that changes hooks.py run
`bench clear-cache` and restart the workers.

Not covered: the letter head and print-format header/footer (Frappe moves
them into separate files that wkhtmltopdf fetches itself), CSS `url()`
images, and virtual-hosted bucket URLs (`https://<bucket>.s3...`). Do not
put private S3 images there. Public bucket images also pass the File-row
permission check, so a user who cannot read the row gets the placeholder.

#### License

MIT
