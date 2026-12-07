"""The serving stack shares one pinned encoder across HTTP request threads."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from clinical_core.contracts import digest
from clinical_core.local_encoders import LocalEncoder, LocalReranker


class RetrievalRequestThreads(unittest.TestCase):
    def test_same_local_models_reuse_cache_across_request_threads(self):
        with TemporaryDirectory() as root:
            path = Path(root)
            (path/'config.json').write_text(json.dumps({'hidden_size':2,'max_position_embeddings':512}))
            (path/'agere-model.json').write_text(json.dumps({'files':{},'repo':'test model'}))
            encoder = LocalEncoder(path, pooling='mean', cache=path/'vectors.sqlite3')
            reranker = LocalReranker(path, cache=path/'ranks.sqlite3')
            try:
                text, query = 'synthetic note passage', 'find the passage'
                vector = np.array([.6,.8],dtype=np.float32)
                encoder.db.execute('INSERT INTO encoder_vectors VALUES (?,?,?)',
                    (digest([encoder.identity,text]),len(vector),vector.tobytes()))
                encoder.db.commit()
                reranker.db.execute('INSERT INTO reranker_scores VALUES (?,?)',
                    (digest([reranker.identity,query,text]),.5))
                reranker.db.commit()
                evidence = [{'text':text,'protected':False,'note_id':'note-1','start':0}]
                def lookup(_):
                    return encoder.encode([text])[0].tolist(),reranker.rank(query,evidence)[0]['reranker_logit']
                with ThreadPoolExecutor(max_workers=4) as workers:
                    reads = list(workers.map(lookup,range(32)))
                self.assertEqual(reads,[(vector.tolist(),.5)]*32)
                self.assertFalse(encoder.weights_loaded)
                self.assertFalse(reranker.weights_loaded)
            finally:
                encoder.close()
                reranker.close()
