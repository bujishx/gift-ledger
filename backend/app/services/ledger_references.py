from sqlalchemy import or_, select

from app.db.backup_activity import record_change
from app.db.models import Contact, EventRecord, GiftRecord


def contact_has_references():
    return or_(
        select(EventRecord.id)
        .where(EventRecord.user_id == Contact.user_id, EventRecord.contact_id == Contact.id)
        .exists(),
        select(GiftRecord.id)
        .where(GiftRecord.user_id == Contact.user_id, GiftRecord.contact_id == Contact.id)
        .exists(),
    )


def record_referenced_contact_change(session, contact) -> None:
    if session.is_modified(contact) and session.scalar(
        select(contact_has_references()).select_from(Contact).where(Contact.id == contact.id)
    ):
        record_change(session)
