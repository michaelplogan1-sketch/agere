"""Registered heart-failure review using the received clinical snapshot."""

from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
import os
import re

from ..clinical import clinical_tasks as hf, safety_data
from ..clinical.question_input import validate_question
from ..deliverables import answer_context as work


QUESTION = (
    'Review heart failure for GDMT gaps and documented reasons, maximum tolerated dose, and CardioMEMS or '
    'thoracic impedance. Start simulated agents for medication review, lab follow-up, and cardiology referrals.'
)
REQUEST = re.compile(
    r'(?:review|assess|screen) (?:patients with )?heart[- ]failure for '
    r'(?:gdmt gaps and (?:documented )?reasons|documented gdmt gaps and reasons), '
    r'max(?:imum)?[- ]tolerated doses?,? and cardiomems (?:or|and) thoracic impedance(?: devices?)?'
    r'[.?] (?:start|launch|spin up) simulated (?:outreach )?agents for medication review, '
    r'lab(?:oratory)? follow[- ]up,? and cardiology referrals?[.!]?',
    re.I,
)
LANES = (
    ('pharmd', 'needs_medication_review', 'Medication review', 'Synthetic HF pharmacist'),
    ('hf_lab', 'needs_lab_review', 'Lab follow-up', 'Synthetic HF nursing team'),
    ('hf_device', 'needs_device_review', 'Cardiology review', 'Synthetic HF cardiology team'),
)


def review(path):
    snapshot = work.source_identity(path)
    day = snapshot['as_of']
    index = date.fromisoformat(day)
    lab_cutoff = (index - timedelta(days=90)).isoformat()
    prior_day = min(index.day, 28) if index.month == 2 else index.day
    prior_year = date(index.year - 1, index.month, prior_day).isoformat()
    with closing(safety_data.connect(path)) as db:
        data = hf.Data(db, day, grace=0)
        all_hf = set(data.coded(['I50']))
        documented_hfref = hf.hfref(data)
        latest_ef = data.latest_ef()
        ef_to_reconcile = {patient for patient in documented_hfref
                           if patient in latest_ef and latest_ef[patient][0] > 40}
        target_population = set(documented_hfref) - ef_to_reconcile
        gap_rows = [row for row in hf.ct02(data)['a'] if row['patient_id'] in target_population]
        # This is an existing fill-based target comparison. Keep it as a review signal.
        dose_rows = [row for row in hf.ct03(data, include_documented_reason=True)['a']
                     if row['patient_id'] in target_population]
        labs = {name:data.latest_lab(name) for name in ('potassium','egfr')}
        pcp = dict(db.execute('SELECT patient_id,pcp_clinician_id FROM patient'))
        current_claim = defaultdict(list)
        for pid,rid,admission,code in db.execute("""
            SELECT patient_id,record_id,date(admission_date),principal_diagnosis
            FROM payer_claim
            WHERE claim_type='institutional' AND ltrim(type_of_bill,'0') GLOB '11[0-9]'
              AND counts_in_metrics=1 AND date(last_available_date)<=?
              AND date(admission_date)>? AND date(admission_date)<=?
              AND replace(upper(principal_diagnosis),'.','') LIKE 'I50%'
            ORDER BY date(admission_date) DESC, record_id
            """, (day,prior_year,day)):
            if pid in all_hf:
                current_claim[pid].append({'record_id':rid,'admission_date':admission,'principal_diagnosis':code})
        peptides = {pid for pid, in db.execute("""
            SELECT DISTINCT patient_id FROM measurement
            WHERE concept='nt_probnp' AND date(event_date)<=? AND date(available_date)<=?
              AND value_canonical IS NOT NULL AND coalesce(result_current,1)=1 AND excluded_reason IS NULL
            """,(day,day))} & all_hf
        device_terms = ('optivol','heartlogic','corvue','thoracic impedance')
        marks = ' OR '.join("instr(lower(json_extract(payload,'$.text')),?)>0" for _ in device_terms)
        note_terms = {pid for pid, in db.execute(
            f"""SELECT DISTINCT patient_id FROM record WHERE stream='clinical_notes'
                AND date(available_date)<=? AND ({marks})""",(day,*device_terms))} & all_hf
        # Detect explicit limits for review without interpreting mentions as current dose adequacy.
        limit_signal = re.compile(
            r'\bmax(?:imum|imal(?:ly)?)?[- ]tolerated(?: dose)?\b|\bmaximum dose (?:they|he|she|the patient) can tolerate\b',re.I)
        explicit_limit_candidates = set()
        dated_barriers = data.barriers([drug for group in hf.PILLARS.values() for drug in group])
        for row in dated_barriers:
            if row['patient_id'] in target_population and row['record_id'] and limit_signal.search(row['text'] or ''):
                explicit_limit_candidates.add(row['patient_id'])

    if snapshot != work.source_identity(path):
        raise ValueError('Source changed during analysis.')
    med = {row['patient_id'] for row in gap_rows + dose_rows} | ef_to_reconcile
    dose_patients = {row['patient_id'] for row in dose_rows}
    by_gap, by_dose = defaultdict(list), defaultdict(list)
    for row in gap_rows: by_gap[row['patient_id']].append(row)
    for row in dose_rows: by_dose[row['patient_id']].append(row)
    missing_safety = {pid:[name for name, observations in labs.items()
                           if pid not in observations or observations[pid][1] < lab_cutoff]
                      for pid in med - ef_to_reconcile}
    lab = {pid for pid, missing in missing_safety.items() if missing}
    device = set(current_claim) | note_terms
    people = sorted(med | lab | device)
    rows = []
    for pid in people:
        rows.append({
            'patient_id':pid,'recorded_pcp':bool(pcp.get(pid)),'hfref_basis':documented_hfref.get(pid),
            'ef_reconciliation_needed':pid in ef_to_reconcile,
            'missing_pillar_review':by_gap.get(pid,[]),'dose_review':by_dose.get(pid,[]),
            'documented_dose_limit_mention':pid in explicit_limit_candidates,
            'maximum_tolerated_dose':'requires_clinician_confirmation' if pid in dose_patients else 'not_assessed',
            'lab_evidence_missing_or_older_than_90_days':missing_safety.get(pid,[]),
            'received_hf_principal_claims':current_claim.get(pid,[]),
            'received_nt_probnp':pid in peptides,
            'cardiomems_label_screen':'incomplete_functional_class_and_clinician_review' if pid in all_hf else 'outside_scope',
            'impedance_device_review':'device_terms_mentioned_requires_model_confirmation' if pid in note_terms else 'device_model_not_established',
            'needs_medication_review':pid in med, 'needs_lab_review':pid in lab, 'needs_device_review':pid in device,
        })
    limitations = [
        'HFrEF evidence uses documented systolic/combined HF codes or HF with latest documented LVEF at or below 40%. Coded cases with latest EF above 40% are retained for phenotype reconciliation without a new pillar-gap label.',
        'Medication and dose rows describe received records and fill evidence. A missing fill can reflect coverage gaps. Where no reason is linked, the available materialized evidence leaves the reason unresolved.',
        'A below-target dose or barrier mention leaves patient-specific maximum tolerated dose unresolved.',
        'The 90-day potassium and eGFR review trigger is a demonstration policy. Lab requests and timing require clinician review.',
        'HF-principal institutional claims provide a prior-year hospitalization signal. This screen does not adjudicate NYHA, elevated natriuretic peptides, postimplant antithrombotic feasibility, payer coverage, or device suitability.',
        'Cardiology review is queued for a qualifying claim signal or an impedance term. Patients outside that queue remain unadjudicated, including patients with received NT-proBNP and no claim signal.',
        'Thoracic impedance requires a specific device model, indication and monitoring protocol. A note mention only triggers evidence review.',
    ]
    counts = {
        'heart_failure':len(all_hf),'documented_hfref':len(documented_hfref),'ef_reconciliation':len(ef_to_reconcile),
        'hfref_reviewed_for_pillars':len(target_population),
        'missing_pillar_patients':len(by_gap),'missing_pillar_rows':len(gap_rows),
        'gap_rows_with_reason_evidence':sum(bool(r['reason_record_id']) for r in gap_rows),
        'below_target_dose_patients':len(dose_patients),'below_target_dose_rows':len(dose_rows),
        'explicit_dose_limit_mentions':len(explicit_limit_candidates),
        'hf_prior_year_principal_claim_patients':len(current_claim),
        'hf_patients_with_received_nt_probnp':len(peptides),
        'patients_with_impedance_terms_in_received_local_notes':len(note_terms),
        'clinically_confirmed_device_eligibility':0,
        'medication_review_queue':len(med),'labs_review_queue':len(lab),'device_evidence_review_queue':len(device),
        'unique_review_patients':len(people),'work_items':len(med) + len(lab) + len(device),
    }
    return snapshot, rows, counts, limitations


def try_ask(stack, question):
    if (os.environ.get('AGERE_TIERED_CORE') != 'on'
            or os.environ.get('AGERE_TIERED_HF_OUTPATIENT_REVIEW') != 'on'
            or not REQUEST.fullmatch(' '.join(question.split()))):
        return None
    validate_question(question)
    source, rows, counts, limitations = review(stack.path)
    workflow = [
        {'kind': 'simulation', 'program': program, 'title': title, 'owner': owner,
         'selection': {'output': field, 'quote': title}, 'start_hf_review': True}
        for program, field, title, owner in LANES
    ]
    return {
        'question': question, 'execution_snapshot': source, 'results': [],
        'answer': {
            'status': 'answered', 'answer_type': 'patient_set', 'count': len(rows),
            'patient_ids': [row['patient_id'] for row in rows],
            'headline': (f"{counts['heart_failure']} patients with recorded heart failure reviewed. "
                         f"{len(rows)} patients have source evidence flagged for follow-up."),
            'table': rows, 'missing': [], 'limitations': limitations, 'verification': 'observed_source_checks',
            'clinical_execution_authorized': False, 'hf_review_counts': counts,
        },
        'workflow': workflow,
        'planner_receipt': {'route': 'registered_hf_care_review', 'version': 'hf-care-review/1',
                            'operators': ['CT-01', 'CT-02', 'CT-03', 'received_device_evidence']},
        'new_paid_api_calls': 0,
        'planning_economics': {'known_api_estimate_usd': 0, 'new_api_estimate_usd': 0,
                               'api_cost_known': True, 'total_cost_known': True},
    }
