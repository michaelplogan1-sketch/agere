"""Compile reviewed cohorts from original EHR events and pharmacy transactions.

The input manifest names original policy and coverage records. Their structured,
reviewed declarations define admissible code sets, source systems, people and
cutoff. Clinical outcomes and decisive record IDs are computed from the warehouse.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
import json
import math

from .reviewed_clinical import FIXED_TARGET, TASKS


SCHEMA = 'observed-clinical-intake/1'
DOCUMENTS = {'notes','documents','hie_documents'}
ED = {'ed','emergency','emergency_department','ed_visit','emer'}
ENCOUNTER_DONE = {'completed','finished','discharged','final'}
PAID = {'paid','approved','dispensed'}
REVERSED = {'reversed','recouped','voided'}
PHARMACY = {'pharmacy_claims','payer_pharmacy_claims','pharmacy_claim_transactions'}
PAYMENT_LINK_STATES = {'reversed','voided','recouped'}
DIRECT_DISPENSE = {'medication_dispense','medication_dispenses','pharmacy_dispenses'}
MED_ORDERS = {'medication_orders','medication_requests'}
MED_ADMIN = {'medication_administration','medication_administrations'}
MED_STATEMENTS = {'medication_history','medication_statements'}
PROCEDURES = {'procedure_events','procedures','encounters','diagnostic_reports'}
RECOMMENDATIONS = {'procedure_orders','referrals','service_requests'}
SOCIAL_SCREENS = {'sdoh','social_screens','social_screenings'}
SOCIAL_FIELDS = {
    'food':'food_difficulty_reported',
    'transport':'transport_difficulty_reported',
    'housing':'housing_instability_reported',
    'cost_of_care':'difficulty_paying_for_care_reported',
}
SOCIAL_STATES = {'yes':'affirmed','no':'screened_negative','declined':'declined','not_assessed':'not_assessed'}
SRC_READ = 'SELECT record_id,patient_id,stream,event_date,available_date,payload FROM record'


@dataclass(frozen=True)
class Original:
    id: str
    patient: str
    stream: str
    event: str
    available: str
    body: dict

    @property
    def source(self):
        return self.body.get('source_system')

    @property
    def order(self):
        return self.event,self.available,self.id


def _as_record(row):
    return Original(*row[:5],json.loads(row[5]))


def _original(db,key,cutoff=None):
    row=db.execute(SRC_READ+' WHERE record_id=?',(key,)).fetchone()
    if row is None:
        raise ValueError(f'Original receipt not present: {key}')
    item=_as_record(row)
    if item.stream not in DOCUMENTS or (cutoff and (item.event>cutoff or item.available>cutoff)):
        raise ValueError(f'Reviewed receipt is outside the visible source: {key}')
    return item


def _codes(values):
    if not isinstance(values,list) or not values or not all(isinstance(code,str) and code.strip() for code in values):
        raise ValueError('A reviewed policy must supply its exact applicable codes')
    return {code.strip().upper() for code in values}


def _identifier_set(values):
    if not isinstance(values,list) or any(not isinstance(v,str) or not v.strip() for v in values):
        raise ValueError('Reviewed people and source names must be explicit identifiers')
    if len(values)!=len(set(values)):
        raise ValueError('Reviewed scope contains duplicate identifiers')
    return frozenset(values)


def _read_scope(db,reference):
    if not isinstance(reference,dict) or set(reference)!={'coverage_record_id','policy_record_id'}:
        raise ValueError('Each intake scope must name its exact coverage and policy records')
    coverage=_original(db,reference['coverage_record_id'])
    scope=coverage.body.get('reviewed_cohort') or {}
    panel=scope.get('panel_id')
    start,end=(date.fromisoformat(scope[k]).isoformat() for k in ('window_start','as_of'))
    clock=db.execute("SELECT value FROM meta WHERE key='as_of'").fetchone()
    if (not panel or coverage.patient!=panel or coverage.event>end or coverage.available>end or
            not clock or end>clock[0] or start>end or scope.get('review_complete') is not True or
            scope.get('policy_record_id')!=reference['policy_record_id']):
        raise ValueError('The source roster, coverage receipt, cutoff and reviewed policy must agree')
    policy=_original(db,reference['policy_record_id'],end)
    spec=policy.body.get('reviewed_clinical_policy') or {}
    topic=spec.get('topic')
    version=spec.get('version')
    if topic not in TASKS or not version or not date.fromisoformat(spec['effective_from'])<=date.fromisoformat(start)<=date.fromisoformat(end)<=date.fromisoformat(spec['effective_through']):
        raise ValueError('The original reviewed policy does not cover the requested interval')
    return scope,coverage,policy,vocabulary(spec),(start,end),_identifier_set(scope.get('patients'))


def vocabulary(spec):
    ehr=_identifier_set(spec.get('ehr_sources'))
    if not ehr:
        raise ValueError('An original policy must name at least one reviewed EHR source')
    return {
        'topic':spec['topic'],
        'version':spec['version'],
        'ehr':ehr,
        'claims':_identifier_set(spec.get('pharmacy_claim_sources',[])),
        'codes':_codes(spec.get('codes')),
        'score_scales':spec.get('score_scales',[]),
        'medication_codes':spec.get('medication_codes',{}),
    }


def _records(db,people,cutoff,sources):
    people=sorted(people)
    grouped=defaultdict(list)
    for offset in range(0,len(people),400):
        ids=people[offset:offset+400]
        parameters=','.join('?' for _ in ids)
        for hit in db.execute(SRC_READ+f' WHERE patient_id IN ({parameters})',ids):
            item=_as_record(hit)
            if item.source not in sources:
                continue
            if item.event and item.available and item.event<=cutoff and item.available<=cutoff:
                grouped[item.patient].append(item)
            elif previous:=item.body.get('supersedes_record_id'):
                # A newer materialization may have dropped a source record
                # needed to answer an earlier cutoff. Never count its absence.
                old=db.execute('SELECT 1 FROM record WHERE patient_id=? AND record_id=?',
                               (item.patient,previous)).fetchone()
                if old is None:
                    raise ValueError('A later correction removed an original record; prepare the reviewed historical snapshot')
    return grouped


def _state(record):
    return str(record.body.get('status') or record.body.get('claim_status') or '').strip().lower().replace('-','_')


def _coded(row,*fields):
    return str(next((row[name] for name in fields if row.get(name)), '')).strip().upper()


def _index(record,index_id,status,target,*,due=None,complete=False):
    return {'index_id':index_id,'patient_id':record.patient,'anchor_day':record.event,'index_status':status,
            'target':target,'due_day':due,'coverage_complete':int(complete),'record_id':record.id}


def _event(record,index,state):
    return {'index_id':index['index_id'],'patient_id':index['patient_id'],'target':index['target'],
            'event_day':record.event,'state':state,'record_id':record.id}


def _exacerbation_states(record,codes):
    states=set()
    for dx in record.body.get('diagnoses') or []:
        if not isinstance(dx,dict) or _coded(dx,'icd10','code') not in codes:
            continue
        certainty=str(dx.get('verification_status') or '').lower().replace('-','_')
        kind=str(dx.get('type') or '').lower()
        if certainty in ('refuted','ruled_out'):
            states.add('ruled_out')
        elif certainty in ('suspected','provisional','differential') or kind in ('working','admitting','provisional'):
            states.add('suspected')
        elif kind in ('historical','history') or certainty in ('historic','historical'):
            states.add('historic')
        elif certainty=='confirmed' or (kind in ('final','discharge') and certainty==''):
            states.add('confirmed')
    return states


def _respiratory(topic,records,spec,window,_patient):
    episodes=defaultdict(list)
    for record in records:
        received=record.body
        eid=received.get('encounter_id')
        verified=received.get('canonical_encounter_id')
        setting=str(received.get('encounter_type') or received.get('type') or '').lower()
        if (record.source in spec['ehr'] and record.stream=='encounters' and eid and setting in ED
                and _state(record) in ENCOUNTER_DONE and window[0]<=record.event<=window[1]):
            episodes[('crosswalk',verified) if verified else (record.source,eid)].append(record)
    for values in episodes.values():
        dates={item.event for item in values}
        if len(dates)!=1:
            raise ValueError('Multiple episode dates for the original encounter identity')
        anchor=min(values,key=lambda r:r.order)
        index=_index(anchor,anchor.id,'emergency_department',topic,complete=True)
        events=[]
        for item in sorted(values,key=lambda r:r.order):
            states=_exacerbation_states(item,spec['codes'])
            if {'confirmed','ruled_out'}<=states:
                events.append(_event(item,index,'conflict'))
            elif states:
                state=next(s for s in ('confirmed','ruled_out','suspected','historic') if s in states)
                events.append(_event(item,index,state))
        yield index,events


def _medications(topic,records,spec,window,patient):
    target=FIXED_TARGET[topic]
    reviews=[]
    for row in records:
        detail=row.body.get('medication_eligibility_review')
        if row.source in spec['ehr'] and row.stream in DOCUMENTS and isinstance(detail,dict):
            if detail.get('topic')==topic and detail.get('policy_version')==spec['version']:
                reviews.append((row,detail))
    if not reviews:
        raise ValueError(f'Missing original policy eligibility review for {patient}')
    anchor,detail=max(reviews,key=lambda pair:pair[0].order)
    if detail.get('eligibility') not in ('eligible','not_eligible','eligibility_unknown'):
        raise ValueError('Source eligibility state is not a reviewed medication decision')
    if len({r[1].get('eligibility') for r in reviews if r[0].event==anchor.event})>1:
        raise ValueError(f'Conflicting same-day eligibility reviews for {patient}')
    coverage=detail.get('dispense_coverage_complete') is True
    by_id={r.id:r for r in records}
    coded=[r for r in records if _coded(r.body,'rxnorm','ndc','medication_code','drug_code') in spec['codes']]
    coded_ids={r.id for r in coded}
    reversals={}
    for r in coded:
        if r.source not in spec['claims'] or r.stream not in PHARMACY or _state(r) not in REVERSED:
            continue
        original=by_id.get(r.body.get('reverses_record_id'))
        if (original is None or original.source!=r.source or original.stream not in PHARMACY
                or _state(original) not in PAID or original.id not in coded_ids):
            coverage=False
            continue
        reversals[original.id]=r
    index=_index(anchor,anchor.id,detail['eligibility'],target,complete=coverage)
    found=[]
    for row in coded:
        state=_state(row)
        outcome=None
        if row.source in spec['claims'] and row.stream in PHARMACY and state in PAID and row.id not in reversals:
            outcome='claim_dispensed'
        elif row.source in spec['ehr'] and row.stream in DIRECT_DISPENSE and state in ('completed','dispensed'):
            outcome='dispensed'
        elif row.source in spec['ehr'] and row.stream in MED_ORDERS:
            # An active prescription is intent; reported holds/stops need their own documented state.
            outcome={'active':'ordered','ordered':'ordered','on_hold':'held','stopped':'stopped'}.get(state)
        if outcome:
            found.append(_event(row,index,outcome))
    for paid,void in reversals.items():
        if window[0]<=by_id[paid].event<=window[1]:
            found.append(_event(void,index,'claim_reversed'))
    for row in records:
        detail=row.body.get('medication_protocol_exception')
        if row.source in spec['ehr'] and row.stream in DOCUMENTS and isinstance(detail,dict):
            if (detail.get('topic')==topic and detail.get('policy_version')==spec['version']
                    and detail.get('status') in ('active','resolved')):
                found.append(_event(row,index,'exception_'+detail['status']))
    yield index,found


def _oncology(_topic,records,spec,window,_patient):
    for order in records:
        if order.source not in spec['ehr'] or order.stream not in RECOMMENDATIONS:
            continue
        if _state(order) not in ('active','ordered','requested'):
            continue
        target=_coded(order.body,'procedure_code','service_code','code')
        order_id=order.body.get('order_id') or order.body.get('request_id')
        if target not in spec['codes'] or not order_id or not order.body.get('oncology_surveillance'):
            continue
        due=date.fromisoformat(order.body['due_date']).isoformat()
        index=_index(order,order.id,'recommended',target,due=due,
                     complete=order.body.get('outside_followup_coverage_complete') is True)
        found=[]
        for row in records:
            if row.id==order.id or row.source not in spec['ehr'] or row.event<order.event:
                continue
            if (row.body.get('based_on_order_id')!=order_id or
                    _coded(row.body,'procedure_code','service_code','code')!=target):
                continue
            state=_state(row)
            outcome=None
            if row.stream in PROCEDURES and state in ('performed','completed','final'):
                outcome='completed'
            elif row.stream in RECOMMENDATIONS or row.stream in ('appointments','encounters'):
                outcome={'active':'ordered','ordered':'ordered','scheduled':'scheduled',
                         'cancelled':'cancelled','canceled':'cancelled','acknowledged':'acknowledged'}.get(state)
            if outcome:
                found.append(_event(row,index,outcome))
        yield index,found


def _screens(_topic,records,spec,window,_patient):
    allowed={code.lower() for code in spec['codes']}
    if not allowed<=set(SOCIAL_FIELDS):
        raise ValueError('Social-screen policy must name supported exact need categories')
    screens=defaultdict(list)
    for row in records:
        if row.source not in spec['ehr'] or row.stream not in SOCIAL_SCREENS or row.event<window[0]:
            continue
        decisions=defaultdict(set)
        for item in row.body.get('screen_items') or ():
            if isinstance(item,dict) and item.get('need') in allowed and item.get('response') in SOCIAL_STATES:
                decisions[item['need']].add(SOCIAL_STATES[item['response']])
        for need in allowed:
            value=row.body.get(SOCIAL_FIELDS[need])
            if type(value) in (int,bool) and value in (0,1):
                decisions[need].add('affirmed' if value else 'screened_negative')
        for need,states in decisions.items():
            screens[need].append((row,'conflict' if len(states)>1 else next(iter(states))))
    for need,entries in sorted(screens.items()):
        latest=max(row.event for row,_ in entries)
        day=sorted((entry for entry in entries if entry[0].event==latest),key=lambda entry:entry[0].order)
        anchor=day[0][0]
        index=_index(anchor,anchor.id+'#'+need,'screened',need)
        yield index,[_event(row,index,state) for row,state in day]


def _nephrology(_topic,records,spec,window,patient):
    reviews=[]
    for record in records:
        payload=record.body.get('nephrology_eligibility_review')
        if record.source in spec['ehr'] and record.stream in DOCUMENTS and isinstance(payload,dict):
            if payload.get('policy_version')==spec['version']:
                reviews.append((record,payload))
    if not reviews:
        raise ValueError(f'Missing original nephrology eligibility review for {patient}')
    latest=max(row.event for row,_ in reviews)
    current=[pair for pair in reviews if pair[0].event==latest]
    states={p.get('eligibility') for _,p in current}
    if len(states)!=1 or not states<= {'eligible','not_eligible','eligibility_unknown'}:
        raise ValueError(f'Unresolved same-day nephrology eligibility for {patient}')
    anchor,review=max(current,key=lambda pair:pair[0].order)
    complete=all(item.get('outside_followup_coverage_complete') is True for _,item in current)
    index=_index(anchor,anchor.id,review['eligibility'],'nephrology',complete=complete)
    found=[]
    for row in records:
        if row.source not in spec['ehr'] or row.event<window[0] or _coded(row.body,'specialty_code') not in spec['codes']:
            continue
        state=_state(row)
        outcome=None
        if row.stream in RECOMMENDATIONS and state in ('ordered','active','requested','referred'):
            outcome='referred'
        elif row.stream in ('encounters','appointments'):
            if row.stream=='encounters' and state in (*ENCOUNTER_DONE,'performed','kept'):
                outcome='completed'
            else:
                outcome={'scheduled':'scheduled','cancelled':'cancelled','canceled':'cancelled'}.get(state)
        if outcome:
            found.append(_event(row,index,outcome))
    yield index,found


def _score_history(_topic,records,spec,window,_patient):
    definitions={}
    for row in spec['score_scales']:
        key=(row['code'],row['scale'])
        if key in definitions or not row['unit'] or not row['scale'] or row['code'] not in spec['codes']:
            raise ValueError('A reviewed score scale must name a unique approved code, scale and unit')
        definitions[key]=row
    if not definitions:
        raise ValueError('No comparable score scales were reviewed')
    groups=defaultdict(list)
    for item in records:
        if (item.source not in spec['ehr'] or item.stream not in ('vitals','labs','observations')
                or item.event<window[0] or _state(item) not in ('final','signed','corrected')):
            continue
        body=item.body
        code=_coded(body,'loinc','score_code','code')
        key=(code,body.get('score_scale'))
        reviewed=definitions.get(key)
        if reviewed is None:
            continue
        value=body.get('value')
        if value is None:
            continue
        if (type(value) not in (int,float) or not math.isfinite(value) or body.get('unit')!=reviewed['unit']
                or not reviewed['minimum']<=value<=reviewed['maximum']):
            raise ValueError('Source score value or unit failed the reviewed scale')
        groups[key].append((item,value,reviewed['unit']))
    for (code,scale),values in sorted(groups.items()):
        values=sorted(values,key=lambda r:r[0].order)
        anchor=values[0][0]
        index=_index(anchor,anchor.id+'#'+scale,'observed',code+' / '+scale)
        yield index,[{**_event(item,index,'measured'),'score':value,'score_unit':unit} for item,value,unit in values]


def _timeline_medication_map(spec):
    codes=spec['medication_codes']
    if (not isinstance(codes,dict) or set(codes)!=spec['codes'] or
            any(not isinstance(value,str) or not value.strip() for value in codes.values())):
        raise ValueError('The medication timeline needs explicit received-code to medication mappings')
    return codes


def _timeline_drug(row,codes):
    targets={codes[key] for field in ('rxnorm','rxnorm_code','rxcui','rxnorm_ingredient','ndc','ndc_code','medication_code','drug_code')
             if (key:=_coded(row.body,field)) in codes}
    if len(targets)>1:
        raise ValueError(f'Original medication record carries contradictory approved codes: {row.id}')
    return next(iter(targets),None)


def _timeline_claim(row):
    state=row.body.get('claim_status') or row.body.get('transaction_status')
    return str(state).strip().lower().replace('-','_') if state else _state(row)


def medication_payment_link(stream,payload):
    links={payload['reverses_record_id']} if payload.get('reverses_record_id') else set()
    if stream=='payer_pharmacy_claims' and payload.get('supersedes_record_id'):
        links.add(payload['supersedes_record_id'])
    if stream=='pharmacy_claim_transactions' and payload.get('original_transaction_record_id'):
        links.add(payload['original_transaction_record_id'])
    if len(links)>1:
        return None
    return next(iter(links),None)


def _timeline_transaction(row):
    value=row.body.get('transaction_date')
    return date.fromisoformat(value).isoformat() if value else None


def _timeline_ehr_state(row):
    status=_state(row)
    if row.stream in MED_ORDERS:
        return {'active':'ordered','ordered':'ordered','on_hold':'held','stopped':'stopped'}.get(status)
    if row.stream in DIRECT_DISPENSE and status in ('completed','dispensed','picked_up'):
        return 'dispensed'
    if row.stream in MED_ADMIN and status in ('completed','administered'):
        return 'administered'
    if row.stream in MED_STATEMENTS:
        return {'taking':'reported_using','reported_using':'reported_using','not_taken':'reported_not_taking',
                'not_taking':'reported_not_taking','reported_not_taking':'reported_not_taking',
                'on_hold':'held','stopped':'stopped'}.get(status)
    return None


def _timeline_coverage(records,spec,patient,codes):
    matches=[]
    for row in records:
        review=row.body.get('medication_timeline_review')
        if (row.source in spec['ehr'] and row.stream in DOCUMENTS and isinstance(review,dict)
                and review.get('policy_version')==spec['version']):
            values=review.get('coverage_by_medication_code')
            if not isinstance(values,dict) or not values or any(k not in codes or type(v) is not bool for k,v in values.items()):
                raise ValueError(f'Incomplete or invalid original medication coverage review for {patient}')
            coverage={}
            for key,complete in values.items():
                target=codes[key]
                coverage[target]=coverage.get(target,True) and complete
            matches.append((row,coverage))
    if not matches:
        raise ValueError(f'Original medication coverage review missing for {patient}')
    anchor,coverage=max(matches,key=lambda pair:pair[0].order)
    if any(row.event==anchor.event and values!=coverage for row,values in matches):
        raise ValueError(f'Conflicting original medication coverage decisions for {patient}')
    return anchor,coverage


def _medication_timeline(_topic,records,spec,window,patient):
    codes=_timeline_medication_map(spec)
    anchor,coverage=_timeline_coverage(records,spec,patient,codes)
    claims={}
    for row in records:
        if row.stream in PHARMACY and row.source in spec['claims']:
            target=_timeline_drug(row,codes)
            if target in coverage:
                transaction=_timeline_transaction(row)
                if transaction is None or transaction<=window[1]:
                    claims[row.id]=row,target,_timeline_claim(row),transaction
    matched={}
    for rid,(row,target,state,transaction) in claims.items():
        if state not in PAYMENT_LINK_STATES:
            continue
        entry=claims.get(medication_payment_link(row.stream,row.body))
        if entry:
            prior,prior_target,prior_state,prior_date=entry
            if (prior.source==row.source and prior_target==target and prior_state in PAID
                    and row.body.get('payer_id')==prior.body.get('payer_id')
                    and (prior_date or prior.event)<=(transaction or row.event)):
                matched[rid]=prior.id
    overturned={previous for reversal,previous in matched.items() if claims[reversal][2]!='recouped'}
    events_by_drug=defaultdict(list)

    def add(row,target,state,*,transaction=None,related=None,other=None):
        # Claims can store service date and a later financial transaction.
        # Keep both clocks and apply the cutoff before admitting the movement.
        if window[0]<=(transaction or row.event)<=window[1]:
            events_by_drug[target].append((row,state,transaction,related,other))

    for rid,(row,target,state,transaction) in claims.items():
        if state in PAID:
            add(row,target,'reversed_paid_claim' if rid in overturned else 'paid_claim',transaction=transaction)
        elif state in PAYMENT_LINK_STATES:
            known,unknown=('claim_recouped','unresolved_recoupment') if state=='recouped' else ('claim_reversed','unresolved_reversal')
            add(row,target,known if rid in matched else unknown,transaction=transaction,related=matched.get(rid))
            if rid not in matched and window[0]<=(transaction or row.event)<=window[1]:
                coverage[target]=False
    for row in records:
        if row.source not in spec['ehr']:
            continue
        if state:=_timeline_ehr_state(row):
            target=_timeline_drug(row,codes)
            if target in coverage:
                add(row,target,state)
        if row.stream not in DOCUMENTS:
            continue
        change=row.body.get('documented_medication_change')
        if isinstance(change,dict) and change.get('policy_version')==spec['version']:
            old,new=(codes.get(change.get(k)) for k in ('from_code','to_code'))
            action=change.get('action')
            kind=change.get('status')
            if (new in coverage and old and old!=new and action in ('switch','addition')
                    and kind in ('planned','documented')):
                add(row,new,kind+'_'+action,other=old)
    for target,complete in sorted(coverage.items()):
        index=_index(anchor,anchor.id+'#'+target,'reviewed',target,complete=complete)
        entries=[{**_event(row,index,state),'medication_detail':{'transaction_date':transaction,
                'related_record_id':related,'other_medication':other}}
                for row,state,transaction,related,other in events_by_drug[target]]
        yield index,entries


COMPILE={'exacerbations':_respiratory,'medication_review':_medications,'followup':_oncology,
         'screen_state':_screens,'nephrology_review':_nephrology,'score_history':_score_history,
         'medication_history':_medication_timeline}


def compile_intake(db,manifest):
    """Compile in the import transaction so original rows and derived keys agree."""
    references=manifest.get('scopes')
    if not isinstance(references,list) or not references:
        raise ValueError('The clinical intake requires named reviewed source scopes')
    tables={'reviewed_clinical_scope':[],'reviewed_clinical_index':[],'reviewed_clinical_event':[],
            'reviewed_clinical_score':[],'reviewed_medication_event_detail':[]}
    seen=set()
    for reference in references:
        scope,coverage,policy,spec,window,people=_read_scope(db,reference)
        workflow=TASKS[spec['topic']][0]
        panel=scope['panel_id']
        prefix={'workflow':workflow,'topic':spec['topic'],'panel_id':panel}
        key=(*prefix.values(),window[1])
        if key in seen:
            raise ValueError('Duplicate clinical intake scope')
        seen.add(key)
        grouped=_records(db,people,window[1],spec['ehr']|spec['claims'])
        index_count=0
        for patient in sorted(people):
            values=COMPILE[workflow](spec['topic'],grouped[patient],spec,window,patient)
            for index,events in values:
                index_count+=1
                tables['reviewed_clinical_index'].append({**prefix,**index})
                for observation in events:
                    observation=dict(observation)
                    if 'score' in observation:
                        tables['reviewed_clinical_score'].append({**prefix,'index_id':index['index_id'],
                            'record_id':observation['record_id'],'value':observation.pop('score'),'unit':observation.pop('score_unit')})
                    if detail:=observation.pop('medication_detail',None):
                        tables['reviewed_medication_event_detail'].append({**prefix,'index_id':index['index_id'],
                            'record_id':observation['record_id'],**detail})
                    tables['reviewed_clinical_event'].append({**prefix,**observation})
        if type(scope.get('expected_index_count')) is not int or index_count!=scope['expected_index_count']:
            raise ValueError(f'Original source count does not match the reviewed index count for {panel}')
        tables['reviewed_clinical_scope'].append({**prefix,'as_of':window[1],'window_start':window[0],
            'index_count':index_count,'coverage_record_id':coverage.id,'policy_record_id':policy.id,'policy_version':spec['version']})
    return tables
