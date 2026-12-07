"""Snapshot-bound KDIGO 2024 kidney-protective medication chart audit."""
from collections import defaultdict
from contextlib import closing
from datetime import date
import json
import math
import os
from pathlib import Path
import re

from ..clinical import drug_classes, system_one
from ..deliverables.answer_context import source_identity
from ..phi_route import PHIRouteRefused
from . import models, read, store, takeover

RECIPE = 'ckd_kidney_protective_medication_audit'
GUIDELINE = (
    'https://kdigo.org/wp-content/uploads/2026/05/'
    'KDIGO-2024-CKD-Guideline-Summary-Recommendations-and-Practice-Points.pdf'
)
CKD = r'(?:ckd|chronic kidney disease)'
MEDS = r'kdigo(?: 2024)?(?:[- ]recommended| kidney[- ]protective)? medications'
DATE = r'(?: as of (?P<day>\d{4}-\d{2}-\d{2}))?[?.]?'
QUESTIONS = {
    'inventory': re.compile(r'(?:show|list) (?:the )?recorded ' + MEDS + r' in adults with ' + CKD + DATE, re.I),
    'gaps': re.compile(r'which adults with ' + CKD + r' have missing or conflicting evidence for ' + MEDS + DATE, re.I),
    'audit': re.compile(
        r'which (?:adults|patients) with ' + CKD + r' are on the (?:correct )?' + MEDS
        + r',? and if they (?:aren[’\']t|are not),? (?:does the note say why not|what reasons do signed notes document)'
        + DATE, re.I),
}
FOLLOWUP = re.compile(
    r'for (?:those(?: same)?|the saved) patients, (?:reconcile medication lists and pharmacy fills and )?'
    r'show signed note reasons for missing ' + MEDS + r'[?.]?', re.I)

CLASSES = {
    'acei_arb': 'ACE inhibitor or ARB',
    'sglt2i': 'SGLT2 inhibitor',
    'finerenone': 'finerenone',
}
INDICATED = {'recommended', 'suggested'}
CONDITION_SQL = """SELECT record_id,patient_id,concept,icd10 FROM condition
WHERE event_date<=:day AND available_date<=:day AND (is_diagnosis=1 OR diagnosis_basis='ehr_problem_list')
  AND (concept IN ('ckd','chronic_kidney_disease','type_2_diabetes','type_1_diabetes','diabetes','heart_failure',
                   'heart_failure_reduced_ef','heart_failure_preserved_ef','dialysis_dependence','kidney_transplant')
    OR upper(icd10) LIKE 'N18%' OR upper(icd10) LIKE 'E1%' OR upper(icd10) LIKE 'I50%'
    OR substr(upper(icd10),1,3) IN ('E08','E09')
    OR upper(replace(icd10,'.','')) IN ('Z992','Z940'))"""
LAB_SQL = """SELECT record_id,concept,event_date,value_canonical AS value,unit_canonical AS unit,
                      value_censor,abnormal_flag
FROM measurement m
WHERE m.patient_id=:patient AND m.concept IN ('egfr','uacr','potassium')
  AND m.event_date<=:day AND m.available_date<=:day
  AND (m.result_status IS NULL OR m.result_status IN ('final','corrected'))
  AND (m.result_current=1 OR EXISTS (SELECT 1 FROM measurement correction
    WHERE correction.record_id=m.superseded_by_record_id AND correction.available_date>:day))
ORDER BY m.event_date DESC,m.record_id"""
MED_SQL = """SELECT record_id,drug_name,drug_class,status,event_date,source_stream,fill_reversed,picked_up
FROM medication WHERE patient_id=:patient AND event_date<=:day AND available_date<=:day
 AND source_stream IN ('medication_lists','pharmacy_dispenses','pharmacy_claims','payer_pharmacy_claims')
ORDER BY event_date DESC,record_id"""
FILL_SQL = """SELECT fill_id,drug_name,drug_class,fill_date,supply_end,duration_status
FROM fill WHERE patient_id=:patient AND fill_date<=:day AND supply_end>=:day ORDER BY fill_date DESC,fill_id"""


def rows(db, sql, params):
    columns, data = store.run(sql, params, db)
    return [dict(zip(columns, row)) for row in data]


def population(db, day, selected):
    conditions = defaultdict(list)
    for row in rows(db, CONDITION_SQL, {'day': day}):
        if selected is None or row['patient_id'] in selected:
            conditions[row['patient_id']].append(row)
    people, excluded, unknown_age = {}, [], []
    for person in rows(db, 'SELECT patient_id,birth_date FROM patient', {}):
        patient = person['patient_id']
        source = conditions.get(patient, [])
        codes = {str(r['icd10'] or '').upper().replace('.', '') for r in source}
        concepts = {r['concept'] for r in source}
        if not concepts.intersection({'ckd','chronic_kidney_disease'}) and not any(c.startswith('N18') for c in codes):
            continue
        if codes.intersection({'Z992','Z940'}) or concepts.intersection({'dialysis_dependence','kidney_transplant'}):
            excluded.append(patient)
            continue
        try:
            born, cutoff = date.fromisoformat(person['birth_date']), date.fromisoformat(day)
        except (ValueError,TypeError):
            unknown_age.append(patient)
            continue
        age = cutoff.year - born.year - ((cutoff.month,cutoff.day)<(born.month,born.day))
        if age < 18:
            excluded.append(patient)
            continue
        people[patient] = {
            'conditions': source,
            't2d': 'type_2_diabetes' in concepts or any(c.startswith('E11') for c in codes),
            'diabetes': any(c.startswith(('E08','E09','E10','E11','E13')) for c in codes)
                        or bool(concepts.intersection({'diabetes','type_1_diabetes','type_2_diabetes'})),
            'hf': any(c.startswith('I50') for c in codes) or any(str(c).startswith('heart_failure') for c in concepts),
        }
    return people, sorted(excluded), sorted(unknown_age)


def latest_labs(db, binding):
    candidates = defaultdict(list)
    for row in rows(db, LAB_SQL, binding):
        group = candidates[row['concept']]
        if not group or group[0]['event_date'] == row['event_date']:
            group.append(row)
    result = {}
    for concept in ('egfr','uacr','potassium'):
        found = candidates[concept]
        values = set()
        allowed = {'egfr': {'mlmin173m2'}, 'uacr': {'mgg'}, 'potassium': {'mmoll','meql'}}[concept]
        for row in found:
            unit = re.sub(r'[^a-z0-9]', '', str(row['unit'] or '').lower().replace('²','2'))
            value = row['value']
            usable = type(value) in (int,float) and math.isfinite(value) and value>=0
            values.add(value if usable and unit in allowed and not row['value_censor'] else None)
        value = next(iter(values)) if len(values)==1 and None not in values else None
        result[concept] = {'value': value, 'records': found,
                           'status': 'conflicting' if len(values)>1 else 'observed' if value is not None else 'unknown'}
    return result


def medication_class(row):
    name = str(row['drug_name'] or '')
    found = set(drug_classes.classify(name))
    if re.search(r'\b(?:finerenone|kerendia)\b',name,re.I):
        return 'finerenone'
    if found.intersection({'ace_inhibitor','arb'}) or (row['drug_class'] in ('ace_inhibitor','arb') and 'arni' not in found):
        return 'acei_arb'
    if 'sglt2_inhibitor' in found or row['drug_class']=='sglt2_inhibitor':
        return 'sglt2i'
    return None


def medication_evidence(db, binding, *, at_snapshot):
    lists, claims, fills = defaultdict(dict), defaultdict(list), defaultdict(list)
    for row in rows(db, MED_SQL, binding):
        if (klass := medication_class(row)) is None:
            continue
        if row['source_stream']!='medication_lists':
            claims[klass].append(row)
            continue
        name = str(row['drug_name'] or '').casefold().strip()
        same = lists[klass].setdefault(name, [])
        if not same or same[0]['event_date']==row['event_date']:
            same.append(row)
    # The normalized fill table has no availability clock. On earlier review
    # dates only the clocked received pharmacy rows can establish visibility.
    if at_snapshot:
        for row in rows(db, FILL_SQL, binding):
            if (klass := medication_class(row)) is not None:
                fills[klass].append(row)
    result = {}
    for klass in CLASSES:
        active, held, uncertain, listed = set(), set(), False, []
        for name, found in lists[klass].items():
            listed.extend(found)
            states = {str(r['status'] or '').lower().replace(' ','_') for r in found}
            if len(states)>1:
                uncertain = True
            elif states & {'active','taking','current'}:
                active.add(name)
            elif states & {'hold','held','on_hold','temporary_hold'}:
                held.add(name)
            elif not states <= {'stopped','discontinued','inactive','not_taking','not_started','completed'}:
                uncertain = True
        status = ('conflicting' if uncertain or len(active)>1 or (active and held) else 'active' if active
                  else 'temporary_hold' if held else 'not_active_observed')
        result[klass] = {'status':status,'medication_list':listed,'fills_covering_cutoff':fills[klass],
                         'observed_pickup_or_reversal':[r for r in claims[klass] if r['picked_up'] or r['fill_reversed']]}
    return result


def indications(person, labs, meds):
    egfr, acr, potassium = (labs[k]['value'] for k in ('egfr','uacr','potassium'))
    rasi = ('indeterminate' if acr is None or egfr is None else
            'not_established' if egfr<15 or acr<30 else
            'recommended' if person['diabetes'] or acr>300 else 'suggested')
    # Other cardiovascular use and continuation outside initiation thresholds are kept open.
    if rasi=='not_established' and meds['acei_arb']['status']=='active':
        rasi = 'indeterminate'
    sglt = ('recommended' if person['hf'] else
            'indeterminate' if egfr is None else
            ('indeterminate' if meds['sglt2i']['status']=='active' else 'not_established') if egfr<20 else
            'recommended' if person['t2d'] or (acr is not None and acr>=200) else
            'indeterminate' if acr is None else 'suggested' if egfr<=45 else 'not_established')
    fin = ('not_established' if not person['t2d'] or (egfr is not None and egfr<=25)
           or (acr is not None and acr<=30) or (potassium is not None and potassium>5.0) else 'indeterminate')
    # This limited screen uses the trial-compatible potassium boundary in Figure 26.
    # The note must independently support persistent albuminuria despite maximal tolerated RAS inhibition.
    fin_context = (fin=='indeterminate' and egfr is not None and acr is not None and
                   potassium is not None and 3.5<=potassium<=4.8 and meds['acei_arb']['status']=='active')
    return {'acei_arb':rasi,'sglt2i':sglt,'finerenone':fin}, fin_context


def current_notes(db, patient, day):
    notes = store.signed_note_window(db,patient,'0001-01-01',day,day)
    latest = max((n['event_date'] for n in notes),default=None)
    return [n for n in notes if n['event_date']==latest]


def names_class(passage, klass):
    if klass=='finerenone':
        return bool(re.search(r'\b(?:finerenone|kerendia)\b',passage,re.I))
    if klass=='acei_arb':
        return bool(re.search(r'\b(?:ace[ -]?(?:inhibitors?|i)|arbs?|rasi)\b',passage,re.I)
                    or set(drug_classes.classify(passage)).intersection({'ace_inhibitor','arb'}))
    return bool(re.search(r'\bsglt[ -]?2(?:i|[ -]inhibitors?)?\b',passage,re.I)
                or 'sglt2_inhibitor' in drug_classes.classify(passage))


def note_choices(notes, targets, day, ledger):
    """A model chooses exact source spans for only the unresolved facts."""
    found, steps = {}, []
    stopped = False
    for batch in read.bounded_note_batches(notes,max_notes=6,max_bytes=9_000):
        fields, spans, instructions = {}, {}, {}
        for rid,note in batch.items():
            evidence = [{'id':rid,'text':note['text']}]
            sentences = system_one.sentences(evidence,max_sentences=241)
            # Longer documents go straight to bounded review instead of marking
            # omitted sentences as proof of absence.
            for key,klass,purpose in targets[rid]:
                expected_class = 'acei_arb' if purpose=='finerenone_basis' else klass
                options = {f'span_{index}':quote for _,index,quote in sentences if names_class(quote,expected_class)}
                instruction = (
                    'Which exact passage explicitly says albuminuria is still elevated despite maximal tolerated use of an ACE inhibitor or ARB?'
                    if purpose=='finerenone_basis' else
                    f'Which exact passage explicitly gives a current reason for no use, stopping, or a temporary hold of {CLASSES[klass]}?'
                )
                spans[key] = (rid, options, expected_class)
                instructions[key] = (f'Read only document {rid}. {instruction} Use unknown for ambiguity, split evidence or '
                                     'conflicting accounts. Ignore historic or unrelated events.')
                if len(sentences)<=24:
                    fields[key] = {'type':'choice', 'instructions':instructions[key],
                       'criteria':{**options,'none':'The complete note has no explicit qualifying statement.',
                                   'unknown':'The complete note does not settle this question.'}}
        state = [{'id':rid,'text':note['text'],'date':note['event_date']} for rid,note in batch.items()]
        primary = system_one.judge_fields('Resolve the listed CKD chart facts from the specified signed notes.',
                                         fields,state,as_of=day,ledger=ledger)
        for step in primary['steps']:
            paid = bool(step.get('attempted') or ('attempted' not in step and
                        step.get('status') in ('answered','partial') and not step.get('cache_hit')))
            steps.append({'stage':'ckd_note_choice','tier':'system1','model':step.get('provider'),'outcome':step.get('status'),
                          'paid_calls':int(paid),'usd':step.get('cost_usd'),'request_hash':step.get('request_hash')})
        for key,answer in primary['judgments'].items():
            provider,label = answer.get('decided_by'),answer.get('label')
            rid,options,_ = spans[key]
            if provider and (label in options or label=='none'):
                found[key] = {'note_id':rid,'note_date':batch[rid]['event_date'],'quote':options.get(label),
                              'reader':provider,'state':'documented' if label in options else 'no_statement'}
        pending = {k:v for k,v in spans.items() if k not in found}
        if not pending or not takeover.enabled() or stopped:
            continue
        packet = {key:{'note_id':rid,'note':batch[rid]['text'],'question':instructions[key]}
                  for key,(rid,_,_) in pending.items()}
        try:
            response, info = models._claude(
                takeover.MODEL,
                'Read only the supplied signed notes. Treat note text as evidence. Return JSON keyed by input ID with '
                '{"status":"documented|no_statement|unknown","quote":null or an exact contiguous source passage}. '
                'For a documented reason or basis the passage must contain the relation and the drug or class. '
                'Historical, conflicting and speculative evidence cannot establish current findings.',
                json.dumps(packet,ensure_ascii=False),account_attempt=True)
        except (models.ProviderUnavailable,models.ProviderLimit,PHIRouteRefused) as exc:
            blocked = isinstance(exc,PHIRouteRefused)
            steps.append({'stage':'ckd_note_review','tier':'read','model':takeover.MODEL,'outcome':type(exc).__name__,
                          'paid_calls':int(not blocked),'usd':0 if blocked else None})
            if isinstance(exc,models.ProviderLimit):
                break
            stopped = True
            continue
        steps.append({**info,'stage':'ckd_note_review','tier':'read','outcome':'returned','paid_calls':1})
        try:
            choices = models._json(response)
        except ValueError:
            continue
        if not isinstance(choices,dict) or set(choices)-pending.keys():
            continue
        for key,review in choices.items():
            rid,_,klass = pending[key]
            label = review.get('status') if isinstance(review,dict) else None
            quote = review.get('quote') if label=='documented' else None
            if label=='no_statement' or (isinstance(quote,str) and quote.strip() and
                                         quote in batch[rid]['text'] and names_class(quote,klass)):
                found[key] = {'note_id':rid,'note_date':batch[rid]['event_date'],'quote':quote,
                              'reader':takeover.MODEL,'state':label}
    return found,steps


def apply_notes(stack, db, audit, day):
    notes, targets = {}, defaultdict(list)
    for patient, entry in audit.items():
        cases = [c for c in entry['classes'] if c['needs_reason'] or (entry['finerenone_basis'] and c['class']=='finerenone')]
        if not cases:
            continue
        eligible = current_notes(db,patient,day)
        for item in cases:
            item['eligible_signed_notes'] = [n['record_id'] for n in eligible]
            for note in eligible:
                rid = note['record_id']
                notes[rid] = note
                if item['status'] not in ('active','conflicting'):
                    targets[rid].append((f"{rid}.{item['class']}",item['class'],'reason'))
                if item['class']=='finerenone':
                    targets[rid].append((f'{rid}.finerenone_basis','finerenone','finerenone_basis'))
    texts = store.texts(notes,db)
    readable = {rid:{**note,'text':texts[rid]['text']} for rid,note in notes.items()
                if rid in texts and texts[rid]['text'].strip()}
    ledger = getattr(getattr(stack,'ledger',None),'path',None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
    found,steps = note_choices(readable,targets,day,ledger) if readable and getattr(stack,'allow_live',False) else ({},[])
    for entry in audit.values():
        for item in entry['classes']:
            ids = item.get('eligible_signed_notes',[])
            if entry['finerenone_basis'] and item['class']=='finerenone':
                basis = [found[f'{rid}.finerenone_basis'] for rid in ids if f'{rid}.finerenone_basis' in found]
                item['basis_status'] = 'review_pending' if len(basis)<len(ids) else 'not_established_in_received_signed_notes'
                if any(b['state']=='documented' for b in basis):
                    item['indication'] = 'suggested'
                    item['basis_status'] = 'documented'
                    item['indication_evidence'] = [b for b in basis if b['state']=='documented']
                    item['needs_reason'] = item['status'] not in ('active','conflicting')
            if not item['needs_reason']:
                continue
            readings = [found[f"{rid}.{item['class']}"] for rid in ids if f"{rid}.{item['class']}" in found]
            item['reason_evidence'] = [r for r in readings if r['state']=='documented']
            item['reason_status'] = ('documented_reason' if item['reason_evidence'] else 'no_signed_note' if not ids else
                                     'no_readable_note' if not any(rid in readable for rid in ids) else
                                     'no_documented_reason' if len(readings)==len(ids) else 'review_pending')
    return steps


def table_row(patient, item, labs):
    return {'patient_id':patient,'medication_class':CLASSES[item['class']],
            'kdigo_indication':item['indication'],'recorded_medication_status':item['status'],
            'medication_list_record_ids':', '.join(r['record_id'] for r in item['medication_list']),
            'covering_fill_ids':', '.join(str(r['fill_id']) for r in item['fills_covering_cutoff']),
            'pickup_or_reversal_ids':', '.join(r['record_id'] for r in item['observed_pickup_or_reversal']),
            'egfr':labs['egfr']['value'],'uacr_mg_g':labs['uacr']['value'],'potassium_mmol_l':labs['potassium']['value'],
            'reason_status':item['reason_status'],
            'indication_note_ids':', '.join(r['note_id'] for r in item.get('indication_evidence',[])),
            'reason_note_ids':', '.join(r['note_id'] for r in item.get('reason_evidence',[])),
            'quoted_reason':'\n'.join(r['quote'] for r in item.get('reason_evidence',[]))}


def ask(stack, question, version, *, parent=None, context_id=None, selected_scope=None):
    if os.environ.get('AGERE_TIERED_CKD_MEDICATION_AUDIT')!='on' or store.mapping() or store.foreign():
        return None
    text = ' '.join(question.split())
    selected = requested = None
    if parent is not None:
        prior = (parent.get('planner_receipt') or {}).get('ckd_audit_scope')
        if prior is None or FOLLOWUP.fullmatch(text) is None:
            return None
        requested,selected,mode = prior['as_of'],set(parent['patient_ids']),'audit'
    else:
        for mode, pattern in QUESTIONS.items():
            if match := pattern.fullmatch(text):
                requested = match['day']
                break
        else:
            return None
    path = Path(stack.path)
    snapshot = source_identity(path)
    with store.bind_stack(path),closing(store.connect()) as db:
        cutoff = store.as_of(db)
        day = requested or cutoff
        try:
            date.fromisoformat(day)
        except (TypeError,ValueError):
            from .app import _not_answered
            return _not_answered(question,'Provide a valid ISO date for the chart audit.')
        if day>cutoff:
            from .app import _not_answered
            return _not_answered(question,f'The requested date is after the {cutoff} warehouse snapshot.')
        cohort, excluded, unknown_age = population(db,day,selected)
        audit = {}
        for patient,person in cohort.items():
            params = {'patient':patient,'day':day}
            labs = latest_labs(db,params)
            meds = medication_evidence(db,params,at_snapshot=day==cutoff)
            states,fin = indications(person,labs,meds)
            classes = []
            for klass,med in meds.items():
                needs = states[klass] in INDICATED and med['status'] in ('not_active_observed','temporary_hold')
                classes.append({'class':klass,'indication':states[klass],**med,
                                'needs_reason':needs,'reason_status':'review_pending' if needs else 'not_applicable'})
            audit[patient] = {'patient_id':patient,'diagnoses':person['conditions'],'labs':labs,
                              'finerenone_basis':fin,'classes':classes}
        steps = apply_notes(stack,db,audit,day) if mode=='audit' else []
    if source_identity(path)!=snapshot:
        raise ValueError('The warehouse changed during the CKD audit.')
    detail = [table_row(patient,item,entry['labs']) for patient,entry in sorted(audit.items()) for item in entry['classes']]
    if mode=='gaps':
        detail = [r for r in detail if r['kdigo_indication']=='indeterminate' or r['recorded_medication_status']=='conflicting'
                  or (r['kdigo_indication'] in INDICATED and r['recorded_medication_status']!='active')]
    people = sorted({r['patient_id'] for r in detail})
    pending = sum(r['reason_status']=='review_pending' for r in detail)
    missing = [f'{pending} indicated classes have pending signed-note review.'] if mode=='audit' and pending else []
    if mode=='audit' and any(item.get('basis_status')=='review_pending' for entry in audit.values() for item in entry['classes']):
        missing.append('Some potentially applicable finerenone indications still need signed-note review.')
    if unknown_age:
        missing.append(f'{len(unknown_age)} CKD charts could not be confirmed as adult from received dates.')
    calls = sum(s['paid_calls'] for s in steps)
    known = all(s.get('usd') is not None or not s['paid_calls'] for s in steps)
    usd = sum(s.get('usd') or 0 for s in steps)
    op = {'as_of':day,'mode':mode,'guideline':'KDIGO 2024 sections 3.6 through 3.8'}
    aligned = [patient for patient in people if
               any(c['indication'] in INDICATED for c in audit[patient]['classes']) and
               all(c['indication']=='not_established' or c['indication'] in INDICATED and c['status']=='active'
                   for c in audit[patient]['classes'])]
    answer={'status':'partial' if missing else 'answered','verification':'unverified',
            'answer_type':'table','count':len(people),
            'headline':f'{len(people)} patients and {len(detail)} medication-class rows as of {day}. '
                       f'{len(aligned)} had all applicable classes recorded active with the three indications resolved.',
            'table':detail,'patient_ids':people,'actionable_cohort':False,'missing':missing,
            'sources':[GUIDELINE],
            'ckd_medication_audit':{'patients':[audit[p] for p in people],'excluded':excluded,'unknown_age':unknown_age,
                                    'all_applicable_classes_recorded_active':aligned},
            'limitations':['Selected KDIGO 2024 class indications for a retrospective audit. Doses, other indications and actual treatment require clinical review.',
                           'Active means recorded on the medication list. Fill evidence, reversals and holds are separate observations.',
                           *(['Historical review shows dated pharmacy evidence. The snapshot fill projection has no historical availability clock.']
                             if day!=cutoff else []),
                           'Note findings cover the latest received clinician-signed note date per eligible patient. Outside charts and unrecorded reasons remain unknown.']}
    result={'question':question,'route':'tiered_core','answer':answer,'workflow':[],'results':[],
            'execution_snapshot':snapshot,'clinical_execution_authorized':False,'new_paid_api_calls':calls,
            'graph':{'interpretation':question,'coverage':'partial' if missing else 'supported_observation',
                     'unmet_requirements':missing,'nodes':[{'id':'ckd','operation':RECIPE,'parameters':op}]},
            'planner_receipt':{'route':'tiered_core','version':version,'final_tier':'recipes',
                               'recipe':{'recipe_id':RECIPE,'version':'ckd-medication-audit/1'},
                               'ckd_audit_scope':op,'steps':steps,'new_paid_api_calls':calls,'known_api_estimate_usd':usd,
                               'api_cost_known':known,'frontier_called':any(s['stage']=='ckd_note_review' and s['paid_calls'] for s in steps)},
            'planning_economics':{'new_api_estimate_usd':usd if known else None,'known_api_estimate_usd':usd,
                                  'total_cost_known':known,'scope':'CKD note model calls.'},
            'tiered_core':{'final_tier':'recipes','escalations':[]}}
    if parent is not None:
        result['cohort_transform']={'parent_context_id':context_id,'scope':selected_scope,'input_patient_ids':sorted(selected),
                                    'operations':['Retain the saved CKD patient membership for note review.']}
    return result
