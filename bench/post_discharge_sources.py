"""Independent, synthetic timelines for qualifying the cross-record workflow."""
import base64
from collections import defaultdict
import json

SITES=(
    ('teaching','TimberTeaching','2043-05','metformin',69.2,61.4,True,False),
    ('unseen-a','GroveHoldout','2045-09','lisinopril',78.4,73.2,False,True),
    ('unseen-b','HarborHoldout','2046-02','atorvastatin',57.8,62.1,True,True),
)

ROLES=('physician','patient','nurse','care manager')


def make(root, site):
    label,org,month,drug,v0,v1,completion,ndjson=site
    base=org.casefold()
    day=lambda n:f'{month}-{n:02d}'
    path=root/'fhir_bulk'/org/month
    path.mkdir(parents=True)
    names={key:f'{base}-{key}' for key in ('stay','order','observation','referral','note','booked','held',
                                            'given','visit','other-order','other-admin')}
    subject={'reference':'Patient/'+base}
    resources=defaultdict(list)
    resources[2].append({'resourceType':'Patient','id':base,'active':True,'birthDate':'1965-04-13',
        'name':[{'text':f'Synthetic {org}', 'family':org,'given':['Synthetic']}],
        'identifier':[{'system':'http://example.org/synthetic-mrn','value':base+'-101'}]})
    resources[6].append({'resourceType':'Encounter','id':names['stay'],'status':'finished','subject':subject,
        'class':{'system':'http://terminology.hl7.org/CodeSystem/v3-ActCode','code':'IMP'},
        'period':{'start':day(3)+'T10:00:00Z','end':day(5)+'T14:30:00Z'},
        'meta':{'lastUpdated':day(6)+'T07:00:00Z'}})
    for key in ('order','other-order'):
        resources[6].append({'resourceType':'MedicationRequest','id':names[key],'status':'active','intent':'order',
            'subject':subject,'encounter':{'reference':'Encounter/'+names['stay']},'authoredOn':day(5)+'T14:00:00Z',
            'medicationCodeableConcept':{'text':drug if key=='order' else 'vitamin D'}})
    def admin(key,order,kind,event,received):
        resources[received].append({'resourceType':'MedicationAdministration','id':names[key],'status':kind,
            'subject':subject,'request':{'reference':'MedicationRequest/'+names[order]},
            'medicationCodeableConcept':{'text':drug if order=='order' else 'vitamin D'},
            'effectiveDateTime':day(event)+'T08:00:00Z','meta':{'lastUpdated':day(received)+'T10:00:00Z'}})
    admin('held','order','not-done',7,10)
    admin('other-admin','other-order','completed',8,10)
    if completion:
        admin('given','order','completed',15,21)
    for version,available,value,kind in ((1,9,v0,'final'),(2,19,v1,'corrected')):
        when=day(available)+'T10:25:00Z'
        resources[available].append({'resourceType':'Observation','id':names['observation'],'subject':subject,
            'status':kind,'meta':{'versionId':str(version),'lastUpdated':when},'issued':when,
            'effectiveDateTime':day(8)+'T08:00:00Z',
            'code':{'text':'eGFR','coding':[{'system':'http://loinc.org','code':'33914-3'}]},
            'identifier':[{'system':'urn:agere:synthetic:accession','value':base+'-egfr'}],
            'category':[{'coding':[{'code':'laboratory'}]}],
            'valueQuantity':{'value':value,'unit':'mL/min/1.73m2','system':'http://unitsofmeasure.org','code':'mL/min/{1.73_m2}'}})
    order_ref={'reference':'ServiceRequest/'+names['referral']}
    resources[6].append({'resourceType':'ServiceRequest','id':names['referral'],'status':'active','intent':'order',
        'subject':subject,'authoredOn':day(5)+'T14:05:00Z','category':[{'text':'Referral'}],
        'code':{'text':'Primary care follow-up'}})
    for version,available,state in ((1,8,'booked'),(2,20,'fulfilled' if completion else 'noshow')):
        resources[available].append({'resourceType':'Appointment','id':names['booked'],'status':state,
            'created':day(8)+'T11:00:00Z','start':day(16)+'T15:00:00Z','end':day(16)+'T15:30:00Z',
            'participant':[{'actor':subject,'status':'accepted'}],'basedOn':[order_ref],
            'meta':{'versionId':str(version),'lastUpdated':day(available)+'T09:00:00Z'}})
    if completion:
        resources[22].append({'resourceType':'Encounter','id':names['visit'],'status':'finished','subject':subject,
            'class':{'system':'http://terminology.hl7.org/CodeSystem/v3-ActCode','code':'AMB'},
            'period':{'start':day(16)+'T15:02:00Z','end':day(16)+'T15:18:00Z'},'basedOn':[order_ref],
            'meta':{'lastUpdated':day(22)+'T10:00:00Z'}})
    sentence=(f'The patient reported taking {drug} after the first pharmacy delivery.' if completion
              else f'The patient told the nurse that they had not started {drug} because the delivery was late.')
    note=base64.b64encode(('The phone number was confirmed. '+sentence).encode()).decode()
    resources[24].append({'resourceType':'DocumentReference','id':names['note'],'status':'current','docStatus':'final',
        'subject':subject,'date':day(24)+'T10:00:00Z','description':'Post-discharge call',
        'context':{'encounter':[{'reference':'Encounter/'+names['stay']}]},
        'type':{'coding':[{'system':'http://loinc.org','code':'34109-9'}]},
        'content':[{'attachment':{'contentType':'text/plain','data':note}}]})
    for available,rows in resources.items():
        stem='Export_'+day(available).replace('-','')
        if ndjson:
            (path/(stem+'.ndjson')).write_text(''.join(json.dumps(row)+'\n' for row in rows))
        else:
            (path/(stem+'.json')).write_text(json.dumps({'resourceType':'Bundle','type':'collection',
                'entry':[{'resource':row} for row in rows]}))
    return {'source':label,'names':names,'month':month,'snapshot':day(27),'drug':drug,'original_value':v0,'current_value':v1,
            'has_completion':completion,'note_text':sentence}


def prompt(spec, role, cutoff, patient):
    ids=spec['names']
    scope=(f"Encounter/{ids['stay']}, MedicationRequest/{ids['order']}, Observation/{ids['observation']}, "
           f"ServiceRequest/{ids['referral']}, and DocumentReference/{ids['note']}")
    asks={
        'physician':'After discharge, was the medication actually given, what changed in the lab, and was the follow-up visit completed?',
        'patient':'Did I actually start the medication, what was the corrected lab result, and did the follow-up appointment happen?',
        'nurse':'Was the dose held or given? Show the original and corrected lab and the documented visit status.',
        'care manager':'Reconcile whether the medication was started, the lab correction, and whether the follow-up visit actually happened.',
    }
    return f'For patient {patient}, using {scope}, as of {cutoff}. {asks[role]} Quote the note and cite exact original records.'
