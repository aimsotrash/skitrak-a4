#!/usr/bin/env python3
"""Generate the lift half of the resort-info corpus.

    python3 concierge/scripts/build_corpus.py

Writes concierge/corpus/lifts.json: one entry for every (resortID, liftID) the SkiTrak pipeline can
carry - 10 resorts x 40 lifts = 400 lifts. The resort half (concierge/corpus/resorts.json) is
written by hand; only this half is generated, and the output is committed so the index the agent
retrieves over is reviewable and stable rather than rebuilt differently on every host.

The vertical drops come from the course's own file, server-v3/src/main/resources/lift_vertical.json,
because that is what the consumer credits a skier with: Aggregator and DbWriter look the vertical up
by liftID alone. That has a consequence worth stating plainly, since the corpus has to agree with
the numbers the stats API returns: liftID 5 is 383 feet at *every* resort. The schema's comment
("lift 5 at resort 1 and lift 5 at resort 2 are different lifts") is about identity, not height -
they are different lifts that happen to share a vertical drop. So each resort names its 40 lifts
differently and gives them different character, and they all drop the same distance.

Everything here is deterministic: seeded per (resort, lift), no randomness that changes between
runs, so regenerating the file produces the same bytes.
"""

import json
import os
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIFT_VERTICAL = ROOT / "server-v3" / "src" / "main" / "resources" / "lift_vertical.json"
RESORTS = ROOT / "concierge" / "corpus" / "resorts.json"
OUT = ROOT / "concierge" / "corpus" / "lifts.json"

# vertical drop -> what kind of lift it is, how fast it climbs (feet per minute), and how much of its
# terrain is hard. a 70-foot lift is a beginner carpet; a 400-foot one tops out above the treeline
TYPES = [
    (360, "gondola", 320, "expert"),
    (300, "high-speed six", 300, "advanced"),
    (240, "high-speed quad", 280, "advanced"),
    (180, "fixed-grip quad", 180, "intermediate"),
    (120, "triple chair", 160, "intermediate"),
    (80, "double chair", 140, "beginner"),
    (0, "surface lift", 120, "beginner"),
]

# per-resort naming, themed on the resort in resorts.json. prefixes name the lifts, trail words name
# what they serve. twelve of each is enough for 40 unique lift names once the suffixes are mixed in
THEMES = {
    1: {"prefixes": ["Summit", "Cathedral", "Lightning", "Meadowlark", "Wasatch", "Alpenglow", "Keystone", "Cirque", "Sundial", "Highline", "Quarry", "Juniper"],
        "trails": ["Bowl", "Ridge", "Chute", "Meadow", "Spine", "Cornice", "Traverse", "Glade", "Face", "Gully", "Bench", "Saddle"]},
    2: {"prefixes": ["Birchline", "Hollow", "Sapling", "Catamount", "Mill", "Steeple", "Lantern", "Cider", "Quarry", "Maple", "Stonewall", "Fernwood"],
        "trails": ["Lane", "Chute", "Cruiser", "Pitch", "Glade", "Switchback", "Hollow", "Run", "Trace", "Bend", "Drop", "Walk"]},
    3: {"prefixes": ["Granite", "Cornice", "Sunbowl", "Sierra", "Tamarack", "Obsidian", "Mariposa", "Boulder", "Dogwood", "Fault", "Vista", "Sequoia"],
        "trails": ["Face", "Apron", "Bowl", "Spine", "Chute", "Traverse", "Shoulder", "Ramp", "Slab", "Glade", "Couloir", "Basin"]},
    4: {"prefixes": ["Cedar", "Basin", "Timber", "Ptarmigan", "Avalanche", "Silverton", "Crestone", "Gothic", "Tundra", "Wolverine", "Cairn", "Spruce"],
        "trails": ["Chute", "Glade", "Traverse", "Couloir", "Shelf", "Bench", "Headwall", "Trees", "Gully", "Rib", "Notch", "Flank"]},
    5: {"prefixes": ["Gulch", "Longhorn", "Aspen", "Teton", "Corbet", "Moose", "Pinedale", "Jackson", "Sawmill", "Bronco", "Windward", "Elkhorn"],
        "trails": ["Alley", "Gulch", "Traverse", "Bowl", "Trees", "Chute", "Shoulder", "Run", "Face", "Draw", "Rim", "Hollow"]},
    6: {"prefixes": ["Crest", "Sugar", "Erable", "Lanterne", "Chalet", "Carillon", "Bonhomme", "Riviere", "Pommier", "Nordique", "Papillon", "Foret"],
        "trails": ["Boulevard", "Run", "Glade", "Lane", "Cruiser", "Piste", "Loop", "Slope", "Trail", "Bend", "Walk", "Path"]},
    7: {"prefixes": ["Glacier", "Icefall", "Whitecap", "Coastal", "Serac", "Moraine", "Tideline", "Cedarflat", "Blackcomb", "Raven", "Fjord", "Mistral"],
        "trails": ["Traverse", "Bowl", "Ridge", "Arete", "Shelf", "Icefield", "Chute", "Flank", "Basin", "Spur", "Col", "Face"]},
    8: {"prefixes": ["Flats", "Quaking", "Bitterroot", "Sagebrush", "Homestead", "Prairie", "Lolo", "Clearwater", "Pinecrest", "Stockman", "Willow", "Trapper"],
        "trails": ["Highway", "Glade", "Face", "Cruiser", "Loop", "Draw", "Meadow", "Bench", "Run", "Trail", "Flat", "Rise"]},
    9: {"prefixes": ["Eagle", "Talon", "Feather", "Presidential", "Nor'easter", "Crawford", "Ammonoosuc", "Gale", "Beacon", "Hawkwing", "Rimrock", "Kestrel"],
        "trails": ["Nest", "Pitch", "Ridge", "Chute", "Face", "Spur", "Run", "Gully", "Shoulder", "Drop", "Slide", "Edge"]},
    10: {"prefixes": ["Silver", "Creekside", "Prospector", "Sawtooth", "Redfish", "Stanley", "Galena", "Lodgepole", "Bullion", "Quartz", "Trailhead", "Ponderosa"],
         "trails": ["Streak", "Creekbed", "Traverse", "Glade", "Cruiser", "Run", "Gulch", "Bench", "Basin", "Claim", "Draw", "Ridge"]},
}

SUFFIX = {
    "gondola": ["Gondola", "Tram", "Skyway"],
    "high-speed six": ["Express", "Six", "Flyer"],
    "high-speed quad": ["Express", "Quad", "Flyer"],
    "fixed-grip quad": ["Quad", "Chair", "Lift"],
    "triple chair": ["Triple", "Chair", "Lift"],
    "double chair": ["Double", "Chair", "Poma"],
    "surface lift": ["Carpet", "Platter", "Rope Tow"],
}

QUALIFIER = ["Upper", "Lower", "North", "South", "East", "West", "Old", "New"]

DIFFICULTY_MIX = {
    "beginner": ["green", "green", "blue"],
    "intermediate": ["blue", "blue", "black"],
    "advanced": ["blue", "black", "black"],
    "expert": ["black", "black", "double-black"],
}


def lift_type(vertical: int):
    for threshold, name, speed, tier in TYPES:
        if vertical >= threshold:
            return name, speed, tier
    raise AssertionError("unreachable: the table ends at 0")


def build() -> dict:
    verticals = json.loads(LIFT_VERTICAL.read_text())["lifts"]
    resorts = {r["resortID"]: r for r in json.loads(RESORTS.read_text())["resorts"]}

    lifts = []
    for resort_id in sorted(resorts):
        resort = resorts[resort_id]
        theme = THEMES[resort_id]
        used = set()
        for lift_id in range(1, 41):
            vertical = int(verticals[str(lift_id)])
            kind, speed, tier = lift_type(vertical)
            rng = random.Random(resort_id * 1000 + lift_id)

            prefix = theme["prefixes"][(lift_id - 1) % len(theme["prefixes"])]
            name = f"{prefix} {rng.choice(SUFFIX[kind])}"
            while name in used:                       # 40 lifts from 12 prefixes needs qualifiers
                name = f"{rng.choice(QUALIFIER)} {prefix} {rng.choice(SUFFIX[kind])}"
            used.add(name)

            ride_minutes = max(1.0, round(vertical / speed * 1.6, 1))
            difficulties = DIFFICULTY_MIX[tier]
            trails = []
            for i, difficulty in enumerate(difficulties[: 2 + lift_id % 2]):
                word = theme["trails"][(lift_id * 3 + i) % len(theme["trails"])]
                trails.append({"name": f"{prefix} {word}", "difficulty": difficulty})

            lifts.append({
                "resortID": resort_id,
                "resortName": resort["name"],
                "liftID": lift_id,
                "name": name,
                "type": kind,
                "verticalFt": vertical,
                "rideMinutes": ride_minutes,
                "terrain": tier,
                "servesTrails": trails,
                "note": note(resort, kind, tier, vertical, ride_minutes),
            })
    return {
        "_comment": [
            "Generated by concierge/scripts/build_corpus.py from server-v3/src/main/resources/lift_vertical.json",
            "and concierge/corpus/resorts.json. Do not edit by hand; edit the script and regenerate.",
            "verticalFt is the course's own lift->vertical table, which is keyed by liftID alone, so the same",
            "liftID drops the same distance at every resort - the consumer credits a skier that way, and the",
            "corpus has to agree with the numbers the stats API returns.",
        ],
        "lifts": lifts,
    }


def note(resort, kind, tier, vertical, ride_minutes) -> str:
    """One sentence of retrievable character per lift. This is most of what BM25 matches on, so it
    deliberately carries the words a skier would actually type: queue, powder, beginner, wind."""
    pieces = []
    if kind in ("gondola", "high-speed six", "high-speed quad"):
        pieces.append(f"A {kind} climbing {vertical} feet in about {ride_minutes} minutes, so it laps quickly")
    elif kind == "surface lift":
        pieces.append(f"A {kind} serving {vertical} feet of beginner terrain at the base")
    else:
        pieces.append(f"A {kind} climbing {vertical} feet in about {ride_minutes} minutes")
    if tier == "expert":
        pieces.append("it reaches the steepest terrain on the mountain and is the fastest way to bank vertical")
    elif tier == "advanced":
        pieces.append("its runs are steep and hold powder after a storm")
    elif tier == "intermediate":
        pieces.append("good groomed cruising and the busiest terrain on a weekend")
    else:
        pieces.append("gentle terrain used by the ski school, with almost no queue")
    if "Busiest" in resort["crowding"] or "queue is 20" in resort["crowding"]:
        pieces.append("expect a queue here between 10:00 and 12:00")
    elif "Empty" in resort["crowding"] or "Never more" in resort["crowding"]:
        pieces.append("the queue here is effectively zero, which makes it the quickest way to add runs")
    return ", ".join(pieces) + "."


if __name__ == "__main__":
    corpus = build()
    OUT.write_text(json.dumps(corpus, indent=2) + "\n")
    print(f"wrote {OUT.relative_to(ROOT)}: {len(corpus['lifts'])} lifts "
          f"({len(set(l['resortID'] for l in corpus['lifts']))} resorts x 40)")
