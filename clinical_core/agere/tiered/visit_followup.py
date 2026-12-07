"""Registered hospital identifiers and subsequent inpatient visits on the visit-group clock."""
import re


def install(db):
    visits = {row[1] for row in db.execute('PRAGMA table_info(visit_group)')}
    organizations = {row[1] for row in db.execute('PRAGMA table_info(organization)')}
    required = {'visit_group_id', 'patient_id', 'start_date', 'end_date', 'has_inpatient'}
    if not required <= visits:
        return
    directory = {'organization_id', 'npi'} <= organizations
    # A collision across either namespace must not turn into a false facility match.
    if directory:
        db.execute("""CREATE TEMP VIEW IF NOT EXISTS ask_facility_identifier AS
            WITH identifiers(identifier, facility_id) AS (
                SELECT trim(organization_id), organization_id FROM organization
                UNION
                SELECT trim(npi), organization_id FROM organization
            )
            SELECT identifier, count(DISTINCT facility_id) AS possible_facilities,
                   CASE WHEN count(DISTINCT facility_id)=1 THEN min(facility_id) END AS facility_id
            FROM identifiers WHERE nullif(identifier,'') IS NOT NULL AND nullif(trim(facility_id),'') IS NOT NULL
            GROUP BY identifier""")
    has_org = 'organization_id' in visits
    directory_join = ''
    facility = 'NULL'
    if directory and has_org:
        directory_join = """
            LEFT JOIN ask_facility_identifier a ON a.identifier=trim(i.organization_id)
            LEFT JOIN ask_facility_identifier b ON b.identifier=trim(r.organization_id)"""
        facility = """CASE WHEN a.facility_id IS NULL OR b.facility_id IS NULL THEN NULL
                           WHEN a.facility_id=b.facility_id THEN 'same' ELSE 'different' END"""
    index_org = 'i.organization_id' if has_org else 'NULL'
    return_org = 'r.organization_id' if has_org else 'NULL'
    transfer = 'r.transfer_in' if 'transfer_in' in visits else 'NULL'
    db.execute(f"""CREATE TEMP VIEW IF NOT EXISTS ask_later_inpatient_visit AS
        SELECT i.visit_group_id AS index_id, i.patient_id, i.end_date AS index_end,
               r.visit_group_id AS return_id, r.start_date AS return_start,
               CAST(julianday(date(r.start_date))-julianday(date(i.end_date)) AS INTEGER) AS days_after_end,
               {index_org} AS index_organization, {return_org} AS return_organization,
               {facility} AS facility_comparison, {transfer} AS return_transfer_in
        FROM visit_group i JOIN visit_group r ON r.patient_id=i.patient_id
            AND r.visit_group_id<>i.visit_group_id AND r.has_inpatient=1
            AND date(r.start_date)>=date(i.end_date)
        {directory_join}""")


def guide(question, available):
    if 'ask_later_inpatient_visit' not in available or not re.search(
            r'\b(?:returns?|readmi\w*|another inpatient|followed by an? inpatient|back to (?:the )?hospital)\b',
            question, re.I):
        return ''
    return (
        'Recorded inpatient returns: select the requested index cohort from visit_group. '
        'ask_later_inpatient_visit links any index visit to each subsequent same-person inpatient visit_group '
        'on the recorded visit end and next visit start. Use this relation for that event definition. '
        'Filter days_after_end to the requested inclusive interval before ranking by return_start,return_id '
        'per index_id for a first return. If two dates tie that order distinguishes records, not clinical sequence. '
        'Keep the index cohort with a LEFT JOIN or EXISTS to count index visits with no return. '
        'Use separate horizons for visits and fills. facility_comparison resolves local IDs and NPIs through the '
        'organization directory (same, different, or NULL if unresolved). A return flag of 1 is recorded transfer, '
        '0 is recorded as no transfer, and NULL is no information. A flag does not identify a sender or reason. '
        'An explicitly requested ADT, claim, or inpatient-unit timestamp uses its own source instead.'
    )
