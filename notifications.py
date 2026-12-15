# SPDX-License-Identifier: AGPL-3.0-only
"""Weekly email reminders to PAM verifiers about segments still waiting for them.

The acoustic twin of app/camera_traps/notifications.py (the copies are
independent on purpose: the two submodules never import each other).

A segment counts for a person when it is still ``pending``, the person has not
voted on it yet, the person may see its location (the access rule of the
verification page, ``routes.segment_access_sql_for``) and the person may see its
species (``species.required_role``: bats only for admins). The last condition is
stricter than the "remaining" card on the verification page, which ignores
``required_role``; a letter about segments the person can never open would be
wrong, so the letter may show a smaller number than the card.
"""
from flask import current_app
from flask_mail import Message
from sqlalchemy import text

from app.extensions import mail
from app.pam import access as pam_access

# Per-user opt-outs live in the host application (biomon: app/utils/
# notification_prefs.py + a `notify_*` column on User). shared-pam must keep
# working in a host that has no such registry, so the import is soft and the
# fallback treats "no preference stored" as still subscribed.
try:
    from app.utils.notification_prefs import is_enabled as _notifications_enabled
except ImportError:  # pragma: no cover - host without the registry
    def _notifications_enabled(user, key):
        return bool(getattr(user, f'notify_{key}', True))

#: Key of this reminder in the host's notification registry.
NOTIFICATION_KEY = 'pam_pending'

#: The letter goes out only from this many waiting segments.
MIN_PENDING = 10

#: Role whose holders get the reminder.
VERIFIER_ROLE = 'pam_verifier'


def _engine():
    from app.pam.utils import get_pam_engine
    return get_pam_engine()


def reminder_recipients():
    """Holders of the pam_verifier role who have an email and have not opted out.

    Like the camera-trap reminder: people who were given the role, not everybody
    whose higher role implies it. ``has_role`` is still asked, so a role withheld
    until an agreement is signed (biomon app/agreements) gets no letter.
    """
    from app.models import Role
    role = Role.query.filter_by(name=VERIFIER_ROLE).first()
    if not role:
        current_app.logger.info("Role %s not found, skipping PAM reminders", VERIFIER_ROLE)
        return []
    users = [u for u in role.users.all() if u.email and u.has_role(VERIFIER_ROLE)]
    opted_out = [u for u in users if not _notifications_enabled(u, NOTIFICATION_KEY)]
    if opted_out:
        current_app.logger.info(
            "PAM reminders: %d user(s) opted out of %s", len(opted_out), NOTIFICATION_KEY)
    return [u for u in users if _notifications_enabled(u, NOTIFICATION_KEY)]


def send_pam_verification_reminders(dry_run=False, only=None, echo=None):
    """Email every PAM verifier with at least ``MIN_PENDING`` waiting segments.

    Args:
        dry_run: count and report, send nothing.
        only: list of usernames; then exactly these people get the letter
            (role and threshold are not checked, the opt-out still is). For a
            test letter to oneself.
        echo: optional callable for one line per person (the CLI prints them).

    Returns:
        tuple[int, int]: (sent, skipped). In a dry run ``sent`` is the number
        that would have been sent.
    """
    if only:
        from app.models import User
        users = User.query.filter(User.username.in_(list(only))).all()
        missing = set(only) - {u.username for u in users}
        for name in sorted(missing):
            current_app.logger.warning("PAM reminders: no user %s", name)
        users = [u for u in users
                 if u.email and _notifications_enabled(u, NOTIFICATION_KEY)]
        threshold = 0
    else:
        users = reminder_recipients()
        threshold = MIN_PENDING
    if not users:
        current_app.logger.info("PAM reminders: nobody to remind")
        return 0, 0

    sent = skipped = 0
    with _engine().connect() as conn:
        for user in users:
            try:
                breakdown = pending_breakdown(conn, user)
                count = breakdown['total']
                if count >= threshold and count > 0:
                    if not dry_run:
                        _send_reminder_email(user, count, breakdown)
                    sent += 1
                    line = f"{'would send' if dry_run else 'sent'}: {user.username} ({count} segments)"
                    current_app.logger.info("PAM reminder %s", line)
                else:
                    skipped += 1
                    line = f"skipped: {user.username} ({count} segments)"
                if echo:
                    echo(line)
            except Exception as e:
                # One person's failure (bad address, SMTP hiccup) must not stop
                # the letters to everybody after them.
                conn.rollback()
                current_app.logger.error(
                    "PAM reminder failed for user %s: %s", user.id, e)
                if echo:
                    echo(f"error: {user.username}: {e}")
            else:
                conn.rollback()  # read-only; never leave the connection idle in a transaction
    return sent, skipped


def pending_breakdown(conn, user):
    """Split the segments waiting for ``user`` by where they come from.

    Returns a dict:
      ``total``         distinct segments, the number in the subject line;
      ``institutions``  ``[(name, count), ...]`` for each of the user's PAM
                        institutions with at least one segment, largest first;
      ``other``         segments on locations tied to none of those
                        institutions (public locations). For an admin the rows
                        cover every institution and ``other`` is segments whose
                        location belongs to no institution.
      ``is_admin``

    A location may belong to several of the user's institutions, so the rows can
    add up to more than ``total``.
    """
    from app.pam.routes import segment_access_sql_for

    is_admin = pam_access.is_admin(user)
    inst_ids = pam_access.allowed_institution_ids(user)
    acc_sql, params = segment_access_sql_for(user, 'seg')
    params = dict(params, user_id=user.id, is_admin=is_admin,
                  roles=pam_access.role_names(user), inst_ids=inst_ids)

    pending_cte = f"""
        WITH pend AS (
            SELECT seg.id, seg.recording_id
            FROM segments seg
            JOIN species s ON s.species_id = seg.species_id
            WHERE seg.status = 'pending'
              AND {acc_sql}
              AND (:is_admin OR s.required_role IS NULL OR s.required_role = ANY(:roles))
              AND NOT EXISTS (
                  SELECT 1 FROM segment_verifications sv
                  WHERE sv.segment_id = seg.id AND sv.user_id = :user_id)
        )
    """
    total = conn.execute(text(pending_cte + "SELECT COUNT(*) FROM pend"), params).scalar() or 0

    # Institutions the rows are about: the user's own, or every one for an admin.
    inst_scope = "TRUE" if is_admin else "li.institution_id = ANY(:inst_ids)"
    institutions, other = [], total
    if total and (is_admin or inst_ids):
        per_inst = conn.execute(text(pending_cte + f"""
            SELECT li.institution_id, COUNT(DISTINCT p.id)
            FROM pend p
            JOIN recordings r ON r.recording_id = p.recording_id
            JOIN location_institutions li ON li.location_id = r.location_id
            WHERE {inst_scope}
            GROUP BY li.institution_id
        """), params).fetchall()
        counts = {i: n for i, n in per_inst if n}
        if counts:
            from app.models import Institution
            names = {i.id: i.label('uk') for i in
                     Institution.query.filter(Institution.id.in_(list(counts))).all()}
            institutions = sorted(
                ((names.get(i, f'#{i}'), n) for i, n in counts.items()),
                key=lambda row: (-row[1], row[0]),
            )
        other = conn.execute(text(pending_cte + f"""
            SELECT COUNT(*) FROM pend p
            WHERE NOT EXISTS (
                SELECT 1 FROM recordings r
                JOIN location_institutions li ON li.location_id = r.location_id
                WHERE r.recording_id = p.recording_id AND {inst_scope})
        """), params).scalar() or 0

    return {'total': total, 'institutions': institutions, 'other': other,
            'is_admin': is_admin}


def _breakdown_lines(breakdown):
    """Text rows of the per-source table in the letter."""
    lines = [f"  {name}: {n}" for name, n in breakdown['institutions']]
    if breakdown['other']:
        label = ('Локації без установи'
                 if breakdown.get('is_admin') else 'Публічні локації')
        lines.append(f"  {label}: {breakdown['other']}")
    lines.append(f"  Всього: {breakdown['total']}")
    if sum(n for _, n in breakdown['institutions']) + breakdown['other'] \
            > breakdown['total']:
        lines.append("  (деякі локації належать кільком установам, тому вони "
                     "враховані в кількох рядках, а у «Всього» лише раз)")
    return lines


def _send_reminder_email(user, count, breakdown=None):
    site_url = current_app.config.get('SITE_URL', 'http://localhost:5000')
    verify_url = f"{site_url}/uk/pam/verification/verify"
    profile_url = f"{site_url}/uk/profile"
    name = getattr(user, 'full_name', None) or user.username

    word = _pluralize_uk(count, 'сегмент', 'сегменти', 'сегментів')

    msg = Message(
        subject=_encode_subject(f"У вас {count} {word} аудіо для верифікації, biomon"),
        recipients=[user.email],
    )
    # The opt-out instructions are spelled out click by click on purpose: there
    # is no one-click unsubscribe link (that would need a signed token and a
    # public route), so the letter has to be enough to find the checkbox.
    if breakdown:
        table = "\n".join(_breakdown_lines(breakdown))
        intro = (f"В акустичному моніторингу (PAM) є {count} {word} записів, "
                 f"що очікують на вашу верифікацію:\n\n{table}\n")
    else:
        intro = (f"В акустичному моніторингу (PAM) є {count} {word} записів, "
                 f"що очікують на вашу верифікацію.\n")
    msg.body = f"""Вітаю, {name}!

{intro}
Перейдіть за посиланням, щоб розпочати:
{verify_url}

---
Це автоматичне тижневе нагадування від системи biomon.

Не хочете отримувати ці листи? Це можна вимкнути самостійно:
1. Зайдіть на сайт і увійдіть у свій обліковий запис.
2. Відкрийте «Мій профіль»: {profile_url}
3. У розділі «Сповіщення» зніміть галочку про нагадування щодо акустичного
   моніторингу (PAM) і натисніть «Зберегти налаштування сповіщень».
Після цього нагадування більше не надходитимуть; доступ до системи та ваші
права лишаються без змін, і галочку можна повернути будь-коли.

Якщо у вас є питання, зверніться до адміністратора.
"""
    mail.send(msg)


def _pluralize_uk(n, form1, form2, form5):
    """Return the correct Ukrainian noun form for a numeral (1 / 2-4 / 5+ rule)."""
    n = abs(n) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return form5
    if n1 == 1:
        return form1
    if 2 <= n1 <= 4:
        return form2
    return form5


def _encode_subject(subject, max_chunk=30):
    """RFC 2047 subject split at word boundaries, each space leading a chunk.

    Header() splits long Cyrillic subjects wherever the byte budget ends and
    leaves a space at the end of an encoded word; some mail clients trim it and
    show "дляідентифікації". Here every chunk starts with its space instead, so
    nothing a client trims carries meaning. An ASCII result passes Flask-Mail's
    sanitize_subject unchanged.
    """
    import base64
    words = subject.split(' ')
    chunks, cur = [], words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) > max_chunk:
            chunks.append(cur)
            cur = ' ' + w
        else:
            cur += ' ' + w
    chunks.append(cur)
    return ' '.join(
        '=?utf-8?b?' + base64.b64encode(c.encode('utf-8')).decode('ascii') + '?='
        for c in chunks
    )
