"""Independent chart operations with source-backed completeness checks."""
from collections import defaultdict
from statistics import mean
from datetime import date
import json
import re

from . import cohort_evidence

TOOLS={
 'paired_measurements':(('measurement',),'Count and average systolic/diastolic BP by year for all same-record, same-time complete pairs in mmHg, including positional readings. Return dates, trend, gaps and small samples.'),
 'prescription_history':(('prescription','record'), 'List all dated prescription orders with source status/reason in the window. Distinguish orders from fills and actual use. An order alone cannot establish the latter.')}
CONTRACT="Each operation takes start,end ISO dates inclusive; null means open boundary. Use only when this date scope and the tool definition match. Do not treat requests about actual fill events as order history if fill records exist."


def period(op,clock):
    first=date.fromisoformat(op['start']).isoformat() if op.get('start') else '0001-01-01'
    last=date.fromisoformat(op['end']).isoformat() if op.get('end') else clock
    if not first<=last<=clock:
        raise ValueError('Date scope not supported')
    return first,last


def paired(db,person,lo,hi):
    # The component's most specific LOINC can encode posture; preserve the source record and timestamp.
    sql="""SELECT event_date,event_time,record_id,concept,loinc,value,unit FROM measurement WHERE patient_id=:pid
        AND event_date BETWEEN :lo AND :hi AND (concept IN ('systolic_bp','diastolic_bp') OR loinc IN
        ('8480-6','8462-4','8461-6','8459-0','8460-8','8455-8','8453-3','8454-1'))
        AND typeof(value) IN ('integer','real') AND coalesce(result_current,1)=1 AND excluded_reason IS NULL
        AND coalesce(value_censor,'') IN ('','=') AND lower(replace(unit,' ','')) IN ('mmhg','mm[hg]')"""
    points=defaultdict(lambda:defaultdict(list))
    records=cohort_evidence.materialize(db,sql,{'pid':person,'lo':lo,'hi':hi},[person])
    for row in records:
        component=row['concept']
        if component not in ('systolic_bp','diastolic_bp'):
            component='systolic_bp' if row['loinc'] in ('8480-6','8461-6','8459-0','8460-8') else 'diastolic_bp'
        points[row['event_date'],row['event_time'],row['record_id']][component].append(row['value'])
    groups=defaultdict(list)
    for (day,_,rid),p in points.items():
        if len(p['systolic_bp'])==len(p['diastolic_bp'])==1:
            groups[day[:4]].append((day,rid,p['systolic_bp'][0],p['diastolic_bp'][0]))
    rows=[]
    for yr,v in sorted(groups.items()):
        days,ids,s,d=zip(*v)
        rows.append({'year':yr,'paired_readings':len(v),'first_date':min(days),'last_date':max(days),'distinct_days':len(set(days)),
                     'mean_systolic':round(mean(s),1),'mean_diastolic':round(mean(d),1),'unit':'mmHg'})
    total=sum(len(g) for g in groups.values())
    if sum(r['paired_readings'] for r in rows)!=total or set(groups)!={r['year'] for r in rows}:
        raise ValueError('Unreconciled observation groups')
    lines=[f"{r['year']}: {r['mean_systolic']:g}/{r['mean_diastolic']:g} mmHg across {r['paired_readings']} readings on {r['distinct_days']} dates." for r in rows]
    if rows:
        lines.insert(0,f"Paired readings span {rows[0]['first_date']} to {rows[-1]['last_date']}.")
    return rows,' '.join(lines) or 'No complete paired reading in the requested period.',{'operation':'paired_measurements','complete':True,'source_pairs':total,'groups':len(rows),'unpaired_or_conflicting_records':len(points)-total}


def orders(db,person,lo,hi):
    # Only a fixed patient-scoped projection can access original FHIR order dispositions.
    sql="""SELECT m.record_id,m.event_date,m.drug_name,m.status,
      CASE WHEN json_valid(r.payload) THEN json_extract(r.payload,'$.statusReason') END
      FROM medication m JOIN record r ON m.record_id=r.record_id AND m.patient_id=r.patient_id
      WHERE m.patient_id=? AND m.source_stream='prescriptions' AND m.event_date BETWEEN ? AND ? ORDER BY m.event_date,m.record_id"""
    records=db.execute(sql,(person,lo,hi)).fetchall()
    ids=[r[0] for r in records]
    if len(ids)!=len(set(ids)):
        raise ValueError('Ambiguous order identity')
    rows=[]
    for rid,when,name,status,reason in records:
        why=json.loads(reason) if reason else {}
        label=why.get('text') or next((c.get('display') for c in why.get('coding',[]) if c.get('display')),None)
        rows.append({'source':rid,'order_date':when,'medication':name,'status':status,'source_reason':label})
    expected={r[0] for r in db.execute("SELECT record_id FROM record WHERE patient_id=? AND stream='prescriptions' AND event_date BETWEEN ? AND ?",(person,lo,hi))}
    if set(ids)!=expected:
        raise ValueError('Missing original order disposition')
    lines=[f"{r['order_date']} — {r['medication']} ({r['status'] or 'status unknown'}"+(f", {r['source_reason']}" if r['source_reason'] else '')+').' for r in rows]
    return rows,' '.join(lines) or 'No dated orders in this period.',{'operation':'prescription_history','complete':True,'original_records':len(expected),'delivered':len(rows)}


def compose(db,question,person,clock,operations,available):
    if not isinstance(operations,list) or not operations or len(operations)>len(TOOLS):
        raise ValueError('Invalid chart plan')
    names=[item['tool'] for item in operations]
    if len(names)!=len(set(names)) or any(n not in available for n in names):
        raise ValueError('Unsupported chart operation')
    tables=[];checks=[];headlines=[]
    for item in operations:
        name=item['tool'];lo,hi=period(item,clock)
        result,headline,check=(paired if name=='paired_measurements' else orders)(db,person,lo,hi)
        checks.append(check);headlines.append(headline)
        if result:
            cols=list(result[0]); tables.append({'title':'Blood pressure by year' if name=='paired_measurements' else 'Dated medication orders',
                'columns':cols,'rows':[[r[k] for k in cols] for r in result]})
        if (name=='paired_measurements' and not re.search(r'\bpairs?\b|\bpaired\b|same (?:source |chart )?(?:observation|record|timestamp)',question,re.I)
                and {'name','result_status'} <= {r[1] for r in db.execute('PRAGMA table_info(measurement)')}):
            # A series of values can include an unpaired systolic or diastolic
            # component. Native labels preserve posture and the standard series.
            sql="""SELECT substr(event_date,1,4) AS year,name AS recorded_measurement,
                count(*) AS current_final_readings,round(avg(value),1) AS mean_mmHg,
                min(event_date) AS first_date,max(event_date) AS last_date
                FROM measurement WHERE patient_id=:pid AND event_date BETWEEN :lo AND :hi
                AND (concept IN ('systolic_bp','diastolic_bp') OR loinc IN
                ('8480-6','8462-4','8461-6','8459-0','8460-8','8455-8','8453-3','8454-1'))
                AND result_current=1 AND lower(result_status) IN ('final','corrected','amended')
                AND excluded_reason IS NULL AND coalesce(value_censor,'') IN ('','=')
                AND typeof(value) IN ('integer','real') AND lower(replace(unit,' ','')) IN ('mmhg','mm[hg]')
                GROUP BY substr(event_date,1,4),name ORDER BY year,recorded_measurement"""
            observed=cohort_evidence.materialize(db,sql,{'pid':person,'lo':lo,'hi':hi},[person])
            if observed:
                cols=list(observed[0])
                tables.append({'title':'Each recorded blood pressure component by year, including unpaired readings',
                               'columns':cols,'rows':[[r[c] for c in cols] for r in observed]})
                if result:
                    # The patient asked for independently recorded measures. Preserve the source
                    # calculations while displaying a single, consistently defined count and mean.
                    del tables[-2]
                headlines[-1]=('The annual table gives the count and mean in mmHg for each source measurement label, '
                               'including years with only one component. Sitting, standing and supine readings have separate labels.')
                for label in ('Systolic blood pressure','Diastolic blood pressure'):
                    series=[r for r in observed if str(r['recorded_measurement']).casefold()==label.casefold()]
                    if len(series)>1:
                        first,last=series[0],series[-1]
                        direction=('fell' if last['mean_mmHg']<first['mean_mmHg'] else 'rose' if last['mean_mmHg']>first['mean_mmHg'] else 'was unchanged')
                        headlines[-1]+=f" {label} {direction} from a mean of {first['mean_mmHg']:g} mmHg in {first['year']} to {last['mean_mmHg']:g} mmHg in {last['year']}."
                headlines[-1]+=' Counts differ by year, so this comparison is tentative and cannot establish a sustained change between readings.'
    limits=[]
    if 'paired_measurements' in names:limits.append('Observation counts can cluster on one date. The averages describe the recorded readings.')
    if 'prescription_history' in names:limits.append('An order records a prescribing decision. It does not establish dispensing, actual use or a drug effect. Entries marked entered-in-error are excluded from therapy history.')
    return {'question':question,'route':'tiered_core','answer':{'status':'answered','headline':' '.join(headlines+limits),'answer_type':'table','table':[],
        'evidence_tables':tables,'facts':{'completeness_checks':checks},'limitations':limits,'sources':[],'grounding':names},
        'planner_receipt':{'route':'tiered_core','final_tier':'composed_chart','steps':[],'operators':names,'completeness_checks':checks},
        'workflow':[],'results':[],'graph':{'interpretation':question,'coverage':'supported_observation','unmet_requirements':[],'nodes':[]},
        'tiered_core':{'final_tier':'composed_chart','escalations':[]}}
