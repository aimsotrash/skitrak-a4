"""The resort-info corpus, as chunks, with a BM25 index over them.

Two source files (concierge/corpus/) become one flat list of chunks:

    resorts.json  ->  5 chunks per resort - overview, hours, snow and crowds, signature trails,
                      amenities - rather than one chunk per resort. A skier asking "when does the
                      last chair run" should get the hours, not a paragraph about the snowpack with
                      the hours buried in it; splitting by subject is what makes a top-4 retrieval
                      worth having, and it keeps every chunk small enough to fit the token budget
                      whole instead of being truncated.
    lifts.json    ->  1 chunk per lift, 400 of them.

450 chunks in all. The index is built once per process at startup (about 15 ms) and is read-only
afterwards, so the API and the workers can share it without locking.
"""

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .. import tokens as token_count
from .bm25 import BM25Index


@dataclass
class Chunk:
    id: str
    kind: str                     # resort.overview, resort.hours, ..., lift
    title: str
    text: str
    resort_id: Optional[int] = None
    lift_id: Optional[int] = None
    tokens: int = field(default=0)

    def __post_init__(self) -> None:
        self.tokens = token_count.count(self.text)


@dataclass
class Hit:
    chunk: Chunk
    score: float


def _resort_chunks(resort: dict) -> List[Chunk]:
    resort_id = resort["resortID"]
    name = resort["name"]
    elevation = resort["elevation"]
    terrain = resort["terrain"]
    hours = resort["hours"]
    prefix = f"{name} (resort {resort_id})"

    overview = (
        f"{prefix} in {resort['region']}. {resort['tagline']} "
        f"Base elevation {elevation['baseFt']} feet, summit {elevation['summitFt']} feet, "
        f"{elevation['summitFt'] - elevation['baseFt']} feet of vertical. "
        f"{terrain['trails']} trails over {terrain['acres']} acres: "
        f"{terrain['beginnerPct']}% beginner, {terrain['intermediatePct']}% intermediate, "
        f"{terrain['advancedPct']}% advanced, {terrain['expertPct']}% expert."
    )
    opening = (
        f"{prefix} opening hours. Weekdays {hours['weekday']}, weekends {hours['weekend']}. "
        f"Last chair {hours['lastChair']}. Night skiing: {hours['nightSkiing']}. "
        f"First tracks: {hours['firstTracks']}."
    )
    conditions = f"{prefix} snow and crowds. {resort['snow']} {resort['crowding']}"
    trails = f"{prefix} signature trails. " + " ".join(
        f"{trail['name']} is {trail['difficulty']}: {trail['note']}" for trail in resort["signatureTrails"]
    )
    amenities = f"{prefix} facilities: " + ", ".join(resort["amenities"]) + "."

    return [
        Chunk(f"resort-{resort_id}-overview", "resort.overview", f"{name} overview", overview, resort_id),
        Chunk(f"resort-{resort_id}-hours", "resort.hours", f"{name} hours", opening, resort_id),
        Chunk(f"resort-{resort_id}-conditions", "resort.conditions", f"{name} snow and crowds", conditions, resort_id),
        Chunk(f"resort-{resort_id}-trails", "resort.trails", f"{name} signature trails", trails, resort_id),
        Chunk(f"resort-{resort_id}-amenities", "resort.amenities", f"{name} facilities", amenities, resort_id),
    ]


def _lift_chunk(lift: dict) -> Chunk:
    trails = ", ".join(f"{trail['name']} ({trail['difficulty']})" for trail in lift["servesTrails"])
    text = (
        f"{lift['name']} is lift {lift['liftID']} at {lift['resortName']} (resort {lift['resortID']}). "
        f"A {lift['type']} with {lift['verticalFt']} feet of vertical per ride, about "
        f"{lift['rideMinutes']} minutes up, serving {lift['terrain']} terrain. "
        f"It serves {trails}. {lift['note']}"
    )
    return Chunk(
        id=f"resort-{lift['resortID']}-lift-{lift['liftID']}",
        kind="lift",
        title=f"{lift['name']} - lift {lift['liftID']} at {lift['resortName']}",
        text=text,
        resort_id=lift["resortID"],
        lift_id=lift["liftID"],
    )


class ResortInfoIndex:
    # the chunks are what retrieval ranks; the records are the same corpus kept as structured rows,
    # because some of what the concierge does with it is arithmetic rather than text. "how many
    # rides of which lift would close a 1,200-foot gap" needs the vertical and the ride time as
    # numbers, and asking a language model to pull them back out of a sentence it was just given is
    # the one part of this that would be genuinely unreliable
    def __init__(self, chunks: List[Chunk], lifts: Dict[tuple, dict], resorts: Dict[int, dict]) -> None:
        self.chunks = chunks
        self.by_id = {chunk.id: chunk for chunk in chunks}
        self.lifts = lifts                 # (resortID, liftID) -> the lifts.json row
        self.resorts = resorts             # resortID -> the resorts.json row
        self._texts = [f"{chunk.title}. {chunk.text}" for chunk in chunks]
        self._bm25 = BM25Index(self._texts)
        self._vectors = None               # built on first use; see vector_index()

    @classmethod
    def load(cls, directory: str) -> "ResortInfoIndex":
        chunks: List[Chunk] = []
        resorts: Dict[int, dict] = {}
        lifts: Dict[tuple, dict] = {}
        with open(os.path.join(directory, "resorts.json"), encoding="utf-8") as handle:
            for resort in json.load(handle)["resorts"]:
                resorts[resort["resortID"]] = resort
                chunks.extend(_resort_chunks(resort))
        with open(os.path.join(directory, "lifts.json"), encoding="utf-8") as handle:
            for lift in json.load(handle)["lifts"]:
                lifts[(lift["resortID"], lift["liftID"])] = lift
                chunks.append(_lift_chunk(lift))
        return cls(chunks, lifts, resorts)

    def lift_record(self, resort_id: int, lift_id: int) -> Optional[dict]:
        return self.lifts.get((int(resort_id), int(lift_id)))

    def resort_record(self, resort_id: int) -> Optional[dict]:
        return self.resorts.get(int(resort_id))

    def lifts_at(self, resort_id: int) -> List[dict]:
        return [lift for (resort, _), lift in sorted(self.lifts.items()) if resort == int(resort_id)]

    def vector_index(self):
        """The vector index, built on first use.

        Lazy because it costs an SVD (about 40 ms for this corpus) and most deployments run the
        default BM25 mode and would never touch it. numpy is only imported when something asks.
        """
        if self._vectors is None:
            from .. import config
            from .vectors import VectorIndex
            self._vectors = VectorIndex(self._texts, dims=config.VECTOR_DIMS)
        return self._vectors

    def search(
        self,
        query: str,
        k: int,
        resort_id: Optional[int] = None,
        candidates: Optional[int] = None,
        mode: Optional[str] = None,
    ) -> List[Hit]:
        """Top k chunks for a query, optionally confined to one resort.

        The resort filter is not an optimisation, it is a correctness fix: every resort's corpus uses
        the same vocabulary (lift, quad, vertical, groomed), so an unfiltered query for "fastest lift"
        returns ten near-identical chunks from ten different mountains and the agent has no way to
        tell which one the skier is standing on. The concierge always knows the resort from the stats
        tool, so it always passes it.
        """
        from .. import config
        mode = mode or config.RETRIEVAL_MODE
        keep = None
        if resort_id is not None:
            keep = lambda index: self.chunks[index].resort_id == resort_id   # noqa: E731

        if mode == "vector":
            ranked = self.vector_index().search(query, k=k, keep=keep)
        elif mode == "hybrid":
            from .vectors import reciprocal_rank_fusion
            # each index contributes its own top k before fusion, so a chunk that one of them
            # ranks highly can still reach the final list even if the other misses it entirely
            bm25 = self._bm25.search(query, k=k, keep=keep, candidates=candidates)
            vector = self.vector_index().search(query, k=k, keep=keep)
            ranked = reciprocal_rank_fusion([bm25, vector], k=k)
        else:
            ranked = self._bm25.search(query, k=k, keep=keep, candidates=candidates)
        return [Hit(self.chunks[index], round(score, 4)) for index, score in ranked]

    def lift(self, resort_id: int, lift_id: int) -> Optional[Chunk]:
        return self.by_id.get(f"resort-{resort_id}-lift-{lift_id}")

    def stats(self) -> Dict[str, object]:
        kinds: Dict[str, int] = {}
        for chunk in self.chunks:
            kinds[chunk.kind] = kinds.get(chunk.kind, 0) + 1
        from .. import config
        out_mode: Dict[str, object] = {"mode": config.RETRIEVAL_MODE}
        if self._vectors is not None:
            out_mode["vector"] = self._vectors.stats()
        return {
            "chunks": len(self.chunks),
            "byKind": dict(sorted(kinds.items())),
            "terms": len(self._bm25.postings),
            "retrieval": out_mode,
            "meanChunkTokens": round(sum(c.tokens for c in self.chunks) / len(self.chunks), 1) if self.chunks else 0,
            "maxChunkTokens": max((c.tokens for c in self.chunks), default=0),
        }


_index: Optional[ResortInfoIndex] = None


def index() -> ResortInfoIndex:
    """The process-wide index, built on first use."""
    global _index
    if _index is None:
        from .. import config
        _index = ResortInfoIndex.load(config.CORPUS_DIR)
    return _index
