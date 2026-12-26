# SPDX-License-Identifier: AGPL-3.0-only
from flask import Blueprint

pam_bp = Blueprint('pam', __name__, template_folder='templates')

from .domain import pam_domain


@pam_bp.context_processor
def _inject_pam_translations():
    from flask_babel import gettext as _msg, ngettext as _nmsg

    def _gettext(string, **kw):
        raw = pam_domain.get_translations().gettext(string)
        if raw != string:
            return (raw % kw) if kw else raw
        return _msg(string, **kw)

    def _ngettext(string, plural, n):
        t = pam_domain.ngettext(string, plural, n)
        fallback = string if n == 1 else plural
        return t if t != fallback else _nmsg(string, plural, n)

    return {'_': _gettext, 'gettext': _gettext, 'ngettext': _ngettext}


from . import routes
from . import gap_routes  # noqa: E402,F401  (registers the gap analysis routes)
from . import species_admin  # noqa: E402,F401  (admin species editor)
from . import report_routes  # noqa: E402,F401  (downloadable DOCX report, Beta)
from . import weights_routes  # noqa: E402,F401  (verifier weights admin page)
from . import segment_rates_routes  # noqa: E402,F401  (automatic choice of segments, admin page)
from . import soundscape_routes  # noqa: E402,F401  (soundscape indices page, Beta)
from . import spectro_routes
from . import segment_comments  # noqa: E402,F401  (custom spectrograms + band presets on the verify page)
from . import audio_routes  # noqa: E402,F401  (admin audio upload queue, Beta)
from . import audio_sync_routes  # noqa: E402,F401  (sync client API for the owner's computer)
