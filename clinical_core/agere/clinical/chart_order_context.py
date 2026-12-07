"""Keep the source disposition with a dated prescription mentioned in a patient answer."""
from contextlib import closing
from datetime import date
import json
import re
import sqlite3


def words(value):
    return ' '.join(re.findall(r'[^\W_]+',str(value).casefold()))


def add_order_context(chart, patient, delivered):
    if delivered.get('status') not in ('answered','partial'):
        return
    # Match in an individual sentence, bullet or table row. A medicine and date
    # in distant parts of a chart answer need not refer to the same order.
    passages=re.split(r'\n+|\s+-\s+|(?<=[.!?])\s+',delivered.get('answer') or '')
    passages.extend(' '.join(str(v) for v in row.values()) for row in delivered.get('rows') or [] if isinstance(row,dict))
    for table in delivered.get('evidence_tables') or []:
        passages.extend(' '.join(map(str,row)) for row in table.get('rows',[]))
    passages=[words(p) for p in passages if p and re.search(r'\d',p)]
    if not passages:
        return
    with closing(sqlite3.connect(chart.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        fields={r[1] for r in db.execute('PRAGMA table_info(record)')}
        if not {'record_id','payload','stream','patient_id'}<=fields:
            return
        rows=db.execute("""SELECT record_id,json_extract(payload,'$.authoredOn'),json_extract(payload,'$.status'),
            json_extract(payload,'$.statusReason'),json_extract(payload,'$.medicationCodeableConcept'),
            json_extract(payload,'$.medicationReference.display')
            FROM record WHERE patient_id=? AND stream='prescriptions' AND json_valid(payload)
            AND json_extract(payload,'$.resourceType')='MedicationRequest'
            AND json_extract(payload,'$.status') IN ('entered-in-error','stopped','cancelled','on-hold')
            ORDER BY event_date,record_id""",(patient,))
        found=[]
        for rid,authored,status,reason,concept,ref_display in rows:
            try:
                day=date.fromisoformat((authored or '')[:10])
            except ValueError:
                continue
            med=json.loads(concept or '{}')
            labels=[v for v in [med.get('text'),ref_display,*[c.get('display') for c in med.get('coding',[])]] if v]
            if not labels:
                continue
            names={words(v.split(' (')[0]) for v in labels}
            dates={words(day.isoformat()),words(f'{day:%B} {day.day}, {day.year}'),words(f'{day:%b} {day.day}, {day.year}')}
            if not any(' '+words(rid)+' ' in ' '+p+' ' or
                       (any(' '+d+' ' in ' '+p+' ' for d in dates) and
                        any(len(n)>=3 and ' '+n+' ' in ' '+p+' ' for n in names)) for p in passages):
                continue
            why=json.loads(reason or '{}')
            detail=why.get('text') or next((c['display'] for c in why.get('coding',[]) if c.get('display')),None)
            found.append([day.isoformat(),labels[0],status,detail,rid])
    if found:
        lines=[f"{name.split(' (')[0]} ({dt}) was marked {status}"+(f' — “{why}”.' if why else '.') for dt,name,status,why,_ in found]
        delivered['answer']=(delivered.get('answer') or '')+'\n\nOrder status in the source chart: '+' '.join(lines)
        delivered.setdefault('evidence_tables',[]).append({'title':'Source order status','columns':['Order date','Medication','Status','Documented reason','Source record'],'rows':found})
        delivered.setdefault('execution_path',[]).append('Checked dated medication mentions against the original prescription orders')
