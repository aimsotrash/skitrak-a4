"""BM25 over the resort-info corpus.

Written out rather than pulled from a library for two reasons: it is about sixty lines, and the
concierge has to be able to explain its own ranking in the report. Okapi BM25 with the usual
constants, k1 = 1.5 and b = 0.75:

    score(q, d) = sum over terms t in q of  idf(t) * (f(t,d) * (k1 + 1))
                                            / (f(t,d) + k1 * (1 - b + b * |d| / avgdl))

    idf(t) = ln(1 + (N - n(t) + 0.5) / (n(t) + 0.5))

k1 controls how fast repeating a term stops helping; b how hard a long document is penalised for its
length. The +1 inside the log is the non-negative form of the idf: with the textbook version a term
that appears in more than half the documents scores negative, and in a corpus this small and this
repetitive ("lift", "resort", "trail" are in nearly every chunk) that would actively push the right
chunk down the ranking.

Scoring runs over an inverted index, so a query only touches the chunks that contain one of its
terms - a few dozen of the 450, not all of them. That matters here because retrieval happens inside
a request that is already paying for a model call.
"""

import math
import re
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# a number with a decimal point or a colon stays one token. splitting "1.7 minutes" into "1" and
# "7" was a real bug: every lift whose ride time ended in .7 then contained the token "7", the idf
# of "7" collapsed, and a search for "lift 7" could not find lift 7.
TOKEN = re.compile(r"[a-z0-9']+(?:[.:][0-9]+)+|[a-z0-9']+")

# only the words that carry no signal at all in this corpus. a stop list any longer than this starts
# removing terms a skier would reasonably type ("under", "before", "between" all matter in a question
# about lift hours)
STOPWORDS = frozenset("""
a an the and or but if then than that this these those is are was were be been being am
of to in on at by for with from as it its into about over under between during
i me my you your we our they them he she his her
do does did doing have has had having will would can could should may might must
there here what which who whom when where why how all any both each few more most other some such
no nor not only own same so too very s t just don now
""".split())


# Conservative suffix stripping, applied to the corpus and to queries alike. Not a Porter stemmer:
# this corpus is 718 distinct terms of plain English, and the misses worth fixing were all
# inflections of a word that is already present - "crowded" against "crowds", "skis" against "ski",
# "queues" against "queue". A fuller stemmer conflates more aggressively for no measured gain here,
# and every conflation costs precision.
#
# The rules, and why each guard is there:
#   -ies -> y     "facilities" -> "facility"
#   -ing, -ed     stripped only if at least four characters remain, so "speed" does not become
#                 "spe" and "used" does not become "us"
#   -es           stripped whole only after a sibilant ("boxes" -> "box"); otherwise just the "s"
#                 comes off, so "minutes" -> "minute" and meets the singular rather than becoming
#                 "minut", which would match nothing. Getting this wrong is worse than no stemming
#                 at all: the inflections stop collapsing to a common form, which is the one thing
#                 a stemmer exists to do.
#   -s            "runs" -> "run", at least three characters remaining
# Nothing containing a digit is touched (lift numbers, clock times), nor anything ending "-ss" or
# "-us", so "pass" and "bus" survive.
SIBILANTS = ("s", "x", "z", "ch", "sh")


def stem(token: str) -> str:
    if len(token) <= 3 or any(character.isdigit() for character in token):
        return token
    if token.endswith(("ss", "us")):
        return token
    if token.endswith("ies") and len(token) >= 5:
        return token[:-3] + "y"
    for suffix in ("ing", "ed"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    if token.endswith("es") and len(token) - 2 >= 3:
        root = token[:-2]
        return root if root.endswith(SIBILANTS) else token[:-1]
    if token.endswith("s") and len(token) - 1 >= 3:
        return token[:-1]
    return token


def tokenize(text: str) -> List[str]:
    """Lowercase, split on anything that is not a letter, digit or apostrophe, drop stopwords.

    Numbers are kept deliberately: "lift 7", "resort 3" and "4:30" are exactly the queries the agent
    sends, and dropping digits would make half of them unanswerable. Hence the digit case in the
    length test - a one-character word carries nothing, but a one-digit number is the whole query.
    """
    return [stem(t) for t in TOKEN.findall(text.lower())
            if t not in STOPWORDS and (len(t) > 1 or t.isdigit())]


class BM25Index:
    K1 = 1.5
    B = 0.75

    def __init__(self, documents: Sequence[str]) -> None:
        self.documents = list(documents)
        self.lengths: List[int] = []
        self.postings: Dict[str, List[Tuple[int, int]]] = {}      # term -> [(doc index, term frequency)]
        for index, text in enumerate(self.documents):
            terms = tokenize(text)
            self.lengths.append(len(terms))
            frequencies: Dict[str, int] = {}
            for term in terms:
                frequencies[term] = frequencies.get(term, 0) + 1
            for term, frequency in frequencies.items():
                self.postings.setdefault(term, []).append((index, frequency))
        self.count = len(self.documents)
        self.average_length = (sum(self.lengths) / self.count) if self.count else 0.0
        self.idf = {
            term: math.log(1 + (self.count - len(posting) + 0.5) / (len(posting) + 0.5))
            for term, posting in self.postings.items()
        }

    def search(
        self,
        query: str,
        k: int,
        keep: Optional[Callable[[int], bool]] = None,
        candidates: Optional[int] = None,
    ) -> List[Tuple[int, float]]:
        """Top k (document index, score), best first.

        `keep` filters by document index before scoring - the agent uses it to confine a question
        about resort 3 to resort 3's chunks, which is both faster and more accurate than hoping the
        resort name outranks everything else.
        """
        terms = tokenize(query)
        if not terms:
            return []
        scores: Dict[int, float] = {}
        for term in terms:
            posting = self.postings.get(term)
            if not posting:
                continue
            idf = self.idf[term]
            for index, frequency in posting:
                if keep is not None and not keep(index):
                    continue
                norm = 1 - self.B + self.B * (self.lengths[index] / self.average_length or 1)
                scores[index] = scores.get(index, 0.0) + idf * frequency * (self.K1 + 1) / (frequency + self.K1 * norm)
        if not scores:
            return []
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        if candidates is not None:
            ranked = ranked[:candidates]
        return ranked[:k]


def explain(index: BM25Index, query: str, document_index: int) -> List[Tuple[str, float]]:
    """Per-term contribution of one document to a query's score. Only used by the tests and by
    `scripts/search.py`, so that a ranking that looks wrong can be argued about rather than guessed
    at."""
    contributions = []
    for term in set(tokenize(query)):
        posting = index.postings.get(term)
        if not posting:
            continue
        for doc, frequency in posting:
            if doc == document_index:
                norm = 1 - index.B + index.B * (index.lengths[doc] / index.average_length or 1)
                contributions.append(
                    (term, index.idf[term] * frequency * (index.K1 + 1) / (frequency + index.K1 * norm))
                )
    return sorted(contributions, key=lambda item: -item[1])
