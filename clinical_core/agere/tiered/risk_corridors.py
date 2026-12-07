"""Apply published marginal corridor terms to a fully specified scenario."""
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re

from ..clinical import ask_context, programs
from . import primary_findings


MONEY=r'\$(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?'
SCENARIO=re.compile(
    rf'for (?P<program>ACO REACH) (?P<variant>Global|Professional) (?:in|for) (?P<year>20\d{{2}}), '
    rf'apply (?:the )?risk corridors to (?:gross )?(?P<direction>savings|losses) of (?P<gross>{MONEY}) '
    rf'against an adjusted benchmark of (?P<benchmark>{MONEY})'
    r'(?:[?.] cite (?:the )?exact (?:source|contract) (?:clause|table))?',re.I)
CENT=Decimal('1')
OP='published_risk_corridor'


def _cents(text):
    return Decimal(text[1:].replace(',',''))*100


def _rounded(value):
    return int(value.quantize(CENT,rounding=ROUND_HALF_UP))


def scenario(benchmark,gross,terms):
    if benchmark<=0:
        raise ValueError('An adjusted benchmark above zero is required')
    if gross>benchmark:
        raise ValueError('Gross savings cannot exceed the adjusted benchmark when expenditures are nonnegative')
    rows=[]
    total=Decimal(0)
    for index,band in enumerate(terms,1):
        lower=benchmark*Decimal(str(band['from']))
        upper=benchmark*Decimal(str(band['to'])) if band['to'] is not None else abs(gross)
        portion=max(Decimal(0),min(abs(gross),upper)-lower)
        rate=Decimal(str(band['rate']))
        share=portion*rate*(1 if gross>=0 else -1)
        total+=share
        rows.append({'corridor':index,'from_percent':float(Decimal(str(band['from']))*100),
                     'through_percent':float(Decimal(str(band['to']))*100) if band['to'] is not None else None,
                     'share_percent':float(rate*100),'gross_band_cents':format(portion,'f'),
                     'unrounded_aco_share_cents':format(share,'f')})
    return _rounded(total),rows


def answer(question):
    text=' '.join(question.strip().rstrip('?.').split())
    match=SCENARIO.fullmatch(text)
    if match is None:
        return None
    year=int(match['year'])
    variant=match['variant'].capitalize()
    scope={'program':'aco_reach','variant':variant,'year':year}
    try:
        terms=programs.resolve(scope['program'],year=year,variant=variant)
        citations=programs.sources(terms,{'corridors'})
        if len(citations)!=1 or citations[0]['applies_to']!=f'PY{year}':
            raise ValueError('A single official risk-corridor table for this performance year is required')
        with localcontext() as context:
            context.prec=max(context.prec,len(match['benchmark']),len(match['gross']))+10
            benchmark=_cents(match['benchmark'])
            gross=_cents(match['gross'])*(1 if match['direction'].lower()=='savings' else -1)
            shared,rows=scenario(benchmark,gross,programs.value(terms,'corridors'))
    except ValueError as exc:
        reason=str(exc)
        return primary_findings.deliver(question,None,OP,{},None,reason,[],
                                       'Published program risk corridors',unmet=(reason,))
    cites=[{**ref,'record_id':ref['id']} for ref in citations]
    for row in rows:
        row['clause_record_id']=cites[0]['record_id']
    facts={'program_year':year,'risk_option':variant,'adjusted_benchmark_cents':int(benchmark),
           'gross_savings_or_loss_cents':int(gross),'aco_share_before_other_settlement_adjustments_cents':shared,
           'actual_payment_established':False,'rulebook_digest':programs.document_digest(terms['doc'])}
    direction='shared savings' if shared>=0 else 'shared losses'
    headline=(f'The {year} {variant} corridors yield ${abs(shared)//100:,}.{abs(shared)%100:02} in ACO {direction} '
              'before sequestration and other settlement adjustments.')
    method='Published year-specific marginal corridors on the supplied adjusted benchmark'
    result=primary_findings.deliver(question,None,OP,facts,None,headline,[],method,rows=rows)
    result['answer'].update(facts=facts,sources=cites)
    ids=[ref['record_id'] for ref in cites]
    result['planner_receipt']['evidence_checklist']=ask_context.evidence_checklist(OP,scope,[
        {'id':'rule','request':'Exact performance-year risk corridor table','kind':'source','status':'confirmed','evidence_ids':ids},
        {'id':'inputs','request':'Supplied adjusted benchmark and gross savings or losses','kind':'source','status':'confirmed',
         'evidence_ids':[],'finding':{'benchmark_cents':facts['adjusted_benchmark_cents'],'gross_cents':facts['gross_savings_or_loss_cents']}},
        {'id':'share','request':'Marginal ACO share before other settlement adjustments','kind':'computation',
         'status':'confirmed','finding':shared,'evidence_ids':ids},
    ])
    return result
