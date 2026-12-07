"""Bind structured interdisciplinary review entries to their received source records."""
from datetime import date
import json
import re


SCHEMA = 'observed-care-review-intake/1'
TABLES = {'received_care_review': (
    'record_id TEXT PRIMARY KEY,patient_id TEXT NOT NULL,site TEXT NOT NULL,review_id TEXT NOT NULL,'
    'discipline TEXT NOT NULL,topic TEXT NOT NULL,event_date TEXT NOT NULL,available_date TEXT NOT NULL,'
    'revision INTEGER NOT NULL,status TEXT NOT NULL,finding_code TEXT,related_record_id TEXT', ('record_id',),
)}
DISCIPLINES = {
    'nursing', 'physical therapy', 'occupational therapy', 'coding review', 'primary care', 'quality',
    'value-based care', 'pharmacy', 'patient access', 'care management', 'social work', 'specialty care',
    'cardiology', 'emergency care', 'clinical informatics', 'hospital operations', 'health economics',
}
STATUSES = ('confirmed', 'deferred', 'not documented')
SLUG = re.compile(r'[A-Z][A-Z0-9-]{1,39}')
FINDING_CODE = re.compile(r'[A-Z0-9][A-Z0-9_.-]{0,59}')


def compile_intake(db, manifest):
    ids = manifest.get('scope_record_ids')
    if (not isinstance(ids, list) or not ids or not all(isinstance(key, str) and key for key in ids)
            or len(ids) != len(set(ids))):
        raise ValueError('Care review intake needs a nonempty list of distinct original record IDs')
    projected = []
    for key in ids:
        raw = db.execute("""SELECT patient_id,organization_id,event_date,available_date,payload FROM record
                            WHERE record_id=? AND stream IN ('notes','documents','hie_documents')""", (key,)).fetchone()
        if raw is None:
            raise ValueError(f'Missing received care review: {key}')
        patient, site, event_day, available_day, source = raw
        entry = json.loads(source).get('interdisciplinary_review')
        if not isinstance(entry, dict):
            raise ValueError(f'Missing structured interdisciplinary review: {key}')
        review, discipline, topic = (entry.get(field) for field in ('review_id', 'discipline', 'topic'))
        revision, status, finding = (entry.get(field) for field in ('revision', 'status', 'finding_code'))
        related = entry.get('related_record_id')
        if (not patient or not site or not SLUG.fullmatch(site) or not isinstance(review, str) or not SLUG.fullmatch(review)
                or discipline not in DISCIPLINES or not isinstance(topic, str) or not SLUG.fullmatch(topic)
                or type(revision) is not int or revision < 1 or status not in STATUSES
                or (finding is not None and (not isinstance(finding, str) or not FINDING_CODE.fullmatch(finding)))
                or (status == 'confirmed') != (finding is not None)
                or date.fromisoformat(event_day) > date.fromisoformat(available_day)):
            raise ValueError(f'Invalid structured care review: {key}')
        if related is not None and (related == key or db.execute('SELECT patient_id FROM record WHERE record_id=?',
                                                                (related,)).fetchone() != (patient,)):
            raise ValueError(f'Linked care review evidence belongs to a different or unknown patient: {key}')
        projected.append(dict(record_id=key, patient_id=patient, site=site, review_id=review, discipline=discipline,
                              topic=topic, event_date=event_day, available_date=available_day, revision=revision,
                              status=status, finding_code=finding, related_record_id=related))
    return {'received_care_review': projected}
