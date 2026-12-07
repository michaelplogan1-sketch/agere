"""Rank observed payments within the named payer's actual patient-months using two independent calculations."""
from collections import defaultdict
import re

from . import aco, scoped_analytics

CONTRACT=('Named payer medical spending on current, counted, final-paid medical claims in the requested service-date '
          'period. The member must be attributed to the named payer in that same service month, and the named payer '
          'must have paid the claim. Count people with claims and unknown paid amounts. Rank people by known paid '
          'cents descending, using patient ID to break ties at the requested ordinal. Show people, claims, dollars, '
          'and the highest-paid group’s dollars and share of known payments. No clinical or facility subset.')

NUMBERS={'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8,'nine':9,'ten':10,
         'fifteen':15,'twenty':20,'fifty':50,'hundred':100}

def applicable(question):
    return (re.search(r'\b(?:claim|claims|medical spend)\b',question,re.I)
            and re.search(r'highest[- ]paid|top[- ]',question,re.I) and re.search(r'attribut',question,re.I))

def proposed(question,db):
    q=question.casefold();period=scoped_analytics.calendar_period(q);payers=aco.observed_payers(q,db)
    match=re.search(r'\btop[- ]+(\d+|[a-z]+)|\b(\d+|[a-z]+) highest[- ]paid',q)
    if not (period and len(payers)==1 and match and 'current' in q and 'counted' in q and
            re.search('final[- ]paid',q) and 'service month' in q):
        return None
    token=next(g for g in match.groups() if g)
    limit=int(token) if token.isdigit() else NUMBERS.get(token,0)
    if not 0<limit<=200 or re.search(r'all payers|any payer|across payers|regardless of payer|including ties',q):
        return None
    return dict(payer=payers[0],start=period[0],end=period[1],limit=limit)

def vocabulary(plan,db):
    return {'medical_claims':'The registered ask_member_medical_claim view matches patient, service month and paying payer. Pharmacy and other payers are outside this measure.'}

def execute(question,plan,db):
    # A NULL payment never contributes to the dollar sum; it remains an explicitly counted claim.
    sql="""SELECT patient_id,count(*) AS claims,count(paid_cents) AS known_claims,sum(paid_cents) AS known_cents
           FROM ask_member_medical_claim WHERE attribution_payer_id=:payer
           AND service_from BETWEEN :start AND :end AND version_status='current'
           AND counts_in_metrics=1 AND final_status='paid' GROUP BY patient_id"""
    view={p:(count,known,cents) for p,count,known,cents in db.execute(sql,plan)}
    # Reconstruct eligibility from the two original feeds; do not validate the governed view against itself.
    months=set(db.execute('SELECT patient_id,substr(month,1,7) FROM member_month WHERE payer_id=:payer',plan))
    source=defaultdict(list);ids=set()
    for patient,rid,day,version,counted,status,cents in db.execute(
            'SELECT patient_id,payer_claim_id,service_from,version_status,counts_in_metrics,final_status,paid_cents '
            'FROM payer_claim WHERE payer_id=:payer AND service_from BETWEEN :start AND :end',plan):
        if (patient,day[:7]) not in months or version!='current' or counted!=1 or status!='paid':continue
        if rid is None or rid in ids:raise ValueError('Eligible claims require distinct received identifiers')
        ids.add(rid);source[patient].append(cents)
    check={}
    for patient,amounts in source.items():
        observed=[v for v in amounts if v is not None]
        check[patient]=(len(amounts),len(observed),sum(observed) if observed else None)
    if check!=view:raise ValueError('Raw payments and the payer-month relation disagree')
    known=sum(v[2] for v in view.values() if v[2] is not None)
    unknown=sum(n-k for n,k,_ in view.values());ranked=sorted((p for p,v in view.items() if v[2] is not None),key=lambda p:(-view[p][2],p))[:plan['limit']]
    top=sum(view[p][2] for p in ranked);share=100*top/known if known else None
    summary=[dict(people_with_claims=len(view),claims=len(ids),claims_with_unknown_payment=unknown,known_paid_dollars=known/100,
                  people_ranked=len(ranked),ranked_people_paid_dollars=top/100,share_of_known_payments_percent=round(share,2) if share is not None else None)]
    detail=dict(title='Highest-paid people, ranked on known payments under the same payer and service-month definition',
                columns=['rank','patient_id','claim_count','claims_with_unknown_payment','known_paid_dollars'],
                rows=[[i,p,view[p][0],view[p][0]-view[p][1],view[p][2]/100] for i,p in enumerate(ranked,1)])
    text=(f"{len(view)} people had {len(ids):,} eligible medical claims paid by {plan['payer']} while attributed to that payer "
          f"in the claim’s service month. Known payments totaled ${known/100:,.2f}. {unknown} claims had an unknown payment. "
          f"The {len(ranked)} highest-paid people with known payments accounted for ${top/100:,.2f}, "
          + (f"{share:.2f}% of known payments." if share is not None else "with no defined percentage because the known total is zero."))
    return summary,text,[detail]
