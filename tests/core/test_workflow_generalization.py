"""Exhaustive small state spaces. These are invariants, not clinical questions."""
from itertools import permutations, product
import os
from pathlib import Path
from statistics import mean, median
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

from clinical_core.agere.clinical import transfer
from clinical_core.agere.tiered import derived, evidence_first as ef
from tools.learning_loop.transfer_lessons import build


class Generalization(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)/'snapshot'
        build(directory)
        self.enterContext(mock.patch.dict(os.environ,AGERE_TRAINING_DIR=str(directory),
                           AGERE_BOTTLED='on',AGERE_RECURSIVE_IMPROVEMENT='on'))

    def test_unseen_clause_orders_and_changed_readings(self):
        lessons = [('arithmetic average','mean',mean), ('middle value by rank','median',median),
                   ('peak-to-trough span','range',lambda v: max(v)-min(v))]
        for size in (2,3):
            for terms in permutations(lessons,size):
                q='What were the '+' and the '.join(t[0] for t in terms)+' for pressure?'
                plan=transfer.bind('series',transfer.template(q,'pressure'))
                self.assertEqual('clause',plan.method)
                self.assertEqual(tuple(t[1] for t in terms),plan.operators)
                for x in product((-5,0,3,8),repeat=4):
                    for op, (_,_,reference) in zip(plan.operators,terms):
                        self.assertAlmostEqual(reference(x),derived.numeric(op,x))

    def test_terminal_and_persistent_status_are_different(self):
        def facts(patient,history):
            for step,flag in enumerate(history):
                day=f'2030-04-0{step+1}'
                row=SimpleNamespace(day=day,body={'patient_id':patient})
                text='Placement status: '+('active.' if flag else 'expired.')
                yield ef.Fact(row,'note','text',text,patient+day,'Review',text)

        for flags in product((True,False),repeat=8):
            a,b=flags[:4],flags[4:]
            original=[*facts('one',a), *facts('two',b)]
            for records in (original,original[::-1],original[1::2]+original[::2]):
                for phrase,want in [('finished with active placement',int(a[-1])+int(b[-1])),
                                    ('maintained active placement throughout',int(all(a))+int(all(b)))]:
                    result=derived.choose('How many patients '+phrase+'?',records,True)
                    if not any(flags):
                        # Open vocabulary. Do not infer that a term never observed
                        # in the feed is a defined negative status.
                        self.assertIsNone(result)
                        continue
                    program,ids,text,details=result
                    self.assertEqual('clause',program.method)
                    self.assertEqual(len(ids),8)
                    self.assertIn(f'= {want} of 2 people.',text)

    def test_unlearned_modifiers_never_disappear(self):
        for qualifier in (' before discharge',' without trauma',' per visit',' on weekdays',
                          ' except on admission',' ignoring zero',' in Oregon',' for infants',
                          ' by hospital',' for the prior cohort',' if signed'):
            text=transfer.template('Give me both extremes for pressure'+qualifier,'pressure')
            self.assertIsNone(transfer.bind('series',text))
            text=transfer.template('Give me the middle value by rank for pressure'+qualifier,'pressure')
            self.assertIsNone(transfer.bind('series',text))
