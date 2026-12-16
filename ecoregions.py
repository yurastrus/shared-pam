# SPDX-License-Identifier: AGPL-3.0-only
"""Ecoregion of a PAM location (since 2026-12-16).

The region a recorder stands in is a column of the location
(``locations.ecoregion_code`` → ``ecoregions``), not a property inherited from
its institution. The institution still decides access; the region only says
where the location is. Filters that pick "Roztochia" therefore select the
locations in Roztochia, whoever owns them.

``institutions.ecoregion_uk`` in the host database stays as the institution's
home region: it seeds the region of a new location and filled the column once
(``plan_backfill``, run by ``scripts.init_pam_location_ecoregions``).
"""
from typing import NamedTuple

from sqlalchemy import text


class ScopeSelection(NamedTuple):
    """An institution pick plus an ecoregion pick, combined as a union.

    "Institution A + Male Polissia" means A's locations and every location in
    Male Polissia, as the two controls of the scope picker read. Region values
    are codes; the old institution-side name ("Розточчя") is accepted too, so
    links saved before the change keep working.
    """
    institution_ids: tuple
    ecoregions: tuple


def selection_condition(selection, alias='l', prefix='sel'):
    """SQL fragment (without a leading AND) restricting ``alias`` to a selection.

    Returns ``(sql, params)``, or ``(None, {})`` when the selection is empty.
    """
    ids = [int(i) for i in selection.institution_ids]
    regions = [str(r) for r in selection.ecoregions if str(r).strip()]
    parts, params = [], {}
    if ids:
        parts.append(f"""EXISTS (
            SELECT 1 FROM location_institutions li_{prefix}
            WHERE li_{prefix}.location_id = {alias}.location_id
              AND li_{prefix}.institution_id = ANY(:{prefix}_inst_ids))""")
        params[f'{prefix}_inst_ids'] = ids
    if regions:
        parts.append(f"""{alias}.ecoregion_code IN (
            SELECT e_{prefix}.code FROM ecoregions e_{prefix}
            WHERE e_{prefix}.code = ANY(:{prefix}_regions)
               OR e_{prefix}.name_uk = ANY(:{prefix}_regions))""")
        params[f'{prefix}_regions'] = regions
    if not parts:
        return None, {}
    return '(' + ' OR '.join(parts) + ')', params


def split_selection(selection):
    """``(institution_ids, ecoregions)`` from a ScopeSelection or a plain id pick."""
    if isinstance(selection, ScopeSelection):
        return list(selection.institution_ids), list(selection.ecoregions)
    if not selection:
        return [], []
    if isinstance(selection, str):
        # -1 is a real pick ("a region with nothing in it"), so keep negatives.
        return [int(i) for i in selection.split(',') if i.strip().lstrip('-').isdigit()], []
    if isinstance(selection, (int, float)):
        return [int(selection)], []
    return [int(i) for i in selection], []


def display_name(row, lang_code):
    if lang_code == 'en' and row.name_en:
        return row.name_en
    return row.name_uk


def all_ecoregions(conn, lang_code):
    """Every ecoregion, in display order: ``[{'id': code, 'text': name}]``."""
    rows = conn.execute(text(
        "SELECT code, name_uk, name_en FROM ecoregions ORDER BY sort_order, name_uk"
    )).fetchall()
    return [{'id': r.code, 'text': display_name(r, lang_code)} for r in rows]


def ecoregions_of_locations(conn, lang_code, where_sql='TRUE', params=None):
    """Ecoregions that have at least one location matching ``where_sql`` (alias ``l``)."""
    rows = conn.execute(text(f"""
        SELECT e.code, e.name_uk, e.name_en
        FROM ecoregions e
        WHERE EXISTS (
            SELECT 1 FROM locations l
            WHERE l.ecoregion_code = e.code AND {where_sql})
        ORDER BY e.sort_order, e.name_uk
    """), params or {}).fetchall()
    return [{'id': r.code, 'text': display_name(r, lang_code)} for r in rows]


def code_for_institutions(institutions, code_by_name):
    """The single region code the given institutions agree on, else None.

    ``institutions`` are host Institution rows; ``code_by_name`` maps
    ``ecoregion_uk`` → code. Institutions without a region are ignored; two
    different regions mean "ask a person", so None.
    """
    codes = {code_by_name.get(i.ecoregion_uk) for i in institutions if i.ecoregion_uk}
    codes.discard(None)
    return codes.pop() if len(codes) == 1 else None


class BackfillPlan(NamedTuple):
    assign: dict          # location_id -> code
    conflicts: dict       # location_id -> sorted region names (several regions)
    no_region: list       # location_ids whose institutions have no region
    unknown_names: set    # institution region names missing from `ecoregions`


def plan_backfill(location_institutions, institution_region, code_by_name):
    """Region for every location from its institutions' home regions.

    ``location_institutions``: {location_id: [institution_id, ...]} for the
    locations still without a region. ``institution_region``: {institution_id:
    ecoregion_uk or None}. A location whose institutions name exactly one
    region gets it; several regions → conflict, none → left empty.
    """
    assign, conflicts, no_region, unknown = {}, {}, [], set()
    for lid, inst_ids in sorted(location_institutions.items()):
        names = {institution_region.get(i) for i in inst_ids}
        names.discard(None)
        names.discard('')
        for name in names:
            if name not in code_by_name:
                unknown.add(name)
        if not names:
            no_region.append(lid)
        elif len(names) > 1:
            conflicts[lid] = sorted(names)
        else:
            name = names.pop()
            if name in code_by_name:
                assign[lid] = code_by_name[name]
    return BackfillPlan(assign, conflicts, no_region, unknown)
