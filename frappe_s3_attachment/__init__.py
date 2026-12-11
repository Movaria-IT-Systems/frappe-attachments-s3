# -*- coding: utf-8 -*-
from __future__ import unicode_literals

__version__ = '0.0.4'

try:
    # Also applied from the before_request and before_job hooks (see overrides).
    from frappe_s3_attachment.overrides import apply as _apply_overrides

    _apply_overrides()
except Exception:
    pass
