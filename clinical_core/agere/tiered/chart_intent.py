"""Compile explicit whole-calendar-year chart requests. Every clause must be consumed."""
from datetime import date
import re

# All accepted measures, filters and time windows are interpreted below. An
# unmatched clause goes to the normal open-ended planner, including mixed scopes.
YEAR=r'(?:19|20)\d{2}'
PERIOD=re.compile(r'^(?:for|during|in)\s+(?:my\s+)?('+YEAR+r')(?:\s*(and|through|to|[-–])\s*('+YEAR+r'))?(?:\s+(?:chart\s+)?records?)?\s*[:,]\s*',re.I)
BP=re.compile(r'(?:how (?:did|does) my (?:blood pressure|bp) (?:compare|change)|(?:compare|summari[sz]e|show)(?: me)? my (?:blood pressure|bp)) (?:by (?:calendar )?year|year (?:by|to) year)')
PAIRS=re.compile(r'(?:give|show|include)(?: the)? (?:counts? and (?:means?|averages?)|(?:means?|averages?) and counts?) (?:of|for) (?:complete )?(?:systolic and diastolic|blood pressure|bp) pairs?(?: from the same (?:chart )?observation)?(?:,? including positional readings)?')
ORDERS=re.compile(r'(?:which|what) (?:prescriptions|medications|medicines) were (?:ordered|prescribed)(?: (?:in|during) (?:that year|those (?:two )?years|that period))?(?:,? (?:on (?:what|which) dates|when))?(?:,? and were any (?:stopped|discontinued)(?: or entered in error)?)?')
USE=re.compile(r'(?:can|do|did) (?:those|these|the) (?:orders|prescriptions) (?:tell|show)(?: me)? (?:whether|if) i (?:actually )?took them')

def bind(question,clock,available):
    text=' '.join(question.casefold().split())
    time=PERIOD.match(text)
    if not time:return None
    first=int(time[1]);last=int(time[3] or first)
    if last<first or (time[2]=='and' and last!=first+1):
        return None
    end=date(last,12,31).isoformat()
    if end>clock:return None
    clauses=[s.strip() for s in re.split(r'[?!.]+',text[time.end():]) if s.strip()]
    operations=[]
    for clause in clauses:
        if BP.fullmatch(clause):
            name='paired_measurements'
        elif ORDERS.fullmatch(clause):
            name='prescription_history'
        elif PAIRS.fullmatch(clause) and 'paired_measurements' in operations:
            continue
        elif USE.fullmatch(clause) and 'prescription_history' in operations:
            continue
        else:return None
        if name not in available:return None
        if name not in operations:operations.append(name)
    if not operations:return None
    return {'tool':'compose','params':{'operations':[{'tool':k,'start':date(first,1,1).isoformat(),'end':end} for k in operations]},'uncovered':[]}

