"""Compact, source-backed declarations for the first turn of an unanticipated clinical question."""
import re


def identity_bindings(question, db):
    """Look up source-owned identifiers in the relation the user asked about."""
    from . import population_query
    bound = {}
    clinician = population_query.named_panel_clinician(question, db)
    if clinician:
        n = db.execute('SELECT count(DISTINCT patient_id) FROM patient WHERE pcp_clinician_id=?',(clinician,)).fetchone()[0]
        bound['clinician'] = (f'The named PCP {clinician} is observed in patient.pcp_clinician_id for {n} people '
                              'before payer, date or clinical restrictions. Join the requested panel on this clinician column.')
    if re.search(r'\battribut\w*|\benroll\w*|\bmember.month',question,re.I):
        from . import aco
        if 'payer_id' in {c[1] for c in db.execute('PRAGMA table_info(member_month)')}:
            members = aco.observed_payers(question,db)
            if len(members)==1:
                bound['attribution_payer'] = (f'The member_month attribution roster contains payer_id={members[0]!r}. '
                    'Bind this payer on the time window in the question. The observed roster is independent of contract or claim metadata.')
    payer = named_claim_payer(question, db)
    if payer:
        bound['claim_payer'] = (f'The medical-claim source contains payer_claim.payer_id={payer!r}. '
                                'Use that identifier for the named claim payer. Effective membership and risk-contract eligibility are separate findings.')
    return bound


def named_claim_payer(question, db):
    if not re.search(r'\bclaims?\b',question,re.I):
        return None
    columns = {item[1] for item in db.execute('PRAGMA table_info(payer_claim)')}
    if 'payer_id' not in columns:
        return None
    values = [row[0] for row in db.execute('SELECT DISTINCT payer_id FROM payer_claim WHERE payer_id IS NOT NULL LIMIT 257')]
    if len(values)>256:
        return None
    matched = []
    for value in values:
        short = str(value).rsplit('-',1)[-1]
        keys = [str(value)] + ([short] if len(short)>=3 else [])
        if any(re.search(r'(?<![\w-])'+re.escape(t)+r'(?![\w-])',question,re.I) for t in keys):
            matched.append(str(value))
    return matched[0] if len(matched)==1 else None


def resolved_question(prompt, bindings):
    """Only return source evidence that answers the proposed clarification."""
    if re.search(r'\b(?:would you prefer|which (?:definition|period|time window)|paid or allowed|paid versus allowed)\b',prompt,re.I):
        return ''
    items=[]
    if 'clinician' in bindings and re.search(r'\b(?:practice|clinician|PCP|panel) (?:ID|identifier|field|list)|pcp_(?:practice|clinician)_id|'
            r'\b(?:which patients|patient (?:IDs?|list)|panel[- ]membership|patients (?:make up|belong to))\b',prompt,re.I):
        items.append(bindings['clinician'])
    if 'claim_payer' in bindings and re.search(r'payer_id|payer (?:ID|identifier|list|field)|which payer',prompt,re.I):
        items.append(bindings['claim_payer'])
    if bindings.get('attribution_payer') and re.search(r'attribut|enroll|memb(?:er|ership)|which payer|payer.id',prompt,re.I):
        items.append(bindings['attribution_payer'])
    return ' '.join(items)


def declarations(question,db):
    groups=(
        (r'\b(?:note|sign(?:ed|ature)?|dictat\w*|narrative|summary|document\w*)\b','clinical_note',
         'record_id patient_id encounter_id event_date signed_date available_date note_type note_status author_id author_credential dictated dictation_unreviewed'),
        (r'final|result|lab|specimen|systolic|pressure|a1c|creatinine|eGFR|LDL|potassium','ask_measurement_result',
         'record_id patient_id concept event_date recorded_date available_date value unit value_canonical unit_canonical result_status result_current excluded_reason supersede_reason current_final review_state set_aside_reason'),
        (r'dispens|fills?|prescri|drug|medication|therapy','fill',
         'fill_id patient_id fill_date days_supply supply_end gap_after_prev_supply supply_evidence drug_name drug_class class_key new_user_180 days_of_data_before class_fill_seq'),
        (r'prescri|order|regimen','prescription','record_id patient_id ordered_date drug_name quantity days_supply refills fill_status last_fill_date fill_expected fills_received'),
        (r'inpatient|discharge|ED.only|emergency|observation|stay|admission|readmit','visit_group',
         'visit_group_id patient_id organization_id start_date end_date has_ed has_observation has_inpatient visit_class principal_icd10 discharge_known los_hours time_precision admit_reason disposition'),
        (r'claim|payment|paid|allowance|allowed','payer_claim',
         'payer_claim_id patient_id payer_id service_from service_to paid_date claim_type counts_in_metrics final_status version_status paid_cents allowed_cents patient_responsibility_cents'),
        (r'attribut|member.month','ask_member_source_record','record_id patient_id event_date stream attribution_payer_id attribution_month'),
        (r'attribut|member.month|roster|enroll','member_month','patient_id month payer_id product attribution_practice_id plan_id'),
        (r'appointment|schedule|tomorrow|seen next','appointment','appointment_id patient_id scheduled_date clinician_id organization_id final_status kept'),
        (r'panel|primary care|assigned|demographic|\bage\b|\bbirth','patient','patient_id pcp_practice_id pcp_clinician_id birth_date age_reported age_latest'),
        (r'diagnos|condition','condition','record_id patient_id event_date recorded_date available_date label icd10 concept diagnosis_basis is_diagnosis'),
    )
    words = {word.rstrip('s') for word in re.findall(r'[a-z]+',question.casefold()) if len(word)>2}
    cards=[]
    for pattern,name,common in groups:
        if not re.search(pattern,question,re.I):continue
        present=[row[1] for row in db.execute('PRAGMA table_info("'+name+'")')]
        if not present:continue
        include=set(common.split())
        fields = [field for field in present if field in include or field.replace('_',' ') in question.casefold()
                  or any(part.rstrip('s') in words for part in field.split('_') if len(part)>2)]
        if fields:cards.append(name+'('+','.join(fields)+')')
    from . import visit_followup, population_breakdowns
    source_contract=population_breakdowns.guide(population_breakdowns.subject(question))
    if source_contract:
        cards.append(source_contract)
    followup = visit_followup.guide(question, {
        row[0] for row in db.execute("SELECT name FROM sqlite_temp_master WHERE type='view' AND name='ask_later_inpatient_visit'")
    })
    if followup:
        cards.append(followup)
    if cards:
        cards.append('record(record_id,patient_id,stream,event_date,recorded_date,available_date) locates received records. Open their original fields using read.')
    return '\n'.join(cards)

