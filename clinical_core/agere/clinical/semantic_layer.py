"""Semantic layer: typed, concept-normalised tables materialised from the received store.

Built once per source digest into `semantic.sqlite3` beside the store. Planners
query it with ordinary read-only SQL instead of exploring raw JSON, so one
generated query replaces many exploratory tool calls. Every row keeps its
source record_id; concept columns come from the concept library (all coding
systems and label variants), and measurement values carry both the received
value/unit and the canonical unit conversion.
"""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import hashlib, json, os, re, sqlite3, time

from . import aggregate, client_data, concepts, population_events, population_feeds, source_profile, therapy_barriers

VERSION = 'semantic-layer/20'  # 20: rejected dictionary identities withheld; correction references validate patient/analyte
# 19: ED encounter diagnoses (HL7 DG1 + ED claim dx; encounter_diagnosis.source/event_date), ED
# disposition, procedure_line (provider + payer claim lines), death
# (previous) 'semantic-layer/18'  # 18: lab results dated specimen > collected > event > recorded
# (previous) 'semantic-layer/17'  # 17: population_events (payer claim services, unified claims, pharmacy events)
GFR_UNNORMALIZED = 'gfr_unnormalized'  # 'glomerular filtration rate' results in a unit that is not per 1.73 m2 (mL/min)

# Source contract: streams whose records are successive snapshots of one business entity (key field).
# Other repeated ids (payments per account, lines per claim, fills per prescription) are separate events, not versions.
VERSIONED_STREAMS = {'patient_billing_accounts': 'account_id', 'medical_claims': 'claim_id', 'pharmacy_claim_transactions': 'claim_id',
                     'appointments': 'appointment_id', 'provider_remittance_advice': 'claim_id', 'advance_care_document_status': 'document_id'}

DDL = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE patient(patient_id TEXT PRIMARY KEY, age_reported INTEGER, sex_reported TEXT, coverage_type TEXT,
  coverage_status TEXT, pcp_clinician_id TEXT, pcp_practice_id TEXT);
CREATE TABLE record(record_id TEXT PRIMARY KEY, patient_id TEXT, stream TEXT, event_date TEXT, recorded_date TEXT,
  available_date TEXT, organization_id TEXT, payload TEXT);
CREATE TABLE condition(record_id TEXT, patient_id TEXT, source_table TEXT, concept TEXT, label TEXT, icd10 TEXT,
  snomed TEXT, onset TEXT, event_date TEXT, recorded_date TEXT, available_date TEXT, organization_id TEXT);
CREATE TABLE measurement(record_id TEXT, patient_id TEXT, source_table TEXT, concept TEXT, name TEXT, value REAL,
  unit TEXT, value_canonical REAL, unit_canonical TEXT, result_status TEXT, event_date TEXT, recorded_date TEXT,
  available_date TEXT, organization_id TEXT);
CREATE TABLE encounter(record_id TEXT, patient_id TEXT, source_table TEXT, encounter_id TEXT, type TEXT,
  type_concept TEXT, status TEXT, event_date TEXT, end_date TEXT, available_date TEXT, organization_id TEXT,
  attending_clinician_id TEXT, disposition TEXT);
CREATE TABLE visit(encounter_id TEXT, patient_id TEXT, type TEXT, type_concept TEXT, status TEXT, event_date TEXT,
  end_date TEXT, available_date TEXT, organization_id TEXT, attending_clinician_id TEXT, disposition TEXT, versions INTEGER);
CREATE TABLE stay(patient_id TEXT, admit_date TEXT, discharge_date TEXT, type TEXT, organization_id TEXT,
  readmitted_30d INTEGER, days_to_readmission INTEGER, discharge_known INTEGER, discharge_date_source TEXT, discharge_time_utc TEXT,
  admit_time_utc TEXT);
CREATE TABLE link(record_id TEXT, stream TEXT, field TEXT, target_record_id TEXT);
CREATE TABLE concept_patient(concept TEXT, kind TEXT, patient_id TEXT, records INTEGER, first_date TEXT, last_date TEXT,
  PRIMARY KEY(concept, patient_id));
CREATE TABLE claim_adjustment(claim_id TEXT, record_id TEXT, patient_id TEXT, adjudication_status TEXT, group_code TEXT,
  reason_code TEXT, category TEXT, amount_cents INTEGER, current_version INTEGER);
CREATE TABLE medication(record_id TEXT, patient_id TEXT, source_stream TEXT, evidence TEXT, drug_name TEXT, drug_class TEXT,
  status TEXT, event_date TEXT, available_date TEXT);
CREATE TABLE measurement_latest(patient_id TEXT, concept TEXT, event_date TEXT, value_canonical REAL, unit_canonical TEXT,
  same_day_values INTEGER, same_day_min REAL, record_id TEXT, PRIMARY KEY(patient_id, concept));
CREATE TABLE current_record(stream TEXT, key_field TEXT, business_id TEXT, record_id TEXT, patient_id TEXT, versions INTEGER,
  first_available_date TEXT, available_date TEXT, event_date TEXT, payload TEXT, PRIMARY KEY(stream, business_id));
CREATE TABLE social_need(patient_id TEXT, need TEXT, positive INTEGER, instrument TEXT, source_stream TEXT, source_field TEXT,
  event_date TEXT, record_id TEXT);
CREATE TEMP VIEW v_claim_rows AS SELECT json_extract(payload,'$.claim_id') AS claim_id, patient_id,
  json_extract(payload,'$.source_system') AS payer, json_extract(payload,'$.service_date') AS service_date,
  CAST(json_extract(payload,'$.benefit_year') AS TEXT) AS benefit_year, json_extract(payload,'$.status') AS status,
  json_extract(payload,'$.payer_paid_cents') AS payer_paid_cents, json_extract(payload,'$.billed_cents') AS billed_cents,
  json_extract(payload,'$.allowed_cents') AS allowed_cents, available_date, json_extract(payload,'$.available_time') AS available_time,
  json_extract(payload,'$.service_organization_id') AS service_organization_id, record_id
  FROM record WHERE stream = 'medical_claims' AND json_extract(payload,'$.claim_id') IS NOT NULL;
CREATE TABLE appointment(appointment_id TEXT PRIMARY KEY, patient_id TEXT, scheduled_date TEXT, booked_date TEXT, final_status TEXT,
  ever_no_show INTEGER, ever_cancelled INTEGER, ever_rescheduled INTEGER, kept INTEGER, organization_id TEXT, clinician_id TEXT,
  purpose TEXT, versions INTEGER);
CREATE TABLE claim(claim_id TEXT PRIMARY KEY, patient_id TEXT, payer TEXT, service_date TEXT, benefit_year TEXT, first_status TEXT,
  final_status TEXT, ever_denied INTEGER, denied_then_paid INTEGER, net_payer_paid_cents INTEGER, billed_cents INTEGER,
  allowed_cents INTEGER, first_available_date TEXT, last_available_date TEXT, service_organization_id TEXT, versions INTEGER);
"""
INDEXES = """
CREATE INDEX record_stream ON record(stream, patient_id);
CREATE INDEX condition_concept ON condition(concept, patient_id);
CREATE INDEX measurement_concept ON measurement(concept, patient_id);
CREATE INDEX encounter_concept ON encounter(type_concept, patient_id);
CREATE INDEX concept_patient_patient ON concept_patient(patient_id);
CREATE INDEX link_target ON link(target_record_id, stream);
CREATE INDEX visit_concept ON visit(type_concept, patient_id);
CREATE INDEX link_source ON link(record_id);
"""

SOURCE_COVERAGE = {
    'medical_claims': {
        'relations': ['claim', 'payer_claim'], 'default_relation': 'claim',
        'meaning': 'claim merges provider medical claims and distinct payer medical claims with adjudication/replacement and duplicate handling. '
                   'payer_claim contains only the received payer feed. Broad medical-claim amounts use claim; grouping by payer or PCP '
                   'does not restrict the source. Explicit payer-reported-only questions can use payer_claim with its counts_in_metrics policy. '
                   'CLAIM COUNTS (Mike 2026-10-25): payer/VBC contract reports use payer_claim with counts_in_metrics=1; '
                   'clinical utilization reports use deduplicated claim; unclear report context requires BOTH labeled counts. '
                   'Grouping by payer alone does not establish report context. Never add these overlapping relations together. '
                   'Observed amounts do not imply complete external cost capture.'},
    'medication_observations': {
        'relations': ['medication', 'record', 'current_record'],
        'meaning': 'Orders, list entries, reports, administrations and pickups are different observations. Neither presence nor absence of '
                   'a pickup establishes actual current use. Latest received record is not automatically current clinical state. '
                   'Use direct dated evidence with explicit polarity, preserve conflicts/unknowns, and separate target dose from tolerance.'},
    'diagnoses': {
        'relations': ['diagnosis_any', 'concept_patient', 'condition'],  'default_relation': 'diagnosis_any',
        'meaning': 'A documented diagnosis is an ICD-10 code on an EHR condition record (problem-list conditions included) or on a counted payer '
                   'claim (counts_in_metrics = 1); diabetes and CKD also count laboratory-evidence rows. Count patients with a code (or code range) '
                   'from diagnosis_any (the same evidence by code, one row per source record; count DISTINCT patient_id); count patients with a '
                   'library concept from concept_patient. condition alone is the EHR condition records, not the payer claim diagnoses, and '
                   'undercounts documented diagnoses.'},
    'screening': {
        'relations': ['social_need'],
        'meaning': 'An explicit screened negative is distinct from never screened. No row is unknown need, never a negative response.'},
}

DIAGNOSIS_ANY_VERSION = 3  # 3: + the decision-context lab-rule members (source lab_rule, icd10 LAB_RULE_*), stored lab rows for generic diabetes / CKD only; 2: the compiler's condition evidence (decision_context.py, Mike 2026-10-23): EHR condition rows + counted payer-claim diagnoses
DIAGNOSIS_ANY_DOC = ('Every documented ICD-10 diagnosis, one row per source record: patient_id, icd10 (upper case, as received, dotted), '
                     'source = condition (EHR condition records with is_diagnosis = 1, incl. EHR problem-list conditions, and, for diabetes and '
                     'CKD only, laboratory-evidence rows; assessment topics, rule-outs and the laboratory-evidence rows of every other condition '
                     'are not diagnoses) | payer_claim (payer_claim_diagnosis rows with counts_in_metrics = 1: current non-duplicate claim '
                     'versions whatever their adjudication, so claims-only members count), source_detail = the source table / claim status, '
                     'event_date (YYYY-MM-DD; claim service_from, condition date), record_ref = source record / claim id. This is the one '
                     'condition-evidence rule every path uses (grammar, compiler, metrics, families), read by ICD-10 code. Encounter diagnoses are '
                     'not part of it (encounter_diagnosis holds them). Members by the lab rule (diabetes: any current HbA1c >= 6.5; CKD: two eGFR < 60 at least 90 days apart) have no code: source = lab_rule, icd10 = LAB_RULE_DIABETES / LAB_RULE_CKD. Use it to count or list patients with a diagnosis code: SELECT '
                     "count(DISTINCT patient_id) FROM diagnosis_any WHERE icd10 LIKE 'F11%'. The same patient appears once per source record, so "
                     'always count DISTINCT patient_id. condition alone holds only EHR condition records and undercounts documented diagnoses '
                     '(payer claims add patients). By library concept (no codes) use concept_patient.')


def _diagnosis_any_sql(cols):
    """The diagnosis_any SELECT for the tables present (cols = {table: set of columns}); None when no diagnosis source exists."""
    from .decision_context import LAB_EVIDENCE_CONDITIONS
    parts = []
    c = cols.get('condition', set())
    if {'patient_id', 'icd10'} <= c:
        lab = ''
        if {'concept', 'diagnosis_basis'} <= c and 'is_diagnosis' in c:  # diabetes and CKD also count laboratory evidence (Mike 2026-10-21)
            names = ','.join("'" + n + "'" for n in LAB_EVIDENCE_CONDITIONS)
            lab = f" OR (is_diagnosis IS NULL AND diagnosis_basis = 'laboratory_evidence' AND concept IN ({names}))"
        keep = ' AND (is_diagnosis = 1' + (" OR (is_diagnosis IS NULL AND diagnosis_basis = 'ehr_problem_list')" if 'diagnosis_basis' in c else '') + lab + ')'             if 'is_diagnosis' in c else ''
        day = ' coalesce(event_date, recorded_date)' if {'event_date', 'recorded_date'} <= c else (' event_date' if 'event_date' in c else ' NULL')
        parts.append(f"SELECT patient_id, upper(trim(icd10)) AS icd10, 'condition' AS source, {'source_table' if 'source_table' in c else 'NULL'} AS source_detail, "
                     f"substr({day.strip()}, 1, 10) AS event_date, {'record_id' if 'record_id' in c else 'NULL'} AS record_ref "
                     f"FROM condition WHERE icd10 IS NOT NULL AND trim(icd10) <> ''{keep}")
    d, pc = cols.get('payer_claim_diagnosis', set()), cols.get('payer_claim', set())
    if {'patient_id', 'icd10', 'payer_claim_id'} <= d:
        joined = ' LEFT JOIN payer_claim c ON c.payer_claim_id = d.payer_claim_id' if {'payer_claim_id', 'final_status'} <= pc else ''
        counted = " AND coalesce(d.counts_in_metrics, 1) = 1" if 'counts_in_metrics' in d else ''
        day = 'coalesce(d.service_from, c.service_from)' if joined and 'service_from' in pc and 'service_from' in d else \
            ('d.service_from' if 'service_from' in d else 'NULL')
        parts.append(f"SELECT d.patient_id, upper(trim(d.icd10)), 'payer_claim', {'c.final_status' if joined else 'NULL'}, substr({day}, 1, 10), d.payer_claim_id "
                     f"FROM payer_claim_diagnosis d{joined} WHERE d.icd10 IS NOT NULL AND trim(d.icd10) <> ''{counted}")
    m = cols.get('measurement', set())
    if m:  # diabetes / CKD by the decision-context lab rule (no ICD-10 code exists for these members: icd10 = LAB_RULE_<concept>)
        from .decision_context import lab_rule_sql
        for name in LAB_EVIDENCE_CONDITIONS:
            rule = lab_rule_sql(name, {'measurement': m})
            if rule: parts.append(f"SELECT patient_id, 'LAB_RULE_{name.upper()}', 'lab_rule', NULL, substr(event_date, 1, 10), NULL FROM ({rule})")
    m = cols.get('measurement', set())
    if m:  # diabetes / CKD by the decision-context lab rule (no ICD-10 code exists for these members: icd10 = LAB_RULE_<concept>)
        from .decision_context import lab_rule_sql
        for name in LAB_EVIDENCE_CONDITIONS:
            rule = lab_rule_sql(name, {'measurement': m})
            if rule: parts.append(f"SELECT patient_id, 'LAB_RULE_{name.upper()}', 'lab_rule', NULL, substr(event_date, 1, 10), NULL FROM ({rule})")
    return ' UNION ALL '.join(parts) or None


CONCEPT_PATIENT_VERSION = 3  # 3: the lab rules (decision context v2), EHR rows by code set whatever their concept label, stored lab rows for generic diabetes / CKD only; 2: the condition rows of concept_patient are the compiler's condition evidence (decision_context.py), claims-only members included


def _condition_concept_sql(cols):
    """concept_patient's condition rows under the ONE condition-evidence rule: per library condition concept and patient, the EHR condition
    records (is_diagnosis = 1, problem-list conditions, and laboratory-evidence rows of diabetes / CKD) and the counted payer-claim
    diagnoses in the concept's code set (concepts.condition_evidence_sql, aggregated). None when the database holds neither source."""
    from .decision_context import LAB_EVIDENCE_CONDITIONS
    c, d = cols.get('condition', set()), cols.get('payer_claim_diagnosis', set())
    parts = []
    if {'patient_id', 'concept', 'is_diagnosis'} <= c:
        names = ','.join("'" + n + "'" for n in LAB_EVIDENCE_CONDITIONS)
        basis = ("(is_diagnosis IS NULL AND diagnosis_basis = 'ehr_problem_list') OR (is_diagnosis IS NULL AND diagnosis_basis = 'laboratory_evidence' "
                 f"AND concept IN ({names}))") if 'diagnosis_basis' in c else '0'
        parts.append(f"SELECT patient_id, concept, {'event_date' if 'event_date' in c else 'NULL'} AS event_date FROM condition "
                     f"WHERE concept IS NOT NULL AND (is_diagnosis = 1 OR {basis})")
        if 'icd10' in c:  # a condition is its code set: EHR diagnosis rows by code, whatever concept label they carry
            prefixes = ' UNION ALL '.join(f"SELECT '{name}' AS concept, '{code}' AS prefix" for name, v in concepts.CONDITIONS.items() for code in v['icd10'])
            dx = "is_diagnosis = 1" + (" OR (is_diagnosis IS NULL AND diagnosis_basis = 'ehr_problem_list')" if 'diagnosis_basis' in c else '')
            parts.append(f"SELECT x.patient_id, m.concept, {'x.event_date' if 'event_date' in c else 'NULL'} FROM condition x "
                         f"JOIN ({prefixes}) m ON x.icd10 LIKE m.prefix || '%' WHERE ({dx})")
    if {'patient_id', 'icd10', 'counts_in_metrics'} <= d:
        prefixes = ' UNION ALL '.join(f"SELECT '{name}' AS concept, '{code}' AS prefix" for name, v in concepts.CONDITIONS.items() for code in v['icd10'])
        parts.append(f"SELECT d.patient_id, m.concept, {'d.service_from' if 'service_from' in d else 'NULL'} FROM payer_claim_diagnosis d "
                     f"JOIN ({prefixes}) m ON d.icd10 LIKE m.prefix || '%' WHERE d.counts_in_metrics = 1")
    m = cols.get('measurement', set())
    if m:  # diabetes / CKD by lab rule (Mike 2026-10-24), as concept rows
        from .decision_context import lab_rule_sql
        for name in ('diabetes', 'chronic_kidney_disease'):
            rule = lab_rule_sql(name, {'measurement': m})
            if rule: parts.append(f"SELECT patient_id, '{name}' AS concept, event_date FROM ({rule})")
    if not parts: return None
    return ("SELECT concept, 'condition' AS kind, patient_id, count(*) AS records, min(event_date) AS first_date, max(event_date) AS last_date "
            "FROM (" + ' UNION ALL '.join(parts) + ') GROUP BY concept, patient_id')


def build_concept_patient_conditions(out):
    """(Re)write the condition rows of concept_patient inside an open semantic connection (the caller commits). -> rows."""
    tables = [r[0] for r in out.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    sql = _condition_concept_sql({t: _columns(out, t) for t in tables})
    if sql is None: return 0
    out.execute("DELETE FROM concept_patient WHERE kind = 'condition'")
    out.execute(f'INSERT OR REPLACE INTO concept_patient {sql}')
    out.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('concept_patient', str(CONCEPT_PATIENT_VERSION)))
    return out.execute("SELECT count(*) FROM concept_patient WHERE kind = 'condition'").fetchone()[0]


def ensure_concept_view(db):
    """concept_patient at the current condition-evidence definition on a connection to a semantic database built before it: a TEMP VIEW that
    keeps the stored measurement / encounter rows and recomputes the condition rows (shadowing the table; the stack file is untouched).
    -> 'table' | 'view' | None."""
    try:
        names = {r[0]: r[1] for r in db.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view')")}
        if 'concept_patient' not in names: return None
        try:
            ver = db.execute("SELECT value FROM meta WHERE key = 'concept_patient'").fetchone()
        except sqlite3.Error:
            ver = None
        if ver and ver[0] == str(CONCEPT_PATIENT_VERSION): return 'table'
        sql = _condition_concept_sql({t: _columns(db, t) for t, k in names.items() if k == 'table' and t != 'concept_patient'})
        if sql is None: return 'table'
        db.execute("CREATE TEMP VIEW IF NOT EXISTS concept_patient AS SELECT concept, kind, patient_id, records, first_date, last_date "
                   f"FROM main.concept_patient WHERE kind <> 'condition' UNION ALL {sql}")
        return 'view'
    except sqlite3.Error:
        return None


def build_diagnosis_any(out):
    """(Re)create diagnosis_any inside an open semantic connection: the all-source diagnosis relation (DIAGNOSIS_ANY_DOC). Idempotent;
    the caller commits. -> rows written (0 when no diagnosis source exists)."""
    tables = [r[0] for r in out.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    sql = _diagnosis_any_sql({t: _columns(out, t) for t in tables})
    out.execute('DROP TABLE IF EXISTS diagnosis_any')
    out.execute('CREATE TABLE diagnosis_any(patient_id TEXT, icd10 TEXT COLLATE NOCASE, source TEXT, source_detail TEXT, event_date TEXT, record_ref TEXT)')
    if sql: out.execute(f'INSERT INTO diagnosis_any {sql}')
    out.execute('CREATE INDEX diagnosis_any_code ON diagnosis_any(icd10, patient_id)')
    out.execute('CREATE INDEX diagnosis_any_patient ON diagnosis_any(patient_id)')
    out.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('diagnosis_any', str(DIAGNOSIS_ANY_VERSION)))
    return out.execute('SELECT count(*) FROM diagnosis_any').fetchone()[0]


def ensure_diagnosis_view(db):
    """Make diagnosis_any readable, at the current definition (DIAGNOSIS_ANY_VERSION), on a connection to a semantic database that does
    not hold the table yet or holds an older definition: a TEMP VIEW over the same SELECT, in the connection's own temp store (it shadows
    the older table), so the stack file stays untouched and a read-only connection works. -> 'table' | 'view' | None (no diagnosis
    source / failed: the query then fails as before)."""
    try:
        names = {r[0]: r[1] for r in db.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view')")}
        if 'diagnosis_any' in names:
            try:
                ver = db.execute("SELECT value FROM meta WHERE key = 'diagnosis_any'").fetchone()
            except sqlite3.Error:
                ver = None
            if ver and ver[0] == str(DIAGNOSIS_ANY_VERSION): return 'table'
        sql = _diagnosis_any_sql({t: _columns(db, t) for t, k in names.items() if k == 'table' and t != 'diagnosis_any'})
        if not sql: return 'table' if 'diagnosis_any' in names else None
        db.execute('CREATE TEMP VIEW IF NOT EXISTS diagnosis_any AS SELECT patient_id, icd10 COLLATE NOCASE AS icd10, source, source_detail, '
                   f'event_date, record_ref FROM ({sql})')
        return 'view'
    except sqlite3.Error:
        return None


def ensure_sdoh_latest_view(db):
    """sdoh_latest: each patient's latest MATCHED purchased-SDOH delivery (match_status exact or partial_address; unmatched rows carry no
    scores). A TEMP VIEW over sdoh_vendor in the connection's own temp store, so the stack file stays untouched. -> 'view' | None."""
    try:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
        if 'sdoh_vendor' not in names or 'sdoh_latest' in names: return None
        cols = [r[1] for r in db.execute('PRAGMA table_info(sdoh_vendor)')]
        if not {'patient_id', 'delivery_date', 'match_status', 'record_id'} <= set(cols): return None
        db.execute('CREATE TEMP VIEW IF NOT EXISTS sdoh_latest AS SELECT ' + ', '.join(cols) + ' FROM (SELECT v.*, ROW_NUMBER() OVER '
                   "(PARTITION BY patient_id ORDER BY delivery_date DESC, record_id DESC) AS rn FROM sdoh_vendor v "
                   "WHERE match_status IN ('exact', 'partial_address')) WHERE rn = 1")
        return 'view'
    except sqlite3.Error:
        return None


def upgrade_diagnosis_any(path, *, force=False):
    """Add diagnosis_any to an existing semantic.sqlite3 (a stack dir or the file). Idempotent: a database already at
    DIAGNOSIS_ANY_VERSION is left alone unless force. Writes the database: never run it while a benchmark reads the stack.
    The beside DuckDB copy (if any) is stale for the new table until duckdb_engine.build(sqlite_path). -> {'upgraded', 'rows'}"""
    path = Path(path)
    target = path / 'semantic.sqlite3' if path.is_dir() else path
    db = sqlite3.connect(target)
    try:
        have = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'diagnosis_any'").fetchone()
        ver = db.execute("SELECT value FROM meta WHERE key = 'diagnosis_any'").fetchone()
        if have and ver and ver[0] == str(DIAGNOSIS_ANY_VERSION) and not force:
            return {'upgraded': False, 'rows': db.execute('SELECT count(*) FROM diagnosis_any').fetchone()[0]}
        with db:
            rows = build_diagnosis_any(db)
        return {'upgraded': True, 'rows': rows}
    finally:
        db.close()


def upgrade_concept_patient(path, *, force=False):
    """Rewrite the condition rows of concept_patient in an existing semantic.sqlite3 (a stack dir or the file) at CONCEPT_PATIENT_VERSION.
    Idempotent: a database already at the version is left alone unless force. Measurement / encounter rows are kept. Writes the database:
    never run it while a benchmark reads the stack; the beside DuckDB copy is stale until duckdb_engine.build(sqlite_path). -> {'upgraded', 'rows'}"""
    path = Path(path)
    target = path / 'semantic.sqlite3' if path.is_dir() else path
    db = sqlite3.connect(target)
    try:
        ver = db.execute("SELECT value FROM meta WHERE key = 'concept_patient'").fetchone()
        if ver and ver[0] == str(CONCEPT_PATIENT_VERSION) and not force:
            return {'upgraded': False, 'rows': db.execute("SELECT count(*) FROM concept_patient WHERE kind = 'condition'").fetchone()[0]}
        with db:
            rows = build_concept_patient_conditions(db)
        return {'upgraded': True, 'rows': rows}
    finally:
        db.close()


SCHEMA_DOC = {
    'fill': 'Canonical picked-up fills (fill-events/3), one row per patient/class/ingredient fill event. '
            'Built only from medication rows with picked_up = 1 in payer_pharmacy_claims, pharmacy_dispenses or pharmacy_claims. '
            'Unpaid, reversed, returned-to-stock and prepared-only events do not qualify. Matching source channels within one day '
            'are deduplicated; source record_ids remain. A fill in a lookback is received dispensing evidence, not current use, '
            'adherence or an individualized tolerated dose. Unknown/conflicting duration does not establish supply end or a gap.',
    'patient': 'One row per roster patient. age_reported/sex_reported as received; coverage_type/status from latest coverage record, '
               'Use age_at(birth_date, as_of) for age. Feed-reported ages are historical metadata, never analytical age. '
               'else (population-feed members without one) coverage_type = line_of_business of the latest enrollment month and '
               'coverage_status active | inactive by whether a span covers the as-of date; coverage_source = coverage_record | '
               'enrollment_span (NULL = no coverage received). pcp_* = flattened latest assigned primary-care relationship; '
               'this attribute does not reconcile effective end dates, tied accounts or current responsibility. '
               'Use the governed care_team relation for dated documentary assignment.',
    'condition': 'One row per (condition record, matching library concept); concept NULL when no library concept matches. '
                 'Sources: conditions, condition_assessments, problem_lists. label = received description. '
                 'condition holds EHR condition records ONLY (no payer claim diagnoses, no encounter diagnoses): to count documented '
                 'diagnoses by ICD-10 code use diagnosis_any (all sources), by concept use concept_patient. '
                 'is_diagnosis=1 distinguishes actual diagnosis labels from assessment topics; use it for patients with a condition. '
                 'Concepts normalize mapped codes and subtypes; diabetes is the diabetes concept, CKD is chronic_kidney_disease.',
    'measurement': 'Labs and vitals, one row per (record, concept); concept NULL when unmapped. value/unit as received; '
                   'value_canonical in unit_canonical when the unit converts (else NULL). Cancelled results have value NULL. '
                   'concept egfr = BSA-normalised eGFR only (mL/min/1.73m2 or no unit); GFR results reported in another unit (mL/min, '
                   'measured GFR / clearance) are concept gfr_unnormalized and never count as eGFR. Use only result_current = 1 AND '
                   'excluded_reason IS NULL rows for values; value_censor marks censored strings (eGFR ">60" -> 60 with value_censor ">"); '
                   'see measurement_quality. Questionnaire totals are measurements too: mood_questionnaires rows (source_table '
                   'mood_questionnaires, one row per administration, name = instrument) carry concept phq9 (PHQ-9 total 0-27) or phq2 '
                   '(PHQ-2 total 0-6), value = total in points; event_time orders same-day administrations.',
    'encounter': 'Encounter records plus ADT notifications (source_table adt, type = ADT event). type_concept = library encounter concept. '
                 'ED visits that only ADT messages or payer claims carry (claims-only members) are added once each, deduplicated against '
                 'the EHR (source_table adt_messages | payer_medical_claims, type_concept emergency_visit); see utilization_event. '
                 'disposition on ED rows (type_concept emergency_visit) from ADT / claims when delivered: admitted (the visit '
                 'became an inpatient admission, A06 / A01 after ED registration or final patient class I), observation, else '
                 'the decoded discharge disposition (HL7 PV1-36, FHIR dischargeDisposition, institutional ED claim patient '
                 'status: home, snf, ...); NULL = not delivered (never assume home). Diagnoses: encounter_diagnosis.',
    'visit': 'One row per encounter (encounter records repeat once per status version; use visit, not encounter, to count visits). '
             'Latest version wins; versions = number of received versions.',
    'visit_group': ('One row per hospital visit (visit_groups.py): ED, observation and inpatient episodes from EHR encounters, ADT messages, '
                    'stays and claims grouped per patient by overlapping dates at the same facility (overnight ED -> admission joins). '
                    'visit_class = emergency | ed_to_observation | ed_to_inpatient | observation | observation_to_inpatient | direct_inpatient. '
                    'Clocks (ISO UTC, NULL when only a date was received): ed_arrival, ed_departure, admit_decision (ADT A06), inpatient_admit, '
                    'discharge_time; ed_hours, los_days (dates) and los_hours (clocks); discharge_known 0 = still in house at the snapshot. '
                    'members = source rows grouped (json), sources = contributing feeds. Use it for hospital-visit counts, flow and census.'),
    'stay': 'Distinct hospital stays (inpatient/observation encounters collapsed by admit day and overlap) with 30-day readmission flag. '
            'discharge_date and los_days are NULL when no discharge time was received (discharge_known = 0); never treat those as 0 days. '
            'discharge_date is the ADT discharge (A03) date of the stay\'s encounter when one was received (discharge_date_source = adt), '
            'else the date part of the encounter end_time (encounter_end_time_utc); discharge_time_utc keeps the UTC end timestamp. '
            'Readmission gaps use discharge_date. LOS uses one clock: admit_time_utc = UTC start of the admitting encounter; '
            'los_days = midnights between the UTC dates of admit_time_utc and discharge_time_utc, los_days_elapsed = fractional days '
            'between the two timestamps (state which one an answer uses); ADT/claims-only stays count local admit to local '
            'discharge dates. stay_source = encounters, or adt | payer_claim for admissions found only in ADT '
            'visits or inpatient (TOB 011x) / observation (revenue 0762) payer claims, so admission rates cover claims-only members; '
            'readmission flags of a patient with such stays are recomputed over all of the patient\'s stays.',
    'concept_patient': 'Patients having each library concept (condition, measurement, encounter), with record counts and first/last dates. '
                       'The condition rows are the one condition-evidence rule (EHR diagnoses incl. problem-list conditions, counted payer-claim '
                       'diagnoses in the concept\'s code set, laboratory evidence for diabetes and CKD): claims-only members count, rule-outs do not. '
                       'Governed per-patient concept membership: count patients with a named condition concept here (concept-level, no codes); '
                       'count patients by ICD-10 code from diagnosis_any.',
    'link': 'Every record-to-record reference (fields ending _record_id/_record_ids): record_id/stream of the referring record, '
            'field name, target_record_id. Indexed on target_record_id - use it for linkage questions (e.g. orders without dispenses).',
    'record': 'The CURRENT version of every received record (all streams): a record superseded by a later correction of the same stream '
              'is NOT here (current versions only). For every received payer medical adjudication, superseded versions included, read '
              'payer_adjudication. Use json_extract(payload, \'$.field\') for fields of streams not modelled above. '
              'payload supersedes_record_id is set on a correction: the record replaces that earlier record of the same stream '
              '(corrections per feed = records with it set, by stream; current version = not superseded). '
              "event_date_precision is retained inside payload, not a SQL column: read json_extract(payload, '$.event_date_precision'). "
              'Received values are minute | day | month | year | unknown; missing precision stays unknown. Do not infer day precision '
              'from the normalized event_date string or treat a failed column query as absence from the payload. Fields ending _record_id point at another '
              'record (see link).',
    'appointment': 'One row per appointment_id (appointments arrive as a booked record plus later status records). scheduled_date from '
                   'the latest version carrying a scheduled_date (a reschedule moves it), else the date of slot_start (population-feed '
                   'bookings send booked_at + slot_start); booked_date = earliest booked version; lead_time_days = scheduled_date - '
                   'booked_date, NULL when either is unknown. final_status = latest status received; ever_* flags over all versions; '
                   'kept = any arrived, attended or fulfilled version. outcome = kept | no_show (never kept) | cancelled (never kept '
                   'or no-show) | rescheduled | scheduled (still booked) | unassigned (unassigned_requires_review) | unknown. '
                   'These are different measures: unqualified no-show/current-status questions use final_status; explicitly '
                   'historical/ever questions use ever_no_show; explicitly history-based outcome questions use outcome. '
                   'A later cancellation or completion can change final_status while ever_no_show remains 1. '
                   'For rates state the status basis and denominator; do not substitute history for latest status.',
    'claim_adjustment': 'One row per adjustment line on each medical claim adjudication record: group_code (CO/PR/OA), reason_code '
                        '(X12 CARC), category (deductible, coinsurance, copay, contractual_adjustment, else group-code), amount_cents; '
                        'current_version = 1 on the claim\'s latest version.',
    'note_fact': 'Facts found only in free text (EF, symptoms, edema, dyspnea, medication non-adherence and reasons, social needs, '
                 'imaging findings, follow-up instructions, goals of care, smoking status) in notes, documents and HIE ED/discharge '
                 'summaries, with negation, temporality and evidence spans; copied-forward note lines count once per patient; rule '
                 'extractor admitted per fact type at >= 0.90 measured precision.',
    'medication': 'Observation evidence only: a pickup is not confirmed current use; no row or no fill in a window is unknown current use, not non-use. '
                  'Every medication mention, one row per (record, drug_class): source_stream and evidence (dispensed, claim, ordered, '
                  'listed, administered, reported, pharmacy_history, payer_claim = payer pharmacy claim), drug_name as received, status. drug_class from the active '
                  'ingredient (statin, beta_blocker, hf_evidence_based_beta_blocker, ace_inhibitor, arb, arni, mra, sglt2_inhibitor, '
                  'glp1_agonist, metformin, insulin, anticoagulant, opioid, ...); NULL when unclassified. drug_class values are exact ids '
                  '(full list and groups in drug_class_vocabulary): compare with = or IN, never LIKE - \'%beta%\' also matches '
                  'short_acting_beta_agonist and \'%antihistamine%\' matches both generations. Use beta_blocker, '
                  'first_generation_antihistamine (Beers), second_generation_antihistamine, short_acting_beta_agonist. '
                  'picked_up = 1 on fills that left the pharmacy (evidence dispensed | claim | payer_claim with status dispensed | '
                  'paid | completed, not reversed / returned to stock; prepared-only dispenses never count): use picked_up = 1 for '
                  'any fill, pickup or dispensing count. ONE pickup can arrive from two sources: the dispensing pharmacy '
                  '(pharmacy_dispenses, days in payload days_supply_reported) and the payer\'s pharmacy claim (payer_pharmacy_claims / '
                  'pharmacy_claims, days in payload days_supply). For fill counts or days\' supply never add the sources together: '
                  'take one fill per patient, drug class and fill date (e.g. per patient+event_date the larger days supply of the two '
                  'sources), then sum over dates; counting patients needs no such step.',
    'wellness_visit': 'One row per wellness_visit_services record: visit_type (medicare_annual_wellness, preventive_review, ...), '
                      'hcpcs_code, awv = 1 for a Medicare annual wellness visit (G0438 initial / G0439 subsequent, awv_kind), status '
                      '(count completed), coding_status, event_date, encounter_id. visit.wellness_visit_type / visit.awv mark the '
                      'encounter. Generic preventive reviews are not AWVs. source = ehr | payer_claim_line | claim_line: AWVs known only from a '
                      'claim line G0438/G0439 (payer claim or the client\'s own billing; not within 1 day of an EHR AWV) are rows too, so count AWVs here, not on visit.',
    'drug_class_vocabulary': 'Every medication.drug_class id with its groups (class_group: antihypertensive, raas_inhibitor, '
                             'diabetes_medication, beers_high_risk; NULL row = ungrouped class). Join on drug_class for group questions.',
    'normalization': 'measurement.loinc/component/lab_category, condition.is_diagnosis/icd10_category/chapter/chronic/'
                     'normalized_label, medication.ingredients/therapeutic_category, visit.setting come from the normalization '
                     'dictionary (each source string mapped once to standard terminology).',
    'measurement_latest': 'Latest DATED value per patient and measurement concept (undated rows never count as latest); '
                          'same_day_values/same_day_min for same-date ties (HEDIS uses the lowest).',
    'current_record': 'Latest version of each business entity in versioned (snapshot) streams: stream, key_field, business_id, '
                      'versions, payload of the latest version. Use it for current state (current balance, current claim status). '
                      'It drops what earlier versions carried: a status-history stream (appointments: booked -> rescheduled -> '
                      'fulfilled) records a reschedule reason or an interim status on an earlier version, so "ever" / "had to be '
                      'rescheduled because" questions read record WHERE stream = ... over all versions (count DISTINCT the key).',
    'social_need': 'Social-needs screening answers normalised across instruments: one row per (screen record, need) with positive 0/1. '
                   'need = food | transport | cost_of_care, plus housing | utilities | safety from AHC HRSN screens (instrument '
                   'AHC_HRSN; positive when any item for the need is answered yes; source_field = items:<item names>). transport positive = transport_difficulty_reported or transport unreliable '
                   '(family_ride/reliable = negative); cost_of_care = difficulty paying for care (social screen) or medical bills '
                   '(financial screen). Screened = has a row for that need.',
    'standards': 'Standard codes received from the source sit beside the local values (NULL when a release has none): '
                 'condition.icd10 (+icd10_source), measurement.loinc (+loinc_source = source | dictionary, loinc_dictionary, '
                 'reference_range, abnormal_flag), medication.rxnorm (+rxnorm_source = source | dictionary_ingredient, '
                 'rxnorm_ingredient) and medication.ndc, visit.principal_icd10/place_of_service, claim.drg/drg_grouper_version/'
                 'principal_diagnosis/diagnosis_codes (JSON)/billing_npi/rendering_npi/type_of_bill/cpt/hcpcs/local_charge_code, '
                 'patient.birth_date/race/ethnicity/preferred_language/interpreter_needed/marital_status/zip/county (FIPS)/state. '
                 'Source codes win over dictionary mappings; *_source records which was used. meta.standards holds coverage.',
    'diagnosis_any': DIAGNOSIS_ANY_DOC,
    'encounter_diagnosis': 'ICD-10-CM diagnoses coded on encounters, every encounter source: one row per (encounter_id, rank, '
                           'icd10, type, source). source = ehr (EHR encounter dx: Epic PAT_ENC_DX, athena/eCW encounter dx, FHIR '
                           'Encounter.diagnosis/reasonCode; type principal/primary/secondary) | hl7_adt (HL7 ADT DG1 segments of '
                           'every message of the hospital visit, encounter_id = visit number; type final | admitting | working, '
                           'rank = DG1 order) | payer_claim (diagnoses of the payer ED claims of an ED visit that has no EHR '
                           'chart: claim-only ED encounters (encounter_id = payer_claim_id) and ADT ED visits the claim matches '
                           'within a day; type principal = the claim principal, else secondary; codes the ADT DG1 already '
                           'carries are not repeated). event_date = the encounter date. ED diagnoses: JOIN encounter e USING '
                           "(encounter_id) WHERE e.type_concept = 'emergency_visit' (visit holds EHR encounters only). "
                           'Administrative contacts are uncoded by design.',
    'claim_line': "One row per line of the client's OWN medical claims (provider-side 837 billing): cpt or hcpcs (CPT/HCPCS "
                  'service code), local_charge_code (the local charge code, kept across releases), revenue_code (UB-04 lines), '
                  'units, charge_cents. Services billed by other providers arrive only on payer_claim_line: for "did the '
                  'patient have procedure X" use procedure_line (both sides, payer copies of our lines counted once).',
    'immunization': 'One row per immunization record: vaccine, product, cvx, mvx, status (administration_status), season (influenza '
                    'season as recorded, else July-June of the date, e.g. 2029-2030), source = ehr | payer_claim_line | claim_line '
                    '(influenza vaccine CPT / G0008 payer or own-billing claim lines not within 1 day of an EHR flu shot; code = '
                    'the billed code).',
    'clinician': 'Clinician reference rows: specialty, synthetic npi, NUCC taxonomy_code, organization_id.',
    'organization': 'Organization reference rows: organization_type, npi, taxonomy_code, tin, city/state/postal_code; facility_class '
                    '(hospital, ambulatory_surgery_center, imaging_idtf, urgent_care, dialysis, skilled_nursing, home_health, hospice, '
                    'ambulance, dme, pharmacy, laboratory, primary_care, outpatient_practice, payer, other) from the directory type; '
                    'place_of_service = most frequent CMS POS on claims billed under the organization NPI (place_of_service_claims = n).',
    'claim': 'One row per medical claim_id (adjudications arrive as successive records: denied, paid, reversed, re-paid). first_status '
             'by arrival order; final_status follows the adjudication chain (each reversal paired with the payment it reverses; '
             'final = last unreversed adjudication by event time), received_final_status = last-arrival status, '
             'live_payer_paid_cents = payer paid on unreversed payments; denied_then_paid = a denial later followed by payment; net_payer_paid_cents = paid minus reversed. '
             'Legacy rows without claim_id are excluded. claim_source = medical_claims (our provider remittances) | payer_medical_claims (payer-feed claims '
             'that are not the payer copy of one of our claims; a -R replacement folds into its original): every claim of the population. '
             'first_paid_date / first_reversal_date per claim; per-adjudication money in claim_adjudication.',
    'patient_population': 'patient.data_segment (deep_chart | claims_plus_ehr | claims_only | duplicate_chart; NULL in panel-only '
                          'releases), patient.line_of_business/payer_id (latest member_month). condition.diagnosis_basis, '
                          'diagnosing_encounter_id, diagnosis_date (onset, else event date) on conditions records.',
    'death': 'One row per patient with any reported death. death_date = the preferred source (CCLF8 / ALR bene_death_dt '
             'first, then other payer death records, then EHR: epic, athena, ecw, fhir, then EHR demographic updates); '
             'death_source names it. Every source keeps its own date column (cclf8_death_date, payer_death_date, '
             'epic_death_date, athena_death_date, ecw_death_date, fhir_death_date, demographic_update_death_date) so a '
             'question can pick its sources; sources = comma list, sources_disagree = 1 when the dates differ, '
             'first_reported_date = earliest arrival, record_ids = JSON list. enrollment_death_term_date = a payer '
             'enrollment span terminated for death (coverage_end): evidence of death but not a death date, never in '
             'death_date. EHR death columns count only when they hold a real date (column-shifted junk is dropped at staging). '
             '"Alive at X" = no death_date on or before X; "died in period" = death_date in the period.',
    **population_feeds.SCHEMA_DOC,
    **population_events.SCHEMA_DOC,
    **client_data.SCHEMA_DOC,
    **therapy_barriers.SCHEMA_DOC,
}


def _date(r): return (r.get('event_date') or '')[:10] or None


def _result_date(r):
    """A lab result's clinical date: specimen time, else collected time, else event date, else recorded date (a result
    delivered without an event date is still dated, not dropped from time-windowed questions)."""
    for k in ('specimen_time', 'collected_time', 'event_date', 'recorded_date'):
        v = r.get(k)
        if v:
            return str(v)[:10]
    return None


MED_SOURCES = [  # stream, name field, status field, evidence label
    ('pharmacy_dispenses', 'medication_name', 'status', 'dispensed'), ('pharmacy_claims', 'medication_name', 'transaction_status', 'claim'),
    ('medication_orders', 'medication_name', 'status', 'ordered'), ('medication_lists', 'name', None, 'listed'),
    ('medication_administrations', 'medication_name', 'administration_status', 'administered'),
    ('reported_medication_entries', 'medication_name_reported', 'use_statement', 'reported'),
    ('pharmacy_history', 'medication_name', 'reported_status', 'pharmacy_history'),
    ('payer_pharmacy_claims', 'drug_name', 'claim_status', 'payer_claim')]


# Scored questionnaires whose totals are measurements (one row per administration; concept from the instrument name).
QUESTIONNAIRE_STREAMS = ('mood_questionnaires',)
QUESTIONNAIRE_CONCEPTS = ('phq9', 'phq2')


def _questionnaire_concept(instrument):
    name = str(instrument or '').strip()
    return next((c for c in QUESTIONNAIRE_CONCEPTS
                 if re.fullmatch(concepts.MEASUREMENTS[c]['names'], name, re.I)), None)


# Appointment status values received (v2.3 warehouse: arrived 403, attended 1,671, booked 38,677, cancelled 1,532,
# fulfilled 31,886, no_show 2,219, rescheduled 347, unassigned_requires_review 25 records), each mapped deliberately:
APPOINTMENT_KEPT = ('arrived', 'attended', 'fulfilled')          # patient seen: kept
APPOINTMENT_NO_SHOW = ('no_show',)                              # no-show (only when never kept)
APPOINTMENT_CANCELLED = ('cancelled',)                          # cancelled (only when never kept / no-show)
APPOINTMENT_SCHEDULED = ('booked',)                             # still scheduled, no outcome yet
# 'rescheduled' supersedes the slot: the appointment's outcome comes from later versions (outcome 'rescheduled' when none came).
APPOINTMENT_REVIEW = ('unassigned_requires_review',)            # scheduling contact unresolved: outcome 'unassigned'
# Any other status value: outcome 'unknown'.


# X12 claim adjustment reason codes most used in patient-responsibility questions.
CARC = {('PR', '1'): 'deductible', ('PR', '2'): 'coinsurance', ('PR', '3'): 'copay', ('CO', '45'): 'contractual_adjustment'}


def _revenue_cycle(out):
    """Claim timing and adjustment primitives: first original submission, first payer cash, net cash, and adjustment lines."""
    for col in ('first_submitted_date TEXT', 'first_payer_cash_date TEXT', 'net_payer_cash_cents INTEGER', 'first_adjudication_date TEXT'):
        out.execute(f'ALTER TABLE claim ADD COLUMN {col}')
    out.execute("""CREATE TEMP TABLE subs AS SELECT json_extract(payload,'$.claim_id') AS claim_id, min(event_date) AS first_sub
                     FROM record WHERE stream = 'medical_claim_submissions'
                     AND coalesce(json_extract(payload,'$.submission_kind'),'original') = 'original' GROUP BY 1""")
    out.execute('CREATE INDEX temp.subs_claim ON subs(claim_id)')
    out.execute('UPDATE claim SET first_submitted_date = (SELECT first_sub FROM subs WHERE subs.claim_id = claim.claim_id)')
    out.execute("""CREATE TEMP TABLE adjud AS SELECT json_extract(payload,'$.claim_id') AS claim_id, min(event_date) AS first_adj
                     FROM record WHERE stream = 'medical_claims' GROUP BY 1""")
    out.execute('CREATE INDEX temp.adjud_claim ON adjud(claim_id)')
    out.execute('UPDATE claim SET first_adjudication_date = (SELECT first_adj FROM adjud WHERE adjud.claim_id = claim.claim_id)')
    out.execute("""CREATE TEMP TABLE cash AS SELECT json_extract(payload,'$.claim_id') AS claim_id,
                     min(CASE WHEN json_extract(payload,'$.allocated_cents') > 0 THEN event_date END) AS first_cash,
                     sum(json_extract(payload,'$.allocated_cents')) AS net_cash
                     FROM record WHERE stream = 'payer_cash_allocations' GROUP BY 1""")
    out.execute('CREATE INDEX temp.cash_claim ON cash(claim_id)')
    out.execute('UPDATE claim SET first_payer_cash_date = (SELECT first_cash FROM cash WHERE cash.claim_id = claim.claim_id), '
                'net_payer_cash_cents = (SELECT net_cash FROM cash WHERE cash.claim_id = claim.claim_id)')
    current = {rid for (rid,) in out.execute("SELECT record_id FROM current_record WHERE stream = 'medical_claims'")}
    rows = []
    for rid, pid, payload in out.execute("SELECT record_id, patient_id, payload FROM record WHERE stream = 'medical_claims'"):
        r = json.loads(payload)
        for a in (r.get('adjustments') or []):
            if not isinstance(a, dict): continue
            g, code = str(a.get('group') or ''), str(a.get('reason_code') or '')
            rows.append((r.get('claim_id'), rid, pid, r.get('status'), g, code, CARC.get((g, code), f'{g}-{code}'),
                         a.get('amount_cents'), int(rid in current)))
    out.executemany('INSERT INTO claim_adjustment VALUES (?,?,?,?,?,?,?,?,?)', rows)
    out.execute('CREATE INDEX claim_adjustment_claim ON claim_adjustment(claim_id)')


NORMALIZATION = Path(__file__).resolve().parents[3] / 'config' / 'agere' / 'normalization'


def _dictionary(domain):
    target = NORMALIZATION / f'{domain}.json'
    return json.loads(target.read_text())['entries'] if target.exists() else {}


def _cuis(v):
    c = v.get('rxnorm_ingredient_cui')
    return ','.join(str(x) for x in c) if isinstance(c, list) else (str(c) if c not in (None, '') else None)


def _cui(v):
    """Single-ingredient CUI only; combination products stay uncoded rather than picking one ingredient."""
    c = v.get('rxnorm_ingredient_cui')
    if isinstance(c, list): c = c[0] if len(c) == 1 else None
    return str(c) if c not in (None, '') else None


def _normalize(out):
    """Apply the normalization dictionary (each distinct source string mapped once to standard terminology).
    Rules stay authoritative where they map; the dictionary fills gaps and adds standard codes and categories."""
    labs, conds, meds, encs = (_dictionary(d) for d in ('labs', 'conditions', 'medications', 'encounters'))
    # Jev second check (normalization_check): a dictionary mapping Jev rejected or ranked below the rules (p >= 0.8) is not
    # applied; rule mappings and source codes are untouched. Every verdict lands in the normalization_check table below.
    from . import normalization_check
    held = {d: normalization_check.withheld(d) for d in ('labs', 'medications', 'encounters')}
    for col in ('component TEXT', 'lab_category TEXT'):
        out.execute(f'ALTER TABLE measurement ADD COLUMN {col}')
    # loinc / loinc_source were filled from source codes by _standards; the dictionary only fills the gaps.
    accepted = {k for k,v in labs.items() if (v.get('confidence') or 0) >= 0.8 and k not in held['labs']}
    out.executemany("""UPDATE measurement SET loinc_dictionary = ?, component = ?, lab_category = ?, concept = coalesce(concept, ?),
                         loinc_source = CASE WHEN loinc IS NOT NULL THEN loinc_source WHEN ? IS NOT NULL THEN 'dictionary' END,
                         loinc = coalesce(loinc, ?) WHERE name = ?""",
                    [(v.get('loinc'), v.get('component') if k in accepted else None, v.get('category') if k in accepted else None,
                      v.get('agere_concept') if k in accepted else None,
                      v.get('loinc') if k in accepted else None, v.get('loinc') if k in accepted else None, k) for k, v in labs.items()])
    # Source LOINC identifies the analyte even when the local name is not in the concept library or dictionary.
    by_loinc = defaultdict(set)
    for k, v in labs.items():
        if v.get('loinc') and v.get('agere_concept') and (v.get('confidence') or 0) >= 0.8 and k not in held['labs']: by_loinc[v['loinc']].add(v['agere_concept'])
    out.executemany("UPDATE measurement SET concept = ? WHERE concept IS NULL AND loinc_source = 'source' AND loinc = ?",
                    [(next(iter(cs)), code) for code, cs in by_loinc.items() if len(cs) == 1])
    for col in ('is_diagnosis INTEGER', 'icd10_category TEXT', 'chapter TEXT', 'chronic INTEGER', 'normalized_label TEXT'):
        out.execute(f'ALTER TABLE condition ADD COLUMN {col}')
    out.executemany('UPDATE condition SET is_diagnosis = ?, icd10_category = ?, chapter = ?, chronic = ?, normalized_label = ? WHERE label = ?',
                    [(None if v.get('is_diagnosis') is None else int(bool(v['is_diagnosis'])), v.get('icd10_category'), v.get('chapter'),
                      None if v.get('chronic') is None else int(bool(v['chronic'])), v.get('normalized_label'), k) for k, v in conds.items()])
    for col in ('ingredients TEXT', 'therapeutic_category TEXT'):
        out.execute(f'ALTER TABLE medication ADD COLUMN {col}')
    out.executemany('UPDATE medication SET ingredients = ?, therapeutic_category = ? WHERE drug_name = ?',
                    [(', '.join(v.get('ingredients') or []), v.get('therapeutic_category'), k) for k, v in meds.items()])
    # Drug classes: union of rule classes and dictionary classes (dictionary catches abbreviations such as ASA, HCTZ).
    extra = []
    for name, v in meds.items():
        have = {c for (c,) in out.execute('SELECT DISTINCT drug_class FROM medication WHERE drug_name = ? AND drug_class IS NOT NULL', (name,))}
        add = [c for c in (v.get('drug_classes') or []) if c not in have and (v.get('confidence') or 0) >= 0.8 and name not in held['medications']]
        if not add: continue
        for row in out.execute('SELECT DISTINCT record_id, patient_id, source_stream, evidence, drug_name, status, event_date, available_date, '
                               'therapeutic_category, ingredients FROM medication WHERE drug_name = ?', (name,)).fetchall():
            extra += [(row[0], row[1], row[2], row[3], row[4], c, row[5], row[6], row[7], row[9], row[8]) for c in add]
    out.executemany('INSERT INTO medication(record_id, patient_id, source_stream, evidence, drug_name, drug_class, status, event_date, '
                    'available_date, ingredients, therapeutic_category) VALUES (?,?,?,?,?,?,?,?,?,?,?)', extra)
    out.execute("DELETE FROM medication WHERE drug_class IS NULL AND drug_name IN (SELECT drug_name FROM medication WHERE drug_class IS NOT NULL)")
    _medication_codes(out)  # rows added above for dictionary classes need their source codes too
    # RxNorm: the source product RxCUI wins; the dictionary ingredient CUI fills rows the source left uncoded.
    out.executemany("""UPDATE medication SET rxnorm_ingredient = ?,
                         rxnorm_source = CASE WHEN rxnorm IS NOT NULL THEN rxnorm_source WHEN ? IS NOT NULL THEN 'dictionary_ingredient' END,
                         rxnorm = coalesce(rxnorm, ?) WHERE drug_name = ?""",
                    [(_cuis(v), _cui(v), _cui(v), k) for k, v in meds.items()])
    out.execute('ALTER TABLE visit ADD COLUMN setting TEXT')
    out.executemany('UPDATE visit SET setting = ? WHERE type = ?', [(v.get('setting'), k) for k, v in encs.items() if k not in held['encounters']])
    out.executemany('UPDATE visit SET in_person = ? WHERE type = ? AND type_concept IS NULL',
                    [(int(bool(v.get('in_person'))), k) for k, v in encs.items() if v.get('in_person') is not None and k not in held['encounters']])
    normalization_check.build_table(out)


def _medications(out):
    """One row per (medication record, drug class) across every medication source; class from the ingredient."""
    from .drug_classes import classify
    rows = []
    for stream, name_f, status_f, evidence in MED_SOURCES:
        for rid, pid, payload, d, av in out.execute('SELECT record_id, patient_id, payload, event_date, available_date FROM record WHERE stream = ?', (stream,)):
            r = json.loads(payload)
            name = r.get(name_f)
            if not name: continue
            status = r.get(status_f) if status_f else None
            for c in classify(name) or [None]:
                rows.append((rid, pid, stream, evidence, name, c, status, d, av))
    out.executemany('INSERT INTO medication VALUES (?,?,?,?,?,?,?,?,?)', rows)
    out.executescript('CREATE INDEX medication_class ON medication(drug_class, patient_id); CREATE INDEX measurement_latest_concept ON measurement_latest(concept);')


PATIENT_STANDARD = (('birth_date', 'birth_date'), ('race', 'race'), ('ethnicity', 'ethnicity'),
                    ('preferred_language', 'preferred_language'), ('interpreter_needed', 'interpreter_needed'),
                    ('marital_status', 'marital_status'), ('zip', 'postal_code'), ('county', 'county_fips'), ('state', 'state'))


def _columns(out, table):
    return {r[1] for r in out.execute(f'PRAGMA table_info({table})')}


def _add(out, table, *cols):
    have = _columns(out, table)
    for col in cols:
        if col.split()[0] not in have: out.execute(f'ALTER TABLE {table} ADD COLUMN {col}')


def _standards(out, people):
    """Standard codes received from the source (v2.0+ releases), beside the existing local values.
    Releases without them leave these columns NULL; nothing here is derived from free text or labels."""
    _add(out, 'patient', *(f'{c} {"INTEGER" if c == "interpreter_needed" else "TEXT"}' for c, _ in PATIENT_STANDARD))
    out.executemany('UPDATE patient SET ' + ', '.join(f'{c} = ?' for c, _ in PATIENT_STANDARD) + ' WHERE patient_id = ?',
                    [(*(p.get(f) for _, f in PATIENT_STANDARD), pid) for pid, p in people.items()])
    _add(out, 'condition', 'icd10_source TEXT')
    out.execute("UPDATE condition SET icd10_source = 'source' WHERE icd10 IS NOT NULL AND icd10 <> ''")
    _add(out, 'measurement', 'loinc TEXT', 'loinc_source TEXT', 'loinc_dictionary TEXT', 'reference_range TEXT', 'abnormal_flag TEXT')
    out.execute("""CREATE TEMP TABLE lab_codes AS SELECT record_id, json_extract(payload,'$.loinc') AS loinc,
                     json_extract(payload,'$.reference_range') AS rr, json_extract(payload,'$.abnormal_flag') AS flag
                     FROM record WHERE stream = 'labs' AND (json_extract(payload,'$.loinc') IS NOT NULL
                       OR json_extract(payload,'$.reference_range') IS NOT NULL OR json_extract(payload,'$.abnormal_flag') IS NOT NULL)""")
    out.execute('CREATE INDEX temp.lab_codes_id ON lab_codes(record_id)')
    out.execute("""UPDATE measurement SET (loinc, reference_range, abnormal_flag) =
                     (SELECT l.loinc, l.rr, l.flag FROM lab_codes l WHERE l.record_id = measurement.record_id)
                   WHERE source_table = 'labs' AND record_id IN (SELECT record_id FROM lab_codes)""")
    out.execute("""UPDATE measurement AS m SET loinc=(
                       SELECT json_extract(r.payload,'$.source_vital_observations.'||m.name||'.loinc')
                       FROM record r WHERE r.record_id=m.record_id AND r.patient_id=m.patient_id)
                   WHERE m.source_table='vitals' AND m.loinc IS NULL""")
    out.execute("UPDATE measurement SET loinc_source = 'source' WHERE loinc IS NOT NULL")
    out.executescript("""
    CREATE TABLE encounter_diagnosis(encounter_id TEXT, patient_id TEXT, rank INTEGER, icd10 TEXT, type TEXT, record_id TEXT,
      source TEXT, event_date TEXT);
    INSERT INTO encounter_diagnosis SELECT encounter_id, patient_id, rank, icd10, type, min(record_id), 'ehr', min(event_date) FROM (
      SELECT json_extract(r.payload,'$.encounter_id') AS encounter_id, r.patient_id, CAST(json_extract(d.value,'$.rank') AS INTEGER) AS rank,
             json_extract(d.value,'$.icd10') AS icd10, json_extract(d.value,'$.type') AS type, r.record_id, r.event_date
      FROM record r, json_each(r.payload, '$.diagnoses') d
      WHERE r.stream = 'encounters' AND json_type(r.payload, '$.diagnoses') = 'array')
    GROUP BY encounter_id, patient_id, rank, icd10, type;
    -- HL7 ADT DG1: every message of the visit (A04/A01/A08/A03), one row per (visit, code, DG1 type); rank = first DG1 position.
    INSERT INTO encounter_diagnosis SELECT encounter_id, patient_id, min(rank), icd10,
      CASE upper(coalesce(dtype, '')) WHEN 'F' THEN 'final' WHEN 'A' THEN 'admitting' WHEN 'W' THEN 'working' ELSE 'unspecified' END AS type,
      min(record_id), 'hl7_adt', min(event_date) FROM (
      SELECT json_extract(r.payload,'$.encounter_id') AS encounter_id, r.patient_id, CAST(d.key AS INTEGER) + 1 AS rank,
             upper(json_extract(d.value,'$.code')) AS icd10, json_extract(d.value,'$.type') AS dtype, json_extract(d.value,'$.system') AS sys,
             r.record_id, r.event_date
      FROM record r, json_each(r.payload, '$.diagnoses') d
      WHERE r.stream = 'adt_messages' AND json_type(r.payload, '$.diagnoses') = 'array'
      UNION ALL
      SELECT json_extract(r.payload,'$.encounter_id'), r.patient_id, 1, upper(json_extract(r.payload,'$.diagnosis.code')),
             json_extract(r.payload,'$.diagnosis.type'), json_extract(r.payload,'$.diagnosis.system'), r.record_id, r.event_date
      FROM record r WHERE r.stream = 'adt' AND json_type(r.payload, '$.diagnosis') = 'object')
    WHERE encounter_id IS NOT NULL AND icd10 IS NOT NULL AND icd10 <> ''
      AND upper(coalesce(sys, 'I10')) IN ('I10', 'ICD10', 'ICD-10', 'ICD10CM', 'ICD-10-CM', 'I10C')
    GROUP BY encounter_id, patient_id, icd10, 5;
    CREATE INDEX encounter_diagnosis_code ON encounter_diagnosis(icd10, patient_id);
    CREATE INDEX encounter_diagnosis_encounter ON encounter_diagnosis(encounter_id);
    CREATE TABLE claim_line(record_id TEXT, claim_id TEXT, patient_id TEXT, line_number INTEGER, service_date TEXT, code_system TEXT,
      cpt TEXT, hcpcs TEXT, local_charge_code TEXT, revenue_code TEXT, units REAL, charge_cents INTEGER, service_organization_id TEXT);
    INSERT INTO claim_line SELECT record_id, json_extract(payload,'$.claim_id'), patient_id, json_extract(payload,'$.line_number'),
      json_extract(payload,'$.service_date'), json_extract(payload,'$.service_code_system'),
      CASE WHEN json_extract(payload,'$.service_code_system') = 'CPT' THEN json_extract(payload,'$.service_code') END,
      CASE WHEN json_extract(payload,'$.service_code_system') = 'HCPCS' THEN json_extract(payload,'$.service_code') END,
      coalesce(json_extract(payload,'$.local_charge_code'),
               CASE WHEN json_extract(payload,'$.service_code_system') NOT IN ('CPT','HCPCS') THEN json_extract(payload,'$.service_code') END),
      json_extract(payload,'$.revenue_code'), json_extract(payload,'$.units'), json_extract(payload,'$.charge_cents'),
      json_extract(payload,'$.service_organization_id')
      FROM record WHERE stream = 'medical_claim_lines';
    CREATE INDEX claim_line_claim ON claim_line(claim_id);
    CREATE INDEX claim_line_cpt ON claim_line(cpt, patient_id);
    CREATE TABLE immunization(record_id TEXT, patient_id TEXT, vaccine TEXT, product TEXT, cvx TEXT, mvx TEXT, status TEXT,
      event_date TEXT, available_date TEXT);
    INSERT INTO immunization SELECT record_id, patient_id, json_extract(payload,'$.vaccine'), json_extract(payload,'$.product'),
      json_extract(payload,'$.cvx_code'), json_extract(payload,'$.mvx_code'), json_extract(payload,'$.administration_status'),
      event_date, available_date FROM record WHERE stream = 'immunizations';
    CREATE INDEX immunization_cvx ON immunization(cvx, patient_id);
    """)
    _add(out, 'visit', 'principal_icd10 TEXT', 'place_of_service TEXT')
    out.execute("""UPDATE visit SET principal_icd10 = (SELECT d.icd10 FROM encounter_diagnosis d WHERE d.encounter_id = visit.encounter_id
                     ORDER BY d.source = 'ehr' DESC, (d.type = 'principal' OR d.type = 'primary') DESC, d.type = 'final' DESC, d.rank LIMIT 1)""")
    out.execute("""CREATE TEMP TABLE pos AS SELECT json_extract(payload,'$.encounter_id') AS encounter_id,
                     max(json_extract(payload,'$.place_of_service')) AS pos FROM record
                     WHERE stream = 'encounters' AND json_extract(payload,'$.place_of_service') IS NOT NULL GROUP BY 1""")
    out.execute('CREATE INDEX temp.pos_enc ON pos(encounter_id)')
    out.execute('UPDATE visit SET place_of_service = (SELECT pos FROM pos WHERE pos.encounter_id = visit.encounter_id)')


def _medication_codes(out):
    _add(out, 'medication', 'rxnorm TEXT', 'rxnorm_source TEXT', 'rxnorm_ingredient TEXT', 'ndc TEXT')
    out.execute("""CREATE TEMP TABLE IF NOT EXISTS med_codes AS SELECT record_id, json_extract(payload,'$.rxcui') AS rxcui,
                     json_extract(payload,'$.ndc') AS ndc FROM record
                     WHERE (json_extract(payload,'$.rxcui') IS NOT NULL OR json_extract(payload,'$.ndc') IS NOT NULL)
                       AND stream IN (""" + ','.join(f"'{s[0]}'" for s in MED_SOURCES) + ')')
    out.execute('CREATE INDEX IF NOT EXISTS temp.med_codes_id ON med_codes(record_id)')
    out.execute("""UPDATE medication SET (rxnorm, ndc) = (SELECT CAST(c.rxcui AS TEXT), CAST(c.ndc AS TEXT) FROM med_codes c
                     WHERE c.record_id = medication.record_id)
                   WHERE rxnorm IS NULL AND record_id IN (SELECT record_id FROM med_codes)""")
    out.execute("UPDATE medication SET rxnorm_source = 'source' WHERE rxnorm IS NOT NULL AND rxnorm_source IS NULL")


def settle_history(history):
    """Effective claim state from its adjudication chain (same pairing as claims_review.settle).
    history: dicts with record_id, status, payer_paid_cents, reverses (original_adjudication_record_id), in event order
    (event_date, then arrival). Each reversal is paired with the payment it names; an unlinked reversal reverses the
    latest unreversed payment before it. final_status = the last unreversed, non-reversal adjudication by event time;
    'reversed' when every adjudication was reversed. Returns (final_status, live_net_paid_cents)."""
    reversed_ids = {x['reverses'] for x in history if x['status'] == 'reversed' and x.get('reverses')}
    for i, x in enumerate(history):
        if x['status'] == 'reversed' and not x.get('reverses'):
            prior = [y for y in history[:i] if y['status'] == 'paid' and y['record_id'] not in reversed_ids]
            if prior: reversed_ids.add(prior[-1]['record_id'])
    live = [x for x in history if x['status'] != 'reversed' and x['record_id'] not in reversed_ids]
    final = live[-1]['status'] if live else ('reversed' if history else None)
    return final, sum((x.get('payer_paid_cents') or 0) for x in live if x['status'] == 'paid')


def _settle_claims(out):
    """claim.final_status follows the adjudication chain, not arrival order: a reversal that arrives after the replacement
    payment no longer makes a repriced, repaid claim look reversed. The arrival-order value stays in received_final_status."""
    _add(out, 'claim', 'received_final_status TEXT', 'live_payer_paid_cents INTEGER')
    out.execute('UPDATE claim SET received_final_status = final_status')
    hist = defaultdict(list)
    for cid, rid, st, paid, orig in out.execute(
            """SELECT json_extract(payload,'$.claim_id'), record_id, json_extract(payload,'$.status'),
                      json_extract(payload,'$.payer_paid_cents'), json_extract(payload,'$.original_adjudication_record_id')
               FROM record WHERE stream = 'medical_claims' AND json_extract(payload,'$.claim_id') IS NOT NULL
               ORDER BY event_date, available_date, json_extract(payload,'$.available_time'), record_id"""):
        hist[cid].append({'record_id': rid, 'status': st, 'payer_paid_cents': paid, 'reverses': orig})
    rows = [(*settle_history(h), cid) for cid, h in hist.items()]
    out.executemany('UPDATE claim SET final_status = ?, live_payer_paid_cents = ? WHERE claim_id = ?', rows)
    return {'claims': len(rows), 'final_status_changed': out.execute(
                'SELECT count(*) FROM claim WHERE final_status IS NOT received_final_status').fetchone()[0],
            'net_paid_differs_from_live_payment': out.execute(
                'SELECT count(*) FROM claim WHERE net_payer_paid_cents IS NOT live_payer_paid_cents').fetchone()[0]}


def _claim_codes(out):
    """Claim-level standard codes from the claim's latest adjudication version (MS-DRG, ICD-10 diagnoses, NPIs, bill type)."""
    cols = (('drg', '$.ms_drg'), ('drg_grouper_version', '$.grouper_version'), ('principal_diagnosis', '$.principal_diagnosis'),
            ('diagnosis_codes', '$.diagnosis_codes'), ('billing_npi', '$.billing_provider_npi'), ('rendering_npi', '$.rendering_provider_npi'),
            ('place_of_service', '$.place_of_service'), ('type_of_bill', '$.type_of_bill'), ('revenue_code', '$.revenue_code'),
            ('service_code_system', '$.service_code_system'), ('service_code', '$.service_code'), ('local_charge_code', '$.local_charge_code'),
            ('admission_date', '$.admission_date'), ('discharge_date', '$.discharge_date'))
    _add(out, 'claim', *(f'{c} TEXT' for c, _ in cols))
    out.execute('UPDATE claim SET (' + ', '.join(c for c, _ in cols) + ') = (SELECT ' +
                ', '.join(f"CAST(json_extract(r.payload,'{p}') AS TEXT)" for _, p in cols) +
                " FROM current_record r WHERE r.stream = 'medical_claims' AND r.business_id = claim.claim_id)")
    # Legacy local codes stayed in service_code before v2.0; keep one local column across releases.
    out.execute("UPDATE claim SET local_charge_code = service_code WHERE local_charge_code IS NULL AND service_code_system = 'synthetic_local'")
    _add(out, 'claim', 'cpt TEXT', 'hcpcs TEXT')
    out.execute("UPDATE claim SET cpt = CASE WHEN service_code_system = 'CPT' THEN service_code END, "
                "hcpcs = CASE WHEN service_code_system = 'HCPCS' THEN service_code END")
    out.execute('CREATE INDEX claim_drg ON claim(drg)')


def _entities(out, path):
    """Clinician and organization reference rows (NPI, NUCC taxonomy, TIN) from the build's received warehouse."""
    out.executescript("""
    CREATE TABLE clinician(clinician_id TEXT PRIMARY KEY, organization_id TEXT, specialty TEXT, npi TEXT, taxonomy_code TEXT);
    CREATE TABLE organization(organization_id TEXT PRIMARY KEY, organization_type TEXT, display_name TEXT, npi TEXT,
      taxonomy_code TEXT, tin TEXT, city TEXT, state TEXT, postal_code TEXT);
    """)
    source = Path(path).parent / 'warehouse.sqlite3'
    try:
        release = json.loads((Path(path) / 'run.json').read_text())['snapshot']['release']
    except (OSError, KeyError, ValueError):
        return 0
    if not source.is_file(): return 0
    db = sqlite3.connect(f'file:{source}?mode=ro', uri=True)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'source_entities'").fetchone(): return 0
        rows = [(k, json.loads(p)) for k, p in db.execute('SELECT kind, payload FROM source_entities WHERE release = ?', (release,))]
    finally:
        db.close()
    out.executemany('INSERT OR REPLACE INTO clinician VALUES (?,?,?,?,?)',
                    [(o.get('clinician_id'), o.get('organization_id'), o.get('specialty'), o.get('npi'), o.get('taxonomy_code'))
                     for k, o in rows if k == 'clinicians'])
    out.executemany('INSERT OR REPLACE INTO organization VALUES (?,?,?,?,?,?,?,?,?)',
                    [(o.get('organization_id'), o.get('organization_type'), o.get('display_name'), o.get('npi'), o.get('taxonomy_code'),
                      o.get('tin'), o.get('city'), o.get('state'), o.get('postal_code')) for k, o in rows if k == 'organizations'])
    return len(rows)


def _standards_summary(out):
    """Code coverage and provenance, stored in meta so every answer can state which codes came from the source."""
    one = lambda sql: out.execute(sql).fetchone()
    s = {}
    n, coded = one("SELECT count(DISTINCT record_id), count(DISTINCT CASE WHEN icd10_source = 'source' THEN record_id END) FROM condition WHERE source_table = 'conditions'")
    s['conditions_with_source_icd10'] = [coded, n]
    n, src, dic, dis = one("""SELECT count(DISTINCT record_id), count(DISTINCT CASE WHEN loinc_source = 'source' THEN record_id END),
        count(DISTINCT CASE WHEN loinc_source = 'dictionary' THEN record_id END),
        count(DISTINCT CASE WHEN loinc_source = 'source' AND loinc_dictionary IS NOT NULL AND loinc_dictionary <> loinc THEN record_id END)
        FROM measurement WHERE source_table = 'labs'""")
    s['labs_loinc'] = {'records': n, 'source': src, 'dictionary_fallback': dic, 'source_disagrees_with_dictionary': dis}
    s['medication_rxnorm'] = {k: v for k, v in out.execute(
        "SELECT coalesce(rxnorm_source, 'none'), count(DISTINCT record_id) FROM medication GROUP BY 1")}
    s['claim_lines_cpt_or_hcpcs'] = list(one("SELECT count(CASE WHEN cpt IS NOT NULL OR hcpcs IS NOT NULL THEN 1 END), count(*) FROM claim_line"))
    s['claims_with_drg'] = one('SELECT count(drg) FROM claim')[0]
    s['clinicians_with_npi'] = list(one('SELECT count(npi), count(*) FROM clinician'))
    s['patients_with_birth_date'] = list(one('SELECT count(birth_date), count(*) FROM patient'))
    return s


def _sql_in(values): return '(' + ','.join(repr(v) for v in values) + ')'


def _appointments(out):
    """One row per appointment_id. scheduled_date = scheduled_date of the latest version carrying one (a reschedule moves it),
    else the date of the latest received slot_start (population-feed bookings carry booked_at + slot_start instead); never the
    booking record's own date. booked_date = earliest 'booked' version date, else the earliest booked_date any version carries (native feeds keep only the
    current version but stamp the booking date on each); lead_time_days is NULL when either date is unknown. Versions delivered
    on the same day (one monthly file) are ordered by version_seq: the source's last-updated stamp (FHIR meta.lastUpdated),
    else the later row; record_id is only the final tie-break."""
    kept, no_show, cancelled = _sql_in(APPOINTMENT_KEPT), _sql_in(APPOINTMENT_NO_SHOW), _sql_in(APPOINTMENT_CANCELLED)
    out.execute(f"""
    INSERT INTO appointment
    SELECT appointment_id, max(patient_id),
      coalesce(max(CASE WHEN rn_sched = 1 THEN scheduled_date END), max(CASE WHEN rn_slot = 1 THEN slot_date END)),
      coalesce(min(CASE WHEN status = 'booked' THEN event_date END), min(booked_payload)),
      max(CASE WHEN rn_last = 1 THEN status END),
      max(status IN {no_show}), max(status IN {cancelled}), max(status = 'rescheduled'), max(status IN {kept}),
      max(organization_id), max(clinician_id), max(purpose), count(*)
    FROM (SELECT *, row_number() OVER (PARTITION BY appointment_id ORDER BY scheduled_date IS NULL, event_date DESC, version_seq DESC, record_id DESC) AS rn_sched,
                 row_number() OVER (PARTITION BY appointment_id ORDER BY slot_date IS NULL, event_date DESC, version_seq DESC, record_id DESC) AS rn_slot
          FROM (SELECT json_extract(payload,'$.appointment_id') AS appointment_id, patient_id, json_extract(payload,'$.status') AS status,
                 substr(json_extract(payload,'$.scheduled_date'), 1, 10) AS scheduled_date,
                 substr(json_extract(payload,'$.slot_start'), 1, 10) AS slot_date,
                 substr(json_extract(payload,'$.booked_date'), 1, 10) AS booked_payload, event_date, organization_id, record_id,
                 json_extract(payload,'$.clinician_id') AS clinician_id, json_extract(payload,'$.purpose') AS purpose,
                 json_extract(payload,'$.version_seq') AS version_seq,
                 row_number() OVER (PARTITION BY json_extract(payload,'$.appointment_id')
                                    ORDER BY available_date DESC, json_extract(payload,'$.available_time') DESC,
                                             json_extract(payload,'$.version_seq') DESC, record_id DESC) AS rn_last
                FROM record WHERE stream = 'appointments' AND json_extract(payload,'$.appointment_id') IS NOT NULL))
    GROUP BY appointment_id""")
    out.execute('ALTER TABLE appointment ADD COLUMN lead_time_days INTEGER')
    out.execute('ALTER TABLE appointment ADD COLUMN outcome TEXT')
    out.execute("""UPDATE appointment SET lead_time_days = CASE WHEN scheduled_date IS NOT NULL AND booked_date IS NOT NULL
                     THEN CAST(julianday(scheduled_date) - julianday(booked_date) AS INTEGER) END,
                   outcome = CASE WHEN kept = 1 THEN 'kept' WHEN ever_no_show = 1 THEN 'no_show' WHEN ever_cancelled = 1 THEN 'cancelled'
                     WHEN final_status = 'rescheduled' THEN 'rescheduled' WHEN final_status IN """ + _sql_in(APPOINTMENT_SCHEDULED) + """ THEN 'scheduled'
                     WHEN final_status IN """ + _sql_in(APPOINTMENT_REVIEW) + """ THEN 'unassigned' ELSE 'unknown' END""")


# Medicare annual wellness visit HCPCS: G0438 initial, G0439 subsequent. (G0402 = IPPE 'Welcome to Medicare', not an AWV.)
AWV_HCPCS = {'G0438': 'initial', 'G0439': 'subsequent'}


def _wellness_visits(out):
    """wellness_visit: one row per wellness_visit_services record; awv = 1 for a Medicare annual wellness visit (HCPCS G0438/G0439,
    or visit_type medicare_annual_wellness when no code was sent). visit.wellness_visit_type / visit.awv mark the encounter."""
    out.execute("""CREATE TABLE wellness_visit(record_id TEXT PRIMARY KEY, patient_id TEXT, encounter_id TEXT, visit_type TEXT,
        hcpcs_code TEXT, awv INTEGER, awv_kind TEXT, status TEXT, coding_status TEXT, event_date TEXT, available_date TEXT,
        organization_id TEXT)""")
    rows = []
    for rid, pid, payload, d, av, org in out.execute("SELECT record_id, patient_id, payload, event_date, available_date, organization_id "
                                                     "FROM record WHERE stream = 'wellness_visit_services'").fetchall():
        r = json.loads(payload)
        code = str(r.get('hcpcs_code') or r.get('hcpcs') or '').strip().upper() or None
        vtype = r.get('visit_type')
        awv = code in AWV_HCPCS or (code is None and bool(re.search(r'annual[ _]wellness', str(vtype or ''), re.I)))
        rows.append((rid, pid, r.get('encounter_id'), vtype, code, int(awv), AWV_HCPCS.get(code) if awv else None, r.get('status'),
                     r.get('coding_status'), d, av, org))
    out.executemany('INSERT INTO wellness_visit VALUES (' + ','.join('?' * 12) + ')', rows)
    out.execute('CREATE INDEX wellness_visit_patient ON wellness_visit(patient_id, event_date)')
    out.execute('ALTER TABLE visit ADD COLUMN wellness_visit_type TEXT')
    out.execute('ALTER TABLE visit ADD COLUMN awv INTEGER')
    out.execute("""UPDATE visit SET (wellness_visit_type, awv) = (SELECT w.visit_type, max(w.awv) FROM wellness_visit w
                     WHERE w.encounter_id = visit.encounter_id) WHERE encounter_id IN (SELECT encounter_id FROM wellness_visit)""")


def _coverage_and_fills(out, as_of):
    """After the population feeds: (1) patients with no coverage record take coverage from their enrollment spans
    (patient.line_of_business, latest member month), coverage_status active when a span covers the as-of date, else inactive;
    patient.coverage_source says which. (2) medication.picked_up = 1 on rows that are picked-up fills (concepts.picked_up_sql)."""
    out.execute('ALTER TABLE patient ADD COLUMN coverage_source TEXT')
    out.execute("UPDATE patient SET coverage_source = 'coverage_record' WHERE coverage_type IS NOT NULL")
    if 'line_of_business' in _columns(out, 'patient'):
        out.execute("""UPDATE patient SET coverage_type = line_of_business, coverage_source = 'enrollment_span',
            coverage_status = CASE WHEN EXISTS (SELECT 1 FROM enrollment_span e WHERE e.patient_id = patient.patient_id
                AND e.coverage_start <= :d AND (e.coverage_end IS NULL OR e.coverage_end >= :d))
              THEN 'active' ELSE 'inactive' END
            WHERE coverage_type IS NULL AND line_of_business IS NOT NULL""", {'d': as_of})
    out.execute('ALTER TABLE medication ADD COLUMN picked_up INTEGER')
    out.execute('UPDATE medication SET picked_up = CASE WHEN ' +
                concepts.picked_up_sql(reversed_column='fill_reversed' in _columns(out, 'medication')) + ' THEN 1 ELSE 0 END')


def _derived(out):
    """Entity tables that resolve each stream's versioning, so queries count things, not records."""
    _appointments(out)
    _wellness_visits(out)
    out.executescript("""
    INSERT INTO claim
    SELECT claim_id, max(patient_id), max(payer), max(service_date), max(benefit_year),
      max(CASE WHEN rn_first = 1 THEN status END), max(CASE WHEN rn_last = 1 THEN status END),
      max(status = 'denied'),
      coalesce(max(CASE WHEN status = 'paid' THEN ord END) > min(CASE WHEN status = 'denied' THEN ord END), 0),
      sum(CASE status WHEN 'paid' THEN coalesce(payer_paid_cents,0) WHEN 'reversed' THEN -abs(coalesce(payer_paid_cents,0)) ELSE 0 END),
      max(billed_cents), max(allowed_cents), min(available_date), max(available_date), max(service_organization_id), count(*)
    FROM (SELECT *, coalesce(available_date,'') || coalesce(available_time,'') || record_id AS ord,
                 row_number() OVER (PARTITION BY claim_id ORDER BY available_date, available_time, record_id) AS rn_first,
                 row_number() OVER (PARTITION BY claim_id ORDER BY available_date DESC, available_time DESC, record_id DESC) AS rn_last
          FROM v_claim_rows)
    GROUP BY claim_id;
    """)
    out.executescript("""
    INSERT INTO social_need SELECT patient_id, 'food', json_extract(payload,'$.food_difficulty_reported'), json_extract(payload,'$.instrument'),
      stream, 'food_difficulty_reported', event_date, record_id FROM record WHERE stream = 'social_screens'
      AND json_extract(payload,'$.food_difficulty_reported') IS NOT NULL;
    INSERT INTO social_need SELECT patient_id, 'transport',
      CASE WHEN json_extract(payload,'$.transport_difficulty_reported') = 1 OR json_extract(payload,'$.transport') = 'unreliable' THEN 1 ELSE 0 END,
      json_extract(payload,'$.instrument'), stream,
      CASE WHEN json_extract(payload,'$.transport_difficulty_reported') IS NOT NULL THEN 'transport_difficulty_reported' ELSE 'transport' END,
      event_date, record_id FROM record WHERE stream = 'social_screens'
      AND (json_extract(payload,'$.transport_difficulty_reported') IS NOT NULL OR json_extract(payload,'$.transport') IS NOT NULL);
    INSERT INTO social_need SELECT patient_id, 'cost_of_care', json_extract(payload,'$.difficulty_paying_for_care_reported'), json_extract(payload,'$.instrument'),
      stream, 'difficulty_paying_for_care_reported', event_date, record_id FROM record WHERE stream = 'social_screens'
      AND json_extract(payload,'$.difficulty_paying_for_care_reported') IS NOT NULL;
    INSERT INTO social_need SELECT patient_id, 'cost_of_care', json_extract(payload,'$.difficulty_paying_medical_bills'), 'financial_screen',
      stream, 'difficulty_paying_medical_bills', event_date, record_id FROM record WHERE stream = 'financial_screens'
      AND json_extract(payload,'$.difficulty_paying_medical_bills') IS NOT NULL;
    CREATE INDEX social_need_patient ON social_need(need, patient_id);
    """)
    for stream, key in VERSIONED_STREAMS.items():
        out.execute(f"""INSERT INTO current_record
            SELECT stream, '{key}', bid, record_id, patient_id, n, first_av, available_date, event_date, payload FROM (
              SELECT r.*, json_extract(r.payload,'$.{key}') AS bid, count(*) OVER w AS n, min(r.available_date) OVER w AS first_av,
                     row_number() OVER (PARTITION BY json_extract(r.payload,'$.{key}')
                                        ORDER BY r.available_date DESC, json_extract(r.payload,'$.available_time') DESC, r.record_id DESC) AS rn
              FROM record r WHERE r.stream = '{stream}' AND json_extract(r.payload,'$.{key}') IS NOT NULL
              WINDOW w AS (PARTITION BY json_extract(r.payload,'$.{key}'))) WHERE rn = 1""")
    out.execute('CREATE INDEX current_record_patient ON current_record(stream, patient_id)')
    _medications(out)
    _revenue_cycle(out)
    out.execute("""INSERT INTO measurement_latest
        SELECT patient_id, concept, event_date, value_canonical, unit_canonical, n, mn, record_id FROM (
          SELECT m.*, count(*) OVER d AS n, min(m.value_canonical) OVER d AS mn,
                 row_number() OVER (PARTITION BY m.patient_id, m.concept ORDER BY m.event_date DESC, m.available_date DESC, m.record_id DESC) AS rn
          FROM measurement m WHERE m.concept IS NOT NULL AND m.value_canonical IS NOT NULL AND m.event_date IS NOT NULL
          WINDOW d AS (PARTITION BY m.patient_id, m.concept, m.event_date)) WHERE rn = 1""")
    for col in ('start_time TEXT', 'end_time TEXT'):
        out.execute(f'ALTER TABLE visit ADD COLUMN {col}')
    out.execute("""CREATE TEMP TABLE visit_times AS SELECT json_extract(payload,'$.encounter_id') AS encounter_id,
                     min(coalesce(json_extract(payload,'$.start_time'), json_extract(payload,'$.event_time'))) AS st,
                     max(json_extract(payload,'$.end_time')) AS et FROM record WHERE stream = 'encounters' GROUP BY 1""")
    out.execute('CREATE INDEX temp.visit_times_enc ON visit_times(encounter_id)')
    out.execute('UPDATE visit SET start_time = (SELECT st FROM visit_times t WHERE t.encounter_id = visit.encounter_id), '
                'end_time = (SELECT et FROM visit_times t WHERE t.encounter_id = visit.encounter_id)')
    out.execute('ALTER TABLE measurement ADD COLUMN event_time TEXT')
    out.execute("""UPDATE measurement SET event_time = (SELECT coalesce(json_extract(r.payload,'$.collected_time'), json_extract(r.payload,'$.event_time'))
                     FROM record r WHERE r.record_id = measurement.record_id)""")
    out.execute("ALTER TABLE visit ADD COLUMN in_person INTEGER")
    out.execute("ALTER TABLE visit ADD COLUMN is_practice INTEGER")
    out.execute("ALTER TABLE visit ADD COLUMN first_available_date TEXT")
    out.execute("""UPDATE visit SET in_person = CASE WHEN type_concept = 'telehealth_contact' OR lower(type) IN ('telephone','virtual','video','phone')
                     THEN 0 ELSE 1 END, is_practice = (organization_id LIKE '%PRACTICE%')""")
    out.execute("""CREATE TEMP TABLE first_arrival AS SELECT encounter_id, min(available_date) AS first_av FROM encounter
                     WHERE source_table = 'encounters' AND encounter_id IS NOT NULL GROUP BY 1""")
    out.execute('CREATE INDEX temp.first_arrival_enc ON first_arrival(encounter_id)')
    out.execute('UPDATE visit SET first_available_date = (SELECT first_av FROM first_arrival f WHERE f.encounter_id = visit.encounter_id)')
    out.execute("ALTER TABLE patient ADD COLUMN age_latest INTEGER")
    out.execute("""UPDATE patient SET age_latest = coalesce((SELECT CAST(json_extract(r.payload,'$.age_reported') AS INTEGER) FROM record r
                     WHERE r.stream = 'demographic_updates' AND r.patient_id = patient.patient_id
                       AND json_extract(r.payload,'$.age_reported') IS NOT NULL
                     ORDER BY r.event_date DESC, r.available_date DESC LIMIT 1), age_reported)""")
    # LOS in one clock: admit_date is the local encounter date while discharge_time_utc is UTC, so midnights are counted between
    # the UTC dates of the admit and discharge timestamps (los_days) and elapsed time between the timestamps (los_days_elapsed).
    # Without both timestamps: local admit and local (ADT) discharge dates when the discharge date is local, else NULL.
    out.execute("ALTER TABLE stay ADD COLUMN los_days INTEGER")
    out.execute("ALTER TABLE stay ADD COLUMN los_days_elapsed REAL")
    out.execute("""UPDATE stay SET
        los_days = CASE WHEN admit_time_utc IS NOT NULL AND discharge_time_utc IS NOT NULL
                          THEN CAST(julianday(substr(discharge_time_utc,1,10)) - julianday(substr(admit_time_utc,1,10)) AS INTEGER)
                        WHEN discharge_date_source = 'adt' THEN CAST(julianday(discharge_date) - julianday(admit_date) AS INTEGER) END,
        los_days_elapsed = CASE WHEN admit_time_utc IS NOT NULL AND discharge_time_utc IS NOT NULL
                          THEN round(julianday(discharge_time_utc) - julianday(admit_time_utc), 4) END
        WHERE discharge_date IS NOT NULL""")
    out.executescript("CREATE INDEX appointment_patient ON appointment(patient_id); CREATE INDEX claim_patient ON claim(patient_id);")
    _normalize(out)  # last: fills columns added above (visit.in_person, measurement concept)
    # The dictionary maps the 'glomerular filtration rate' name to an eGFR LOINC; that code is wrong for unnormalised GFR rows.
    out.execute("UPDATE measurement SET loinc = NULL, loinc_source = NULL WHERE concept = ? AND loinc_source = 'dictionary'", (GFR_UNNORMALIZED,))


DEATH_SOURCES = ('cclf8', 'payer', 'epic', 'athena', 'ecw', 'fhir', 'demographic_update')  # preference order


def _death_source(stream, p):
    if stream == 'demographic_updates': return 'demographic_update'
    text = str(p.get('source') or '').lower()
    if 'cclf' in text or 'alr' in text.split() or 'bene_death_dt' in text: return 'cclf8'
    vendor = str(p.get('source_system') or '').split(':')[0].lower()
    return vendor if vendor in ('epic', 'athena', 'ecw', 'fhir') else 'payer'


def _deaths(out):
    """death: one row per patient with a reported death; each source's date in its own column, CCLF8 preferred."""
    cols = ', '.join(f'{s}_death_date TEXT' for s in DEATH_SOURCES)
    out.execute(f"""CREATE TABLE death(patient_id TEXT PRIMARY KEY, death_date TEXT, death_source TEXT, {cols},
        enrollment_death_term_date TEXT, sources TEXT, sources_disagree INTEGER, first_reported_date TEXT, record_ids TEXT)""")
    found = defaultdict(lambda: {'dates': {}, 'rids': [], 'first': None, 'term': None})
    for rid, pid, stream, payload, av in out.execute(
            "SELECT record_id, patient_id, stream, payload, available_date FROM record WHERE stream IN ('death_records', 'demographic_updates') "
            "AND patient_id IS NOT NULL AND json_extract(payload, '$.date_of_death') IS NOT NULL").fetchall():
        p = json.loads(payload)
        d = str(p.get('date_of_death') or '')[:10]
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', d): continue
        f = found[pid]; src = _death_source(stream, p)
        prev = f['dates'].get(src)
        if prev is None or (av or '') >= prev[1]: f['dates'][src] = (d, av or '')  # latest delivered value per source
        f['rids'].append(rid)
        if av and (f['first'] is None or av < f['first']): f['first'] = av
    for pid, payload in out.execute("SELECT patient_id, payload FROM record WHERE stream = 'enrollment_spans' AND patient_id IS NOT NULL "
                                    "AND json_extract(payload, '$.termination_reason') = 'death'").fetchall():
        end = str(json.loads(payload).get('coverage_end') or '')[:10]
        if pid in found and end and (found[pid]['term'] is None or end < found[pid]['term']): found[pid]['term'] = end
    rows = []
    for pid, f in found.items():
        best = next(s for s in DEATH_SOURCES if s in f['dates'])
        dates = {s: v[0] for s, v in f['dates'].items()}
        rows.append((pid, dates[best], best, *(dates.get(s) for s in DEATH_SOURCES), f['term'],
                     ','.join(s for s in DEATH_SOURCES if s in dates), int(len(set(dates.values())) > 1), f['first'],
                     json.dumps(sorted(f['rids']))))
    out.executemany(f'INSERT INTO death VALUES ({",".join("?" * (len(DEATH_SOURCES) + 8))})', rows)
    return len(rows)


def _drug_class_vocabulary(out):
    from .drug_classes import CLASSES, GROUPS
    out.execute('CREATE TABLE drug_class_vocabulary(drug_class TEXT, class_group TEXT)')
    rows = [(c, g) for g, members in GROUPS.items() for c in members]
    rows += [(c, None) for c in CLASSES if not any(c in m for m in GROUPS.values())]
    out.executemany('INSERT INTO drug_class_vocabulary VALUES (?,?)', sorted(rows, key=lambda r: (r[0], r[1] or '')))


def _local_discharges(rows):
    """Encounter records with end_time replaced by the ADT discharge date of the same encounter (the UTC end timestamp can
    fall on the next calendar day), for stay construction. Returns (rows, {discharge date: (source, UTC end time)})."""
    adt = {}
    for r in rows:
        if not r.get('encounter_id') or not r.get('event_date'): continue
        if (r.get('source_table') == 'adt' and r.get('event') == 'discharge') or \
           (r.get('source_table') == 'adt_messages' and r.get('trigger_event') == 'A03'):
            adt[r['encounter_id']] = r['event_date'][:10]
    out, utc = [], {}
    for r in rows:
        if r.get('source_table') == 'encounters' and r.get('end_time'):
            local = adt.get(r.get('encounter_id'))
            day = local or str(r['end_time'])[:10]
            prior = utc.get(day)
            if not prior or (prior[0] != 'adt' and local) or (prior[0] == ('adt' if local else 'encounter_end_time_utc') and str(r['end_time']) > prior[1]):
                utc[day] = ('adt' if local else 'encounter_end_time_utc', str(r['end_time']))
            if local: r = {**r, 'end_time': local + 'T12:00:00'}
        out.append(r)
    return out, utc


def _fhir_evidence_links(rows):
    """Resolve explicit relative FHIR references within the current patient and source."""
    if not any(row.get('source_fhir_links') for row in rows):
        return {}
    targets = defaultdict(set)
    for row in rows:
        system = row.get('source_system') or ''
        if not system.startswith('fhir:'):
            continue
        reference = row.get('source_fhir_reference') or row.get('source_observation_id') or row.get('source_document_id')
        if not reference:
            field, kind = {'encounters': ('encounter_id', 'Encounter'),
                           'medication_orders': ('prescription_id', 'MedicationRequest')}.get(row['source_table'], (None, None))
            key = row.get(field) or ''
            if key.startswith(system + ':'):
                reference = kind + '/' + key[len(system) + 1:]
        if reference:
            targets[system, reference].add(row['record_id'])
        for value in (row.get('source_vital_observations') or {}).values():
            if value.get('id'):
                targets[system, value['id']].add(row['record_id'])

    link_fields = {'basedOn': 'based_on_record_ids', 'result': 'result_record_ids',
                   'imagingStudy': 'imaging_study_record_ids', 'specimen': 'specimen_record_ids',
                   'request': 'request_record_ids', 'partOf': 'part_of_record_ids',
                   'encounter': 'encounter_record_ids', 'context': 'context_record_ids'}
    resolved = {}
    for row in rows:
        if not row.get('source_fhir_links'):
            continue
        fields = {}
        for field, references in row['source_fhir_links'].items():
            if field not in link_fields:
                continue
            matches = [targets.get((row.get('source_system'), ref), set()) for ref in references]
            ids = list(dict.fromkeys(next(iter(match)) for match in matches if len(match) == 1))
            if ids:
                fields[link_fields[field]] = ids
        if fields:
            resolved[row['record_id']] = fields
    return resolved


def build(path):
    path = Path(path)
    started = time.perf_counter()
    profile = source_profile.load(path)
    resolved = {c: concepts.resolve(c, profile) for c in (*concepts.CONDITIONS, *concepts.MEASUREMENTS, *concepts.ENCOUNTERS)}
    cond_labels = defaultdict(set)   # (stream, field, value) -> concepts
    meas_names = defaultdict(set)
    enc_values = defaultdict(set)
    wide = defaultdict(set)          # vitals column -> concepts
    for c, r in resolved.items():
        for b in r['bindings']:
            if 'values' in b and r['kind'] == 'condition':
                for v in b['values']: cond_labels[(b['stream'], b['field'], v)].add(c)
            elif 'values' in b:
                if c == 'hospital_stay': continue  # union selector, not another physical encounter (Mike 2026-10-25)
                for v in b['values']: enc_values[(b['stream'], b['field'], v)].add(c)
            elif 'names' in b:
                for v in b['names']: meas_names[(b['stream'], v)].add(c)
            else:
                wide[b['value_field']].add(c)
    stay_type = re.compile(aggregate.STAY_TYPES, re.I)
    target = path / 'semantic.sqlite3'
    tmp = path / 'semantic.sqlite3.tmp'
    if tmp.exists(): raise ValueError('Retained semantic build exists; inspect/recover it before starting another')
    out = sqlite3.connect(tmp)
    out.executescript(DDL)
    src = sqlite3.connect(f'file:{path / "stack.sqlite3"}?mode=ro', uri=True)
    try:
        people = {pid: json.loads(p) for pid, p in src.execute('SELECT id, payload FROM patients')}
        current, per_patient = None, []

        def flush(pid, rows):
            if pid is None: return
            emit(pid, rows)

        cp = defaultdict(lambda: [0, None, None])
        def note(concept, kind, pid, d):
            e = cp[(concept, kind, pid)]; e[0] += 1
            if d: e[1] = min(e[1] or d, d); e[2] = max(e[2] or d, d)

        def emit(pid, rows):
            fhir_links = _fhir_evidence_links(rows)
            for r in rows:
                st = r.get('source_table')
                rid = r.get('record_id')
                if rid in fhir_links:
                    r = {**r, **fhir_links[rid]}
                d = _date(r)
                for k, v in r.items():
                    if k.endswith('_record_id') and isinstance(v, str):
                        out.execute('INSERT INTO link VALUES (?,?,?,?)', (rid, st, k, v))
                    elif k.endswith('_record_ids') and isinstance(v, list):
                        out.executemany('INSERT INTO link VALUES (?,?,?,?)', [(rid, st, k, x) for x in v if isinstance(x, str)])
                out.execute('INSERT OR IGNORE INTO record VALUES (?,?,?,?,?,?,?,?)',
                            (rid, pid, st, d, (r.get('recorded_date') or '')[:10] or None, (r.get('available_date') or '')[:10] or None,
                             r.get('organization_id'), json.dumps(r)))
                if st in concepts.CONDITION_STREAMS:
                    spec = concepts.CONDITION_STREAMS[st]
                    found = set()
                    code = r.get(spec['code'])
                    if code: found |= cond_labels.get((st, spec['code'], code), set())
                    label = None
                    for f in spec['labels']:
                        if r.get(f): label = label or r.get(f); found |= cond_labels.get((st, f, r.get(f)), set())
                    for c in sorted(found) or [None]:
                        out.execute('INSERT INTO condition VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                                    (rid, pid, st, c, label, r.get('icd10'), r.get('snomed'), r.get('onset'), d,
                                     (r.get('recorded_date') or '')[:10] or None, (r.get('available_date') or '')[:10] or None, r.get('organization_id')))
                        if c: note(c, 'condition', pid, d)
                if st in concepts.MEASUREMENT_STREAMS:
                    spec = concepts.MEASUREMENT_STREAMS[st]
                    md = _result_date(r) if st == 'labs' else d
                    name = r.get(spec['name']) or next((r.get(f) for f in spec['alt_names'] if r.get(f)), None)
                    series = []
                    if name is not None:
                        series.append((name, r.get(spec['value']), r.get(spec['unit']), meas_names.get((st, name), set())))
                    if st == 'vitals':
                        for col, cs in wide.items():
                            if r.get(col) is not None:
                                series.append((col, r.get(col), concepts.MEASUREMENTS[next(iter(cs))]['unit'], cs))
                    for name, value, unit, cs in series:
                        value = value if type(value) in (int, float) else None
                        if 'egfr' in cs and unit not in (None, '') and unit not in concepts.MEASUREMENTS['egfr']['units']:
                            cs = (cs - {'egfr'}) | {GFR_UNNORMALIZED}  # mL/min GFR / clearance: not a BSA-normalised eGFR
                        for c in sorted(cs) or [None]:
                            canon, cunit = None, None
                            if c == GFR_UNNORMALIZED:
                                note(c, 'measurement', pid, md)
                            elif c:
                                factor = concepts.MEASUREMENTS[c]['units'].get(unit)
                                cunit = concepts.MEASUREMENTS[c]['unit']
                                canon = value * factor if value is not None and factor is not None else None
                                note(c, 'measurement', pid, md)
                            out.execute('INSERT INTO measurement VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                        (rid, pid, st, c, name, value, unit, canon, cunit, r.get('result_status'), md,
                                         (r.get('recorded_date') or '')[:10] or None, (r.get('available_date') or '')[:10] or None, r.get('organization_id')))
                if st in QUESTIONNAIRE_STREAMS:
                    c = _questionnaire_concept(r.get('instrument'))
                    total = r.get('total') if r.get('total') is not None else r.get('score')
                    total = total if type(total) in (int, float) else None
                    if c or r.get('instrument'):
                        out.execute('INSERT INTO measurement VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                    (rid, pid, st, c, r.get('instrument'), total, 'points', total if c else None, 'points' if c else None,
                                     r.get('result_status') or r.get('status') or 'final', d, (r.get('recorded_date') or '')[:10] or None,
                                     (r.get('available_date') or '')[:10] or None, r.get('organization_id')))
                        if c: note(c, 'measurement', pid, d)
                if st in ('encounters', 'adt'):
                    field = 'type' if st == 'encounters' else 'event'
                    cs = set()
                    for f in ('type', 'event', 'patient_class'):
                        if r.get(f) is not None: cs |= enc_values.get((st, f, r.get(f)), set())
                    for c in sorted(cs) or [None]:
                        out.execute('INSERT INTO encounter VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                    (rid, pid, st, r.get('encounter_id'), r.get(field), c, r.get('status'), d,
                                     (r.get('end_time') or '')[:10] or None, (r.get('available_date') or '')[:10] or None,
                                     r.get('organization_id'), r.get('attending_clinician_id'), r.get('disposition')))
                        if c: note(c, 'encounter', pid, d)
            stay_rows, utc_end = _local_discharges(rows)
            utc_start = {}  # local admit day -> earliest UTC start timestamp of a stay encounter that day (same clock as discharge_time_utc)
            for r in rows:
                if r.get('source_table') != 'encounters' or not stay_type.match(str(r.get('type') or '').strip()): continue
                day, t = (r.get('event_date') or '')[:10], r.get('start_time') or r.get('event_time')
                if day and t and (day not in utc_start or str(t) < utc_start[day]): utc_start[day] = str(t)
            for s in aggregate._stays(stay_rows, {'start': '', 'end': ''}, '9999-12-31'):
                known = s['discharge_known']; src = utc_end.get(s['discharge']) if known else None
                out.execute('INSERT INTO stay VALUES (?,?,?,?,?,?,?,?,?,?,?)', (pid, s['admit'], s['discharge'] if known else None,
                                                                          s['type'], s['organization'], int(s['readmitted']),
                                                                          s['days_to_readmission'], int(known),
                                                                          (src[0] if src else 'encounter_end_time_utc') if known else None,
                                                                          src[1] if src else None, utc_start.get(s['admit'])))
            # Patient attributes (same rules as aggregate).
            person = people.get(pid, {})
            pcp = [r for r in rows if r.get('source_table') == 'care_team_relationships' and r.get('role') in aggregate.PCP_ROLES
                   and r.get('status') in (None, 'assigned')]
            pcp = max(pcp, key=lambda r: (r.get('effective_start') or r.get('event_date') or '')) if pcp else {}
            cov = [r for r in rows if r.get('source_table') == 'coverage']
            cov = max(cov, key=lambda r: r.get('event_date') or '') if cov else {}
            out.execute('INSERT OR REPLACE INTO patient VALUES (?,?,?,?,?,?,?)',
                        (pid, person.get('age_reported'), person.get('sex_reported'), cov.get('coverage_type'), cov.get('status'),
                         pcp.get('clinician_id'), pcp.get('organization_id')))

        for pid, payload in src.execute('SELECT patient, payload FROM records ORDER BY patient'):
            if pid != current:
                flush(current, per_patient); current, per_patient = pid, []
            per_patient.append(json.loads(payload))
        flush(current, per_patient)
        for pid, person in people.items():  # roster patients without records
            out.execute('INSERT OR IGNORE INTO patient(patient_id, age_reported, sex_reported) VALUES (?,?,?)',
                        (pid, person.get('age_reported'), person.get('sex_reported')))
        out.execute("""INSERT INTO visit SELECT encounter_id, patient_id, type, type_concept, status, event_date, end_date, available_date,
            organization_id, attending_clinician_id, disposition, n FROM (
              SELECT e.*, count(*) OVER (PARTITION BY coalesce(e.encounter_id, e.record_id)) AS n,
                     row_number() OVER (PARTITION BY coalesce(e.encounter_id, e.record_id)
                                        ORDER BY (e.status = 'completed') DESC, e.available_date DESC, e.record_id DESC) AS rn
              FROM encounter e WHERE e.source_table = 'encounters') WHERE rn = 1""")
        out.executemany('INSERT INTO concept_patient VALUES (?,?,?,?,?,?)',
                        [(c, k, pid, n, f, l) for (c, k, pid), (n, f, l) in cp.items()])
        out.executescript(INDEXES)
        out.execute("CREATE INDEX record_patient_stream ON record(patient_id, stream)")
        meta = json.loads((path / 'run.json').read_text())
        warehouse = path.parent / 'warehouse.sqlite3'
        from . import adjudication_history, fill_events
        history = adjudication_history.has_history(warehouse)
        retired = (_retired_source_records(out, warehouse, meta['snapshot']['release'])
                   if history and meta.get('schema') == 'agere-native-stack/1' else None)
        _standards(out, people)  # source standard codes first: the dictionary in _normalize only fills their gaps
        _derived(out)  # after indexes: derived entities read the record table by stream and patient
        _deaths(out)
        settlement = _settle_claims(out)
        _drug_class_vocabulary(out)
        _claim_codes(out)
        _entities(out, path)
        feeds = population_feeds.build(out, people, meta['snapshot']['as_of'], path)  # after claims/entities: reads claim NPIs, organization
        _coverage_and_fills(out, meta['snapshot']['as_of'])  # after feeds: enrollment spans, fill reversals
        from . import population_events
        feeds['population_events'] = population_events.build(out)  # last: payer evidence folded into the entity tables
        feeds['diagnosis_any'] = {'rows': build_diagnosis_any(out)}  # after every diagnosis source (condition, claims, encounters, problem list)
        feeds['concept_patient_conditions'] = {'rows': build_concept_patient_conditions(out)}  # the same evidence by library concept
        # Build log steps 8, 9, 11: adjudication history (every version, with CARC), record corrections across streams and
        # canonical picked-up fills. History needs the build's received warehouse, which keeps superseded versions.
        if history:
            feeds['adjudication_history'] = adjudication_history.build(out, warehouse)
            feeds['record_correction'] = adjudication_history.build_corrections(out, warehouse)
            if meta.get('schema') == 'agere-native-stack/1':
                # Native staging retires superseded versions from the record store, so payer_claim's first status and
                # version count come from the history (other builds keep their established values).
                feeds['payer_claim_history'] = adjudication_history.reconcile_payer_claim(out)
                feeds['retired_source_records'] = retired
        feeds['fill_events'] = fill_events.build(out)
        from . import visit_groups  # governed hospital-visit table (wave 2): one row per ED / observation / inpatient visit
        feeds['visit_groups'] = visit_groups.build(out, meta['snapshot']['as_of'])
        out.executemany('INSERT INTO meta VALUES (?,?)', [('version', VERSION), ('source_digest', meta['source_digest']),
                                                          ('as_of', meta['snapshot']['as_of']),
                                                          ('standards', json.dumps(_standards_summary(out))),
                                                          ('claim_settlement', json.dumps(settlement)),
                                                          ('population_feeds', json.dumps(feeds))])
        out.commit()
    finally:
        src.close(); out.close()
    return finish_materialization(path, tmp, started=started)


def _retired_source_records(out, warehouse, release):
    """Retain native source versions for exact history reads, apart from current facts."""
    out.execute('''CREATE TABLE retired_source_record(record_id TEXT PRIMARY KEY, patient_id TEXT NOT NULL,
        stream TEXT NOT NULL, event_date TEXT, available_date TEXT, payload TEXT NOT NULL)''')
    with closing(sqlite3.connect(Path(warehouse).resolve().as_uri() + '?mode=ro', uri=True)) as src:
        rows = src.execute('''SELECT r.id,r.patient,r.stream,r.event,r.arrival,r.payload
            FROM records r JOIN records newer ON newer.release=r.release AND newer.supersedes=r.id
             AND newer.patient=r.patient AND newer.stream=r.stream
            WHERE r.release=? AND r.identity='matched' AND newer.identity='matched' ''', (release,))
        out.executemany('''INSERT OR IGNORE INTO retired_source_record
            SELECT :id,:person,:stream,:event,:arrival,:payload
            WHERE EXISTS (SELECT 1 FROM patient WHERE patient_id=:person)
            AND NOT EXISTS (SELECT 1 FROM record WHERE record_id=:id)''',
            (dict(zip(('id','person','stream','event','arrival','payload'),row)) for row in rows))
    out.execute('CREATE INDEX retired_source_record_patient ON retired_source_record(patient_id,stream,available_date)')
    return out.execute('SELECT count(*) FROM retired_source_record').fetchone()[0]


def postprocessing_policy():
    """Bind materialized enrichments to their code, admission and explicit model policy."""
    from . import clinical_ner, note_facts
    files = [Path(note_facts.__file__), Path(clinical_ner.__file__), Path(therapy_barriers.__file__),
             clinical_ner.ADMISSION, Path(note_facts.__file__).with_name('note_facts_admission.json')]
    model_manifests = [p / 'agere-model.json' for p in clinical_ner.MODELS.values()] if clinical_ner.enabled() else []
    return {'schema': 'semantic-postprocessing-policy/1', 'note_ner': clinical_ner.enabled(),
            'therapy_barriers': therapy_barriers.enabled(), 'therapy_barriers_llm': therapy_barriers.llm_enabled(),
            'code_and_admission': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None for p in files},
            'ner_model_manifests': {p.parent.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None for p in model_manifests}}


def policy_identity(policy=None):
    return hashlib.sha256(json.dumps(postprocessing_policy() if policy is None else policy, sort_keys=True).encode()).hexdigest()


def finish_materialization(path, temporary=None, *, started=None, verify_integrity=False):
    """Finish a received-source core atomically, including an explicitly retained interrupted build.

    No incomplete target is exposed. The core must match this source, schema and
    cutoff; recovery may additionally check SQLite integrity before enrichment.
    """
    path = Path(path); tmp = Path(temporary) if temporary is not None else path / 'semantic.sqlite3.tmp'
    if tmp.resolve() == (path / 'semantic.sqlite3').resolve(): raise ValueError('A separate temporary materialization is required')
    if tmp.parent.resolve() != path.resolve(): raise ValueError('Temporary materialization must belong to this workspace')
    started = time.perf_counter() if started is None else started
    target = path / 'semantic.sqlite3'
    meta = json.loads((path / 'run.json').read_text())
    with sqlite3.connect(tmp.resolve().as_uri() + '?mode=ro', uri=True) as check:
        core = dict(check.execute('SELECT key,value FROM meta'))
        if (core.get('version') != VERSION or core.get('source_digest') != meta['source_digest'] or
                core.get('as_of') != meta['snapshot']['as_of']):
            raise ValueError('Retained semantic core source/schema/cutoff mismatch')
        if meta.get('patients') is not None and check.execute('SELECT COUNT(*) FROM patient').fetchone()[0] != meta['patients']:
            raise ValueError('Retained semantic core roster mismatch')
        if verify_integrity and check.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('Retained semantic core failed integrity check')
    policy = postprocessing_policy()
    from . import note_facts
    note_facts.build(tmp)  # facts found only in free text, read from and written into the new build
    if therapy_barriers.enabled():  # AGERE_THERAPY_BARRIERS (default on); the typed tier only with AGERE_THERAPY_BARRIERS_LLM=on
        try:
            therapy_barriers.build(tmp, llm=therapy_barriers.llm_enabled())
        except Exception as e:  # the reader is a post-step: a failure is recorded in meta, never a failed semantic build
            import warnings
            warnings.warn(f'therapy_barriers post-step failed: {type(e).__name__}: {e}')
            err = sqlite3.connect(tmp)
            try:
                with err:
                    err.execute("DELETE FROM meta WHERE key = 'therapy_barrier_error'")
                    err.execute('INSERT INTO meta VALUES (?,?)', ('therapy_barrier_error', f'{type(e).__name__}: {str(e)[:500]}'))
            finally:
                err.close()
    with sqlite3.connect(tmp) as completed:
        completed.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)', [
            ('postprocessing_policy', json.dumps(policy, sort_keys=True)),
            ('postprocessing_identity', policy_identity(policy))])
    tmp.replace(target)
    from . import record_store; record_store.build(path)  # stream-clustered record copy for population scans (record_store.py)
    duck = None
    if os.environ.get('AGERE_SEMANTIC_DUCKDB', 'on') != 'off':  # semantic.duckdb beside it (duckdb_engine.build never raises)
        from . import duckdb_engine; duck = duckdb_engine.build(target)
    return {'path': str(target), 'elapsed_seconds': round(time.perf_counter() - started, 1), 'duckdb': duck}


class MaterializationRequired(ValueError):
    """An analytical caller needs a separately prepared, compatible snapshot."""


def ensure(path, *, allow_materialization=False):
    """Reuse a compatible snapshot; analytical reads never build or copy one.

    Build tooling can explicitly opt in. A missing pinned runtime policy must
    not turn a question or a validation read into a multi-GB database backup.
    """
    path = Path(path)
    target = path / 'semantic.sqlite3'
    meta = json.loads((path / 'run.json').read_text())
    if target.exists():
        db = sqlite3.connect(f'file:{target}?mode=ro', uri=True)
        try:
            row = dict(db.execute('SELECT key, value FROM meta').fetchall())
        finally:
            db.close()
        if (row.get('version') == VERSION and row.get('source_digest') == meta['source_digest']
                and bool(row.get('source_digest')) and bool(row.get('as_of'))
                and row['as_of'] == meta.get('snapshot', {}).get('as_of')):
            if row.get('postprocessing_identity') == policy_identity(): return target
            if not allow_materialization:
                raise MaterializationRequired(
                    'Semantic enrichment policy differs from the pinned materialization. '
                    'Restore the application runtime profile; explicit materialization '
                    'and verification are required before querying. No database copied.')
            # A model/admission choice changed, not the received structured source.
            # Reuse its complete core and refresh enrichments in a separate atomic file.
            tmp = path / 'semantic.sqlite3.tmp'
            if tmp.exists(): raise ValueError('Retained semantic build exists; inspect/recover it before starting another')
            if target.stat().st_size > 100_000_000:
                from ..local_release import require_storage
                require_storage(tmp, largest_file=target.stat().st_size)
            with sqlite3.connect(target.resolve().as_uri() + '?mode=ro', uri=True) as source, sqlite3.connect(tmp) as copy:
                source.backup(copy)
            finish_materialization(path, tmp)
            return target
    if not allow_materialization:
        raise MaterializationRequired(
            'Compatible semantic materialization is unavailable. Prepare and verify '
            'the snapshot explicitly before querying. No database built or copied.')
    build(path)
    return target


def describe(path):
    """Schema + vocabulary for planners: table columns, meanings, concept ids."""
    target = ensure(path)
    db = sqlite3.connect(f'file:{target}?mode=ro', uri=True)
    try:
        tables = {}
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name <> 'meta'"):
            cols = [r[1] for r in db.execute(f'PRAGMA table_info({name})')]
            tables[name] = {'columns': cols, 'meaning': SCHEMA_DOC.get(name, '')}
        streams = [r[0] for r in db.execute('SELECT DISTINCT stream FROM record ORDER BY stream')]
    finally:
        db.close()
    return {'tables': tables, 'record_streams': streams, 'concepts': concepts.catalog()}
