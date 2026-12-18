#!/usr/bin/env python3
"""Run one agent job in this process, with no queue and no database.

    SKITRAK_BASE_URL=http://localhost:8080 LLM_BASE_URL=http://localhost:9000 \
      python3 concierge/scripts/demo.py --skier 42 --resort 3 --friend 7 \
      --question "How did I do today, and which lift should I hit next to beat Sam?"

It prints the answer, then the trace - every tool call with its latency and attempts, the facts the
answer was made of, the context budget, and the state of each breaker. That trace is the same one
stored on the job row, so this is the quickest way to see what a concierge job actually does.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skitrak_concierge.agent.loop import AgentRequest, run        # noqa: E402
from skitrak_concierge.agent import recap as recap_agent          # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("--skier", type=int, default=42)
parser.add_argument("--resort", type=int, default=3)
parser.add_argument("--day", type=int, default=1)
parser.add_argument("--friend", type=int, default=None)
parser.add_argument("--friend-name", default="Sam")
parser.add_argument("--question", default="How did I do today, and which lift should I hit next to beat Sam?")
parser.add_argument("--recap", action="store_true", help="run the end-of-day recap agent instead")
parser.add_argument("--repeat", type=int, default=1)
args = parser.parse_args()


async def main() -> None:
    for attempt in range(args.repeat):
        if args.recap:
            # the recap agent writes to the database; without one, run its loop directly
            request = AgentRequest(skier_id=args.skier, question=recap_agent.QUESTION,
                                   resort_id=args.resort, day_id=args.day, agent="recap")
        else:
            friend = {"skierID": args.friend, "name": args.friend_name} if args.friend else None
            request = AgentRequest(skier_id=args.skier, question=args.question,
                                   resort_id=args.resort, day_id=args.day, friend=friend)
        result = await run(request)
        print(f"\n=== run {attempt + 1} ======================================================")
        print(f"ANSWER   {result.answer}")
        print(f"degraded {result.degraded}  reason: {result.degraded_reason}")
        print(f"steps {result.steps}  llm calls {result.llm_calls}  "
              f"tokens {result.prompt_tokens}+{result.completion_tokens}  "
              f"cost ${result.cost_usd:.5f}  {result.duration_ms:.0f} ms")
        print(json.dumps(result.trace, indent=2, default=str))


asyncio.run(main())
