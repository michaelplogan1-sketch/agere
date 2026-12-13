"""Synthetic independent deliveries and natural Ask prompts for release transfer."""
import base64
from collections import defaultdict
import csv
import json


SITES = (
    ('HarborviewTest', 'HVT41', '2041-03', 'harbor', 'metformin', '860975', '00378395401', 0),
    ('JuniperTest', 'JPT37', '2037-11', 'juniper', 'lisinopril', '314076', '00071101323', 2),
)


def make(root, site):
    org, payer, month, prefix, drug, rxnorm, ndc, shift = site
    day = lambda value: f'{month}-{value + shift:02d}'
    chart_dir = root/'fhir_bulk'/org/month
    payer_dir = root/'payers'/f'WH-PAYER-{payer}'/month
    chart_dir.mkdir(parents=True)
    payer_dir.mkdir(parents=True)
    fhir, feeds = defaultdict(list), defaultdict(list)
    people, notes, referrals = {}, {}, {}
    prefix_num = '7KM6' if shift else '4JN8'
    for number in range(1,7):
        tag = f'{prefix}-{number}'
        patient = {'reference':f'Patient/{tag}'}
        mbi = f'{number}DG8KF{prefix_num}{number}'
        people[number] = mbi
        fhir[2].append({'resourceType':'Patient','id':tag,'active':True,'birthDate':'1968-06-12',
            'name':[{'text':f'Synthetic {org} {number}'}],
            'identifier':[{'system':'http://hl7.org/fhir/sid/us-mbi','value':mbi,'type':{'coding':[{'code':'MB'}]}}]})
        feeds['ELIGIBILITY',2].append({'member_id':mbi,'subscriber_id':mbi,'product':'medicare_ffs',
            'plan_id':f'SYN-{payer}','pcp_npi':'1999999910','pcp_name':org,'eff_date':day(1),'term_date':''})
        if number <= 4:
            text=(
                f'The patient has not started {drug} because the delivery was sent to the old address.',
                f'The patient reports taking {drug} and needs help affording the next refill.',
                f'The patient reports taking {drug} daily and says the new pharmacy has it in stock.',
                f'The patient could not say whether they had taken any {drug}.',
            )[number-1]
            notes[number]=(f'DocumentReference/{tag}-phone',text)
            fhir[3].append({'resourceType':'MedicationRequest','id':f'{tag}-order','subject':patient,
                'status':'active','intent':'order','authoredOn':day(3)+'T10:16:00Z',
                'medicationCodeableConcept':{'text':drug,'coding':[
                    {'system':'http://www.nlm.nih.gov/research/umls/rxnorm','code':rxnorm,'display':drug}]}})
            content=base64.b64encode(f'Identity confirmed. {text} The patient uses a home BP cuff.'.encode()).decode()
            fhir[7].append({'resourceType':'DocumentReference','id':f'{tag}-phone','subject':patient,
                'status':'current','docStatus':'final','description':'Telephone medication follow-up',
                'date':day(7)+'T10:48:00Z','type':{'coding':[{'code':'34109-9'}]},
                'content':[{'attachment':{'contentType':'text/plain','data':content}}]})
        else:
            specialty = 'endocrinology' if number == 5 else 'neurology'
            r, a, v = f'{tag}-consult', f'{tag}-appt', f'{tag}-visit'
            referrals[number] = {'specialty':specialty,'order':f'ServiceRequest/{r}',
                                  'appointment':f'Appointment/{a}','encounter':f'Encounter/{v}'}
            based_on = [{'reference':f'ServiceRequest/{r}'}]
            fhir[5].append({'resourceType':'ServiceRequest','id':r,'subject':patient,'status':'active',
                'intent':'order','authoredOn':day(5)+'T08:15:00Z','category':[{'text':'Referral'}],
                'code':{'text':f'{specialty.title()} consultation'}})
            fhir[6].append({'resourceType':'Appointment','id':a,'status':'booked','created':day(6)+'T12:30:00Z',
                'start':day(13)+'T15:00:00Z','end':day(13)+'T15:20:00Z',
                'participant':[{'actor':patient,'status':'accepted'}],'basedOn':based_on,
                'meta':{'versionId':'1','lastUpdated':day(6)+'T12:30:00Z'}})
            if number == 5:
                fhir[18].append({'resourceType':'Encounter','id':v,'subject':patient,'status':'finished',
                    'period':{'start':day(13)+'T15:00:00Z','end':day(13)+'T15:15:00Z'},
                    'basedOn':based_on,'meta':{'lastUpdated':day(18)+'T10:30:00Z'},
                    'class':{'system':'http://terminology.hl7.org/CodeSystem/v3-ActCode','code':'AMB'}})

    def pharmacy(person, number, fill, arrival, status='paid', medicine=drug):
        key=f'WHN-RXC-{"eb" if shift else "cd"}{number}'
        feeds['PHARMACY',arrival].append({'claim_id':key,'member_id':people[person],
            'fill_date':day(fill),'ndc':ndc if medicine==drug else '00000000002','drug_name':medicine,
            'quantity':30,'days_supply':30,'fill_number':1,'prescriber_npi':'1999999910',
            'pharmacy_npi':'1999999928','rx_number':number,'status':status,
            'plan_paid':-42 if status=='reversed' else 42,'member_paid':0,'payer':payer,'file_variant':'commercial'})
        return (key,status)

    late = pharmacy(1,'81',11,20)
    original = pharmacy(2,'82',10,12)
    reversal = pharmacy(2,'82',16,22,'reversed')
    first = pharmacy(3,'83',9,11)
    undo = pharmacy(3,'83',14,17,'reversed')
    replacement = pharmacy(3,'84',21,24)
    pharmacy(4,'85',11,13,medicine='vitamin D')
    pharmacy(4,'86',2,9)

    def medical(person, number, service, availability):
        key=f'{prefix.upper()}-MED-{number}'
        feeds['MEDICAL',availability].append({'claim_id':key,'claim_line':1,'member_id':people[person],
            'claim_type':'professional','place_of_service':'11','from_date':day(service),'to_date':day(service),
            'paid_date':day(availability),'dx1':'E119','procedure_code':'99213','units':1,'billed':130,
            'allowed':80,'paid':80,'member_liability':0,'claim_status':'paid','frequency_code':'1','original_claim_id':''})
        return key

    header = medical(5,'A',13,15)
    second = medical(5,'B',14,24)
    never_attended = medical(6,'C',13,19)
    medical(5,'OUT',3,10)
    for date, records in fhir.items():
        tag=day(date).replace('-','')
        if shift:
            (chart_dir/f'Clinical_{tag}.ndjson').write_text(''.join(json.dumps(row)+'\n' for row in records))
        else:
            (chart_dir/f'Clinical_{tag}.json').write_text(json.dumps({'resourceType':'Bundle','type':'collection',
                'entry':[{'resource':row} for row in records]}))
    for (stream,date), rows in feeds.items():
        with (payer_dir/f'{payer}_{stream}_{day(date).replace("-","")}.csv').open('w',newline='') as file:
            out=csv.DictWriter(file,fieldnames=rows[0])
            out.writeheader()
            out.writerows(rows)

    questions=[]
    medication_cases=(
        (('S001',(1,),18,15,((0,()),)), ('S002',(1,),21,15,((1,(late,)),)),
         ('S003',(2,),19,15,((1,(original,)),)), ('S004',(2,),23,15,((0,(original,reversal)),)))
        if not shift else
        (('S005',(3,),25,23,((1,(first,undo,replacement)),)), ('S006',(4,),23,22,((0,()),)),
         ('S007',(1,2),25,15,((1,(late,)),(0,(original,reversal)))), ('S008',(3,),24,15,((0,(first,undo)),)))
    )
    for old, members, as_of, end, expected in medication_cases:
        named=' and '.join(f'{{p{n}}}' for n in members)
        person='patients' if len(members)>1 else 'patient'
        if not shift:
            q=(f'For {person} {named}, how many paid fills for {drug} remain once reversals are applied? '
               f'Use fill dates {day(5)} to {day(end)} and only records on file by {day(as_of)}. '
               f'What did the phone note document about taking {drug}? Link to the exact source records.')
        else:
            q=(f'Using only records received through {day(as_of)}, tally the net paid fills for {drug} after linked reversals '
               f'for {person} {named} with dispensing dates between {day(5)} and {day(end)}. '
               f'Quote what the chart documents about taking {drug}. Give the original record IDs.')
        questions.append({'id':old,'kind':'medication','question':q,'cutoff':day(as_of),'start':day(5),'end':day(end),
            'members':list(members),'expected':dict(zip(members,expected))})

    for offset, number in enumerate((1,2) if not shift else (3,4)):
        old=f'T{9+offset+2*bool(shift):03d}'
        q=(f'Can you tell me what the clinical note recorded about whether patient {{p{number}}} '
           f'had started taking {drug} using only records on hand by {day(23)}? Cite the original chart note.')
        if shift:
            q=(f'For patient {{p{number}}}, as of {day(23)}, give the exact wording from the note about '
               f'taking {drug}. Include the exact note ID.')
        questions.append({'id':old,'kind':'note','question':q,'cutoff':day(23),'members':[number]})

    referral_cases=((5,16,[header],False),(5,21,[header],True),
                    (5,25,[header,second],True),(6,25,[never_attended],False))
    for offset,(number,as_of,claims,attended) in enumerate(referral_cases,13):
        name=referrals[number]['specialty']
        if not shift:
            q=(f'For patient {{p{number}}}, did the {name} referral visit actually take place as of {day(as_of)}? '
               f'How many medical claim headers were on file for service dates {day(8)} to {day(15)}? '
               'Link to the original source records.')
        else:
            q=(f'With records received by {day(as_of)}, was the referral to {name} completed for patient {{p{number}}}? '
               f'Separately tally the received claim headers for dates of service between {day(8)} and {day(15)}. '
               'Give the exact source record IDs.')
        questions.append({'id':f'{"T" if shift else "S"}{offset:03d}','kind':'referral','question':q,
            'cutoff':day(as_of),'start':day(8),'end':day(15),'members':[number],'claims':claims,'attended':attended})
    return {'people':people,'notes':notes,'referrals':referrals,'questions':questions,
            'drug':drug,'as_of':day(27)}
