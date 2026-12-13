"""Independent synthetic source deliveries and frozen role-specific answer keys."""
import base64
from collections import defaultdict
import csv
import json

SITES=(
    ('teaching','NorthFenSynthetic','NFS41','2041-04','ab31',0,8100,2300,'snf',20),
    ('unseen-a','GranitePondSynthetic','GPS40','2040-04','eb64',1,9400,4100,'hosp',18),
    ('unseen-b','CopperBaySynthetic','CBS42','2042-09','ae85',0,7500,3100,'rehab',16),
)


def make(root, site):
    label,org,payer,month,hexcode,ndjson,payment,recoup,destination,covered=site
    day=lambda value: f'{month}-{value:02d}'
    folder=root/'fhir_bulk'/org/month
    claims=root/'payers'/f'WH-PAYER-{payer}'/month
    folder.mkdir(parents=True)
    claims.mkdir(parents=True)
    fhir, feeds=defaultdict(list),defaultdict(list)
    member=f'{1+int(hexcode[-1])}DH4KN1JR7{hexcode[-1]}'
    person=org.casefold()+'-person'
    stay=org.casefold()+'-ip'
    patient={'reference':'Patient/'+person}
    root_claim='WHN-CLM-'+hexcode
    replacement=root_claim+'-R'
    fhir[2].append({'resourceType':'Patient','id':person,'active':True,'birthDate':'1958-04-14','gender':'female',
                    'name':[{'text':f'Synthetic {org} patient','family':org,'given':['Synthetic']}],
                    'identifier':[{'system':'http://hl7.org/fhir/sid/us-mbi','value':member,
                                   'type':{'coding':[{'code':'MB'}]}}]})
    start=5
    feeds['ELIGIBILITY',start].append({'member_id':member,'subscriber_id':member,'product':'medicare_ffs',
        'plan_id':'SYN-'+payer,'eff_date':day(start),'term_date':day(start+covered-1),'pcp_npi':'1999999910','pcp_name':org})
    for arrived,discharge,code,version in ((11,10,'home',1),(17,12,destination,2)):
        fhir[arrived].append({'resourceType':'Encounter','id':stay,'status':'finished','subject':patient,
            'class':{'system':'http://terminology.hl7.org/CodeSystem/v3-ActCode','code':'IMP'},
            'period':{'start':day(8)+'T08:00:00Z','end':day(discharge)+'T15:30:00Z'},
            'meta':{'lastUpdated':day(arrived)+'T11:00:00Z','versionId':str(version)},
            'hospitalization':{'dischargeDisposition':{'coding':[{'code':code}]}}})
    plan=f'The {org} team requested a phone follow-up within five days.'
    qualifier='The follow-up appointment had not yet been booked.'
    if ndjson:
        plan='The discharge nurse requested a follow-up visit within three days.'
        qualifier='The follow-up office had not confirmed an appointment.'
    note=stay+'-summary'
    body=base64.b64encode(('The patient has the contact information. '+plan+' '+qualifier).encode()).decode()
    fhir[13].append({'resourceType':'DocumentReference','id':note,'subject':patient,'status':'current','docStatus':'final',
        'description':'Discharge summary','date':day(13)+'T11:30:00Z',
        'context':{'encounter':[{'reference':'Encounter/'+stay}]},
        'type':{'coding':[{'system':'http://loinc.org','code':'18842-5'}]},
        'content':[{'attachment':{'contentType':'text/plain','data':body}}]})
    events=((14,root_claim,'denied',0,'1',''),(21,replacement,'paid',payment,'7',root_claim),
            (27,replacement,'recouped',-recoup,'7',root_claim))
    for arrival,key,status,amount,freq,original in events:
        feeds['MEDICAL',arrival].append({'claim_id':key,'claim_line':1,'member_id':member,'payer':payer,
            'claim_type':'I','bill_type':'011'+freq,'from_date':day(8),'to_date':day(12),
            'admit_date':day(8),'discharge_date':day(12),'paid_date':day(arrival), 'dx1':'I509',
            'revenue_code':'0120','billed':12000,'allowed':payment if amount else 0,'paid':amount,
            'member_liability':0,'claim_status':status,'frequency_code':freq,'original_claim_id':original})
    # Unrelated institutional claim for the same person is deliberately present.
    feeds['MEDICAL',20].append({**feeds['MEDICAL',21][0],'claim_id':'WHN-CLM-'+hexcode+'1',
        'from_date':day(2),'to_date':day(3),'admit_date':day(2),'discharge_date':day(3),'paid_date':day(20),
        'paid':190,'frequency_code':'1','original_claim_id':''})
    for n,records in fhir.items():
        fileday=day(n).replace('-','')
        if ndjson:
            (folder/f'Ward_{fileday}.ndjson').write_text(''.join(json.dumps(r)+'\n' for r in records))
        else:
            (folder/f'Ward_{fileday}.json').write_text(json.dumps({'resourceType':'Bundle','type':'collection',
                'entry':[{'resource':row} for row in records]}))
    for (kind,n),lines in feeds.items():
        with (claims/f'{payer}_{kind}_{day(n).replace("-","")}.csv').open('w',newline='') as file:
            writer=csv.DictWriter(file,fieldnames=lines[0]);writer.writeheader();writer.writerows(lines)
    code='Encounter/'+stay
    prompts=(
        ('clinical',12,f'For patient {{patient}}, what does the discharge summary document about follow-up for inpatient stay {code} as of {day(12)}? Cite the exact records.'),
        ('clinical',24,f'Using records received by {day(24)}, give the documented follow-up for patient {{patient}} after hospitalization {code}. Quote the discharge note and cite original records.'),
        ('billing',18,f'For inpatient episode {code} and patient {{patient}}, show the adjudication history for claim {root_claim} and the signed net payer-paid amount as of {day(18)}. Cite the exact records.'),
        ('billing',28,f'For patient {{patient}}, reconcile the billing timeline for hospitalization {code}, payer claim {root_claim}, using records received by {day(28)}. Give net paid dollars and cite source records.'),
        ('actuarial',24,f'For patient {{patient}} and inpatient stay {code}, what is the observed paid contribution per covered member-month for claim {root_claim} as of {day(24)}? Cite the exact records.'),
        ('actuarial',28,f'As of {day(28)}, give the actuarial view of hospitalization {code} for patient {{patient}}, claim {root_claim}. Show signed paid dollars and exposure per covered member-month. Cite exact original records.'),
        ('admin',12,f'For inpatient stay {code} for patient {{patient}} as of {day(12)}, what is the discharge reporting month and destination? Show the completed discharge contribution and cite original records.'),
        ('admin',24,f'Using only records received by {day(24)}, where did patient {{patient}} go at discharge from hospitalization {code}, and which reporting month gets the completed inpatient discharge contribution? Cite exact records.'),
    )
    return {'label':label,'member':member,'source_payer':'WH-PAYER-'+payer,'encounter':code,'note':'DocumentReference/'+note,
            'month':month,'cutoff':day(29),'admission':day(8),'first_discharge':day(10),'final_discharge':day(12),
            'final_destination':destination,'note_lines':[plan,qualifier],'claim':root_claim,'events':events,
            'gross_cents':payment*100,'recoup_cents':recoup*100,'covered_days':covered,'prompts':prompts}
