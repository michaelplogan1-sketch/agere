"""Pre-appointment source features and explicit terminal disposition labels."""
from datetime import date
from hashlib import file_digest, sha256
import json
from pathlib import Path

from ...contracts import digest
from . import appointment_followthrough as followthrough


CONTRACT='received_appointment_disposition'
PROFILE='received_booking_metadata'


def prepare(stack):
    meta,rows=followthrough.load_rows(stack)
    features,targets,timing=[],[],{}
    definition=followthrough.identity()
    for row in rows:
        patient=row['patient_id']
        index=row['index']
        recorded=row['recorded_label']
        cutoff=row['decision']['feature_cutoff'] if row['decision'] else None
        evidence={source['record_id']:source for source in row['sources']}
        refs=index['record_ids'] if index else []
        values={}
        reasons=[]
        if index:
            scheduled=date.fromisoformat(index['scheduled_date'])
            received=date.fromisoformat(cutoff)
            if scheduled<=received or any(evidence[rid]['available_date']!=cutoff for rid in refs):
                raise ValueError('Booking source is outside its pre-appointment feature clock')
            values={'lead_days':(scheduled-received).days,'weekday':scheduled.strftime('%a'),
                    'booking_source':index['source_identity'][0]}
        else:
            reasons.append('no_bound_received_booking')
        if recorded is None:
            reasons.append(row['status'])
        if recorded is not None:
            terminal=row['terminal_record_ids']
            if not terminal or not row['calendar_mature'] or any(evidence[r]['available_date']<=cutoff for r in terminal):
                raise ValueError('Recorded appointment outcome crosses the feature cutoff')
            timing[patient]={'feature_record_ids':refs,'label_record_ids':terminal,'feature_cutoff':cutoff}
        key=digest([definition,patient,index])
        features.append(dict(patient_id=patient,baseline_receipt_id=key,feature_cutoff=cutoff,values=values,
                             source_template_families=[],household_groups=[],input_record_ids=refs))
        endpoint=digest([patient,row['status'],row['terminal_record_ids'],row['window']])
        targets.append(dict(patient_id=patient,baseline_receipt_id=key,clinical_label=None,recorded_label=recorded,
            outcome_receipt_id=endpoint,qualification=dict(patient_id=patient,baseline_receipt_id=key,
                recorded_label=recorded,timing_eligible_observed_target=not reasons,exclusion_reasons=reasons)))
    source={'snapshot':meta['snapshot'],'source_digest':meta['source_digest'],
            'code':digest([definition,sha256(Path(__file__).read_bytes()).hexdigest()])}
    return {'identity':digest([source,features,targets,timing]),'source_identity':source,
            'features':features,'targets':targets,'timing':timing}


def export_dataset(stack,output):
    output=Path(output)
    evidence=prepare(stack)
    output.mkdir(parents=True,exist_ok=False)
    files={}
    for name in ('features','targets'):
        path=output/(name+'.jsonl')
        with path.open('x') as stream:
            for row in evidence[name]:
                stream.write(json.dumps(row,allow_nan=False)+'\n')
        with path.open('rb') as stream:
            files[path.name]=file_digest(stream,'sha256').hexdigest()
    manifest={'synthetic':True,'identity':evidence['identity'],'source_identity':evidence['source_identity'],
              'profile':{'id':PROFILE},'files':files}
    (output/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    return manifest
