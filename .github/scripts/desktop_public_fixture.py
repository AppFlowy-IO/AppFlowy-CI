"""Allow only the reviewed seed and local-only environment on Cloud workers."""

import hashlib
from pathlib import Path
import re

from desktop_cloud_fixture import install


# Both pins are part of the reviewed workflow revision. A caller cannot
# substitute another Compose file or insert credentials into the template.
LAYER = "0bbe8c55aa854b294c81df4230b7521f35251acec65357935fde9c3cfe9d6e36"
TEMPLATE = "4c7fa16806f2bfca1790ab819ca72f99a1862b2a97bd7137be1eefb23501c441"
TEMPLATE_SIZE = 2104


def check_template(data):
    if len(data) != TEMPLATE_SIZE or hashlib.sha256(data).hexdigest() != TEMPLATE:
        raise ValueError("Unreviewed environment template")


def verify_delivery(stream, template, suites):
    check_template(template)
    stream.seek(0)
    if hashlib.file_digest(stream, "sha256").hexdigest() != LAYER:
        raise ValueError("Unreviewed Cloud seed")
    if (not isinstance(suites, list) or len(suites) != 24 or "pdf_export" not in suites
            or not all(isinstance(s, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", s) for s in suites)
            or len(set(suites)) != len(suites)):
        raise ValueError("Unexpected Cloud suite inventory")


def prepare(archive: Path, template: Path, target: Path):
    # install verifies the layer digest before opening the tar and generates
    # separate JWT signing material and TLS files on each disposable worker.
    check_template(template.read_bytes())
    install(archive, LAYER, target, template)
