"""A vector index over the same corpus, for the assignment's retrieval bonus.

The honest question with a bonus like this is *what kind* of vector store. Three options were on
the table:

  a sentence-transformer      the obvious answer, and the wrong one here. It means torch and a
                              few hundred megabytes of model weights on a nine-instance Learner Lab
                              fleet that is already full, plus a download on every container start,
                              to search 450 chunks of text that the agent queries a handful of
                              times a second.
  embeddings from the model   the mock has no embedding endpoint, and giving it one would mean
                              inventing the vectors - which would make every retrieval number in
                              the report meaningless.
  latent semantic indexing    TF-IDF, then a truncated SVD, then cosine similarity in the reduced
                              space. Pure numpy, deterministic, builds in about 40 ms, and it is a
                              real dense-vector index: documents and queries become points in the
                              same space and are compared by cosine.

This is the third. It is a genuine vector store - the same retrieve-by-cosine mechanics a hosted
one gives - built from the corpus itself rather than from a pretrained model.

What that buys, and what it does not, matters for the report. The SVD finds structure in which
terms *co-occur in this corpus*, so it relates "powder" to "storm" and "queue" to "busiest"
because those words appear together here. It cannot relate a word the corpus has never seen to one
it has: a skier asking "when do they stop spinning" is still out of luck, because "spinning"
appears nowhere, and no amount of dimensionality reduction invents a word. That is the specific
limitation a pretrained embedding model would fix, and the reason this is a bonus rather than a
replacement for BM25.

So the default stays BM25 and this is offered alongside it, with a hybrid mode that fuses the two.
RETRIEVAL_MODE picks between them.
"""

import math
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .bm25 import tokenize


class VectorIndex:
    """TF-IDF reduced by truncated SVD, searched by cosine similarity."""

    def __init__(self, documents: Sequence[str], dims: int = 128) -> None:
        self.count = len(documents)
        tokenised = [tokenize(text) for text in documents]

        # vocabulary, and the document frequency of each term
        document_frequency: Dict[str, int] = {}
        for terms in tokenised:
            for term in set(terms):
                document_frequency[term] = document_frequency.get(term, 0) + 1
        self.vocabulary = {term: i for i, term in enumerate(sorted(document_frequency))}
        self.idf = np.zeros(len(self.vocabulary), dtype=np.float64)
        for term, index in self.vocabulary.items():
            # smoothed idf, the usual TF-IDF form - not BM25's, which is tuned for a different
            # scoring function
            self.idf[index] = math.log((1 + self.count) / (1 + document_frequency[term])) + 1.0

        matrix = np.zeros((self.count, len(self.vocabulary)), dtype=np.float64)
        for row, terms in enumerate(tokenised):
            for term in terms:
                matrix[row, self.vocabulary[term]] += 1.0
        matrix = np.log1p(matrix) * self.idf          # sublinear tf, the standard dampening
        matrix = _l2_normalise(matrix)

        # truncated SVD. dims is capped by the data: there is no more structure than rank
        self.dims = max(2, min(dims, min(matrix.shape) - 1))
        u, singular, vt = np.linalg.svd(matrix, full_matrices=False)
        self.singular = singular[: self.dims]
        self.components = vt[: self.dims]             # dims x vocabulary, the semantic axes
        self.vectors = _l2_normalise(u[:, : self.dims])
        # how much of the corpus's variance the kept dimensions explain; reported by stats() so the
        # choice of dims is an argued number rather than a round one
        total = float((singular ** 2).sum())
        self.explained = float((self.singular ** 2).sum() / total) if total else 0.0

    def embed(self, text: str) -> np.ndarray:
        """Fold a query into the document space: q V S⁻¹, the standard LSA projection."""
        query = np.zeros(len(self.vocabulary), dtype=np.float64)
        for term in tokenize(text):
            index = self.vocabulary.get(term)
            if index is not None:
                query[index] += 1.0
        query = np.log1p(query) * self.idf
        norm = np.linalg.norm(query)
        if norm == 0:
            return np.zeros(self.dims, dtype=np.float64)   # nothing in the query is in the corpus
        query /= norm
        with np.errstate(divide="ignore", invalid="ignore"):
            projected = (query @ self.components.T) / self.singular
        projected = np.nan_to_num(projected)
        norm = np.linalg.norm(projected)
        return projected / norm if norm else projected

    def search(self, query: str, k: int, keep: Optional[Callable[[int], bool]] = None
               ) -> List[Tuple[int, float]]:
        vector = self.embed(query)
        if not vector.any():
            return []
        scores = self.vectors @ vector                 # cosine: both sides are unit vectors
        if keep is not None:
            mask = np.array([keep(i) for i in range(self.count)])
            scores = np.where(mask, scores, -np.inf)
        # argpartition rather than a full sort: k is 4 and the corpus is 450, and this is on the
        # path of a request that is already paying for a model call
        top = np.argpartition(-scores, min(k, self.count - 1))[:k]
        ranked = sorted((int(i) for i in top if np.isfinite(scores[i])),
                        key=lambda i: (-scores[i], i))
        return [(i, round(float(scores[i]), 4)) for i in ranked]

    def stats(self) -> Dict[str, object]:
        return {
            "dims": self.dims,
            "vocabulary": len(self.vocabulary),
            "explainedVariance": round(self.explained, 3),
        }


def _l2_normalise(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def reciprocal_rank_fusion(rankings: Sequence[Sequence[Tuple[int, float]]], k: int,
                           constant: int = 60) -> List[Tuple[int, float]]:
    """Fuse several rankings by rank rather than by score: RRF(d) = Σ 1/(constant + rank(d)).

    Used for the hybrid mode. Fusing by rank and not by score is the point - BM25 scores and
    cosine similarities live on different scales with different distributions, and any attempt to
    normalise one onto the other is a fudge that changes with the query. Ranks are comparable by
    construction. The constant 60 is the value from the original RRF paper; it damps the influence
    of the very top ranks so one index cannot dominate the fusion on its own.
    """
    scores: Dict[int, float] = {}
    for ranking in rankings:
        for rank, (index, _) in enumerate(ranking, start=1):
            scores[index] = scores.get(index, 0.0) + 1.0 / (constant + rank)
    fused = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [(index, round(score, 6)) for index, score in fused[:k]]
