"""Build a fresh, isolated workflow-memory.sqlite3 from synthetic examples.

Run with python -m tools.learning_loop.transfer_lessons DESTINATION.
The destination must be new. This creates an offline artifact only. No live
store, model, release manifest or provider configuration is modified.
"""
import argparse
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import statistics
from unittest.mock import patch

from clinical_core.agere.clinical import transfer


def build(directory):
    """Infer each reduction from reference outputs on two distinct inputs."""
    numbers = [[2,12,6,4], [7,1,13,3,6]]
    runs = [
        ['000','100','100','001','001','001','111','010','101','011'],
        ['001','000','111','111','000','001','010','100','100','001','001','011'],
    ]
    histories = [[[char == '1' for char in row] for row in batch] for batch in runs]

    def teach(text, label, expected, output, shape='series'):
        lessons = [
            dict(approved=True, origin='arithmetic-reference-'+str(i), inputs=values,
                 outputs=output(values))
            for i, values in enumerate(numbers if shape=='series' else histories)
        ]
        ops = transfer.teach(text.replace('@',label),label,shape,lessons)
        if ops != expected:
            raise ValueError('Reference outputs did not identify the expected method.')

    directory = Path(directory).resolve()
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    with patch.dict(os.environ, AGERE_TRAINING_DIR=str(directory),
                    AGERE_BOTTLED='on', AGERE_RECURSIVE_IMPROVEMENT='on'):
        teach('Give me both extremes for @.', 'sample mass', ('min','max'),
              lambda x: [min(x),max(x)])
        teach('What is the peak-to-trough span for @?', 'sample mass', ('range',),
              lambda x: [max(x)-min(x)])
        teach('Give me the arithmetic average for @.', 'sample mass', ('mean',),
              lambda x: [statistics.mean(x)])
        teach('Show the middle value by rank for @.', 'test weight', ('median',),
              lambda x: [statistics.median(x)])
        teach('How many people finished with @?', 'valid registration', ('current',),
              lambda x: [sum(a[-1] for a in x)], 'status')
        teach('How many people maintained @ throughout?', 'valid registration', ('persistent',),
              lambda x: [sum(all(a) for a in x)], 'status')
        # This demonstrates a transition. A learned operation is not permission
        # to bypass the live filter on questions containing "without".
        teach('How many people started without @ but had it at the last review?',
              'valid registration', ('gained',),
              lambda x: [sum(not a[0] and a[-1] for a in x)], 'status')
        path = transfer._path()
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                raise ValueError('Memory integrity check failed.')
        return path


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination',type=Path)
    print(build(parser.parse_args().destination))
