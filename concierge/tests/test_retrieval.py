"""The corpus, the chunking and the BM25 ranking."""

import pytest

from skitrak_concierge.retrieval.bm25 import BM25Index, stem, tokenize
from skitrak_concierge.retrieval.corpus import index


def test_tokenize_drops_stopwords_but_keeps_numbers():
    # "lift 7" and "4:30" are what skiers actually type; a stop list that ate the digits would make
    # half the corpus unreachable
    assert tokenize("When is the last chair on lift 7?") == ["last", "chair", "lift", "7"]
    assert tokenize("Which lifts run at the weekends?") == ["lift", "run", "weekend"]
    # a clock time and a decimal stay whole; splitting "1.7" into "1" and "7" once made a search
    # for "lift 7" impossible, because almost every lift chunk then contained a "7"
    assert tokenize("open until 16:00") == ["open", "until", "16:00"]
    assert tokenize("about 1.7 minutes up") == ["1.7", "minute", "up"]


def test_a_lift_can_be_found_by_its_number():
    hits = index().search("what is lift 7 like", k=3, resort_id=3)
    assert hits[0].chunk.lift_id == 7


def test_idf_is_never_negative():
    # a term in most documents must still contribute nothing rather than subtract. with the textbook
    # idf, "lift" - which is in 400 of 450 chunks - would push the right chunk down the ranking
    bm25 = BM25Index(["lift lift lift"] * 9 + ["lift gondola"])
    assert bm25.idf["lift"] >= 0
    assert bm25.idf["gondola"] > bm25.idf["lift"]


def test_corpus_shape():
    corpus = index()
    stats = corpus.stats()
    assert stats["chunks"] == 450                 # 10 resorts x 5 subjects + 10 x 40 lifts
    assert stats["byKind"]["lift"] == 400
    assert stats["byKind"]["resort.hours"] == 10
    # every chunk fits the per-chunk cap with room to spare, so retrieval never has to truncate
    assert stats["maxChunkTokens"] < 160


def test_hours_question_finds_the_hours_chunk():
    hits = index().search("when is the last chair and is there night skiing", k=3, resort_id=2)
    assert hits[0].chunk.id == "resort-2-hours"


@pytest.mark.parametrize("resort_id", [1, 3, 7, 10])
def test_resort_filter_never_leaks_another_mountain(resort_id):
    # the bug this guards: every resort's corpus uses the same words, so an unfiltered search for
    # "opening hours" returns ten near-identical chunks and the agent states the wrong resort's times
    hits = index().search("lift hours vertical powder", k=6, resort_id=resort_id)
    assert hits
    assert {hit.chunk.resort_id for hit in hits} == {resort_id}


def test_lift_lookup_matches_the_courses_vertical_table():
    # the corpus has to agree with what the consumer credits the skier with: the course's
    # lift_vertical.json is keyed by liftID alone, so lift 5 is 383 feet at every resort
    assert index().lift_record(1, 5)["verticalFt"] == index().lift_record(9, 5)["verticalFt"] == 383
    assert index().lift_record(1, 5)["name"] != index().lift_record(9, 5)["name"]


# --------------------------------------------------------------- stemming

@pytest.mark.parametrize("inflected,base", [
    ("crowded", "crowd"), ("crowds", "crowd"), ("crowding", "crowd"),
    ("minutes", "minute"), ("queues", "queue"), ("skis", "ski"),
    ("facilities", "facility"), ("boxes", "box"), ("averages", "average"),
])
def test_inflections_collapse_onto_the_same_stem(inflected, base):
    """The whole job of the stemmer. An early version mapped "minutes" to "minut" while leaving
    "minute" alone, which is worse than no stemming: the two forms stopped meeting."""
    assert stem(inflected) == stem(base)


@pytest.mark.parametrize("token", ["pass", "bus", "speed", "used", "ski", "16:00", "1.7", "lift"])
def test_the_stemmer_leaves_these_alone(token):
    # -ss and -us endings, words too short to survive stripping, and anything with a digit in it
    assert stem(token) == token


def test_stemming_finds_a_chunk_whose_wording_is_inflected_differently():
    # "crowded" in the query, "crowds" and "crowding" in the corpus
    hits = index().search("is it crowded at the weekend", k=3, resort_id=1)
    assert hits[0].chunk.kind == "resort.conditions"


# --------------------------------------------------------------- the vector store (bonus)

def test_vector_and_bm25_agree_on_an_easy_query():
    corpus = index()
    for mode in ("bm25", "vector", "hybrid"):
        hits = corpus.search("when is the last chair", k=3, resort_id=2, mode=mode)
        assert hits[0].chunk.id == "resort-2-hours", mode


def test_the_vector_index_is_a_real_reduced_space():
    stats = index().vector_index().stats()
    assert stats["dims"] == 128
    assert stats["vocabulary"] > 500
    # the kept dimensions should account for most of the corpus's variance, otherwise 128 is the
    # wrong number and the projection is throwing away signal
    assert stats["explainedVariance"] > 0.8


def test_query_vectors_are_unit_length_or_zero():
    vectors = index().vector_index()
    import numpy as np
    assert abs(np.linalg.norm(vectors.embed("night skiing and the last chair")) - 1.0) < 1e-9
    # a query made entirely of words the corpus has never seen projects to nothing, and search
    # returns no hits rather than arbitrary ones
    assert not vectors.embed("zzzz qqqq").any()
    assert index().search("zzzz qqqq", k=3, resort_id=1, mode="vector") == []


def test_the_resort_filter_holds_in_every_mode():
    for mode in ("bm25", "vector", "hybrid"):
        hits = index().search("lift hours vertical powder", k=6, resort_id=4, mode=mode)
        assert hits, mode
        assert {hit.chunk.resort_id for hit in hits} == {4}, mode


def test_rank_fusion_rewards_agreement_between_the_two_rankings():
    from skitrak_concierge.retrieval.vectors import reciprocal_rank_fusion
    # chunk 7 is ranked first by one and second by the other; chunk 1 is first in only one list
    fused = reciprocal_rank_fusion([[(1, 9.0), (7, 8.0)], [(7, 0.9), (2, 0.4)]], k=3)
    assert fused[0][0] == 7
