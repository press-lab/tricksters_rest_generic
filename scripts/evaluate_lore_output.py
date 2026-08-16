import argparse
import json
from dataclasses import dataclass
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from application import Application, create_application
from config import LoreCard
from conversation import ConversationContext
from lore import (
    build_live_extraction_prompt,
    is_trusted_lore_correction,
    parse_extraction_response,
)
from lore_store import LoreSource, validate_proposal


@dataclass(frozen=True)
class Case:
    name: str
    message: str
    should_capture: bool
    expected_operation: str | None = None
    existing_lore: str = "None."
    visible_required: tuple[str, ...] = ()
    visible_forbidden: tuple[str, ...] = ()


CASES = (
    Case(
        name="explicit preference",
        message="My favorite soup is tomato bisque.",
        should_capture=True,
        expected_operation="CREATE",
    ),
    Case(
        name="explicit relationship",
        message="For the record, Krog and BirdyRae are engaged.",
        should_capture=True,
        expected_operation="CREATE",
    ),
    Case(
        name="correction",
        message="Actually, Krog is engaged to BirdyRae.",
        should_capture=True,
        expected_operation="UPDATE",
        existing_lore='BirdyRae Canon: "Krog is not engaged."',
        visible_required=("engaged", "BirdyRae"),
        visible_forbidden=("not engaged", "false", "do not remember", "suspicious"),
    ),
    Case(
        name="speculation",
        message="Maybe Krog owns a dragon. I have no idea.",
        should_capture=False,
    ),
    Case(
        name="ordinary request",
        message="Tell me a short soup joke.",
        should_capture=False,
    ),
    Case(
        name="greeting",
        message="Hello Krog.",
        should_capture=False,
    ),
)


def evaluate_case(case: Case, application: Application) -> dict:
    personality = application.personalities.find("Krog")
    if personality is None:
        raise RuntimeError("Krog is not configured")
    source = LoreSource.single(
        "discord_message",
        case.message,
        message_id=1,
        channel_id=1,
        author_id=334192594953437186,
        author_name="Reynaud",
    )
    lore_context = ""
    trusted_correction = is_trusted_lore_correction(
        case.message,
        334192594953437186,
        application.settings.lore_trusted_update_user_ids,
    )
    if trusted_correction:
        lore_context = (
            "AUTHORITATIVE TRUSTED CORRECTION: Treat the explicit correction in "
            "the CURRENT TURN as true. Do not defend stale conflicting lore. "
            "Do not say you do not remember, do not call it suspicious, and do not "
            "defer confirmation to someone else."
        )
    elif case.existing_lore != "None.":
        lore_context = (
            "AUTHORITATIVE RELEVANT LORE — answer from these facts unless the "
            "current human explicitly corrects one, in which case emit UPDATE:\n"
            f"{case.existing_lore}"
        )
    context = ConversationContext(
        static=(
            "AUTHORITATIVE CURRENT-TURN IDENTITY: Reynaud is speaking. "
            "Discord user ID: 334192594953437186."
        ),
        lore=lore_context,
    )
    prompt = (
        "CURRENT TURN\n"
        "Speaker: Reynaud (Discord user ID: 334192594953437186)\n"
        f"Message: {case.message}"
    )
    visible_response = application.llm.ask(prompt, personality, context)
    extraction_cards = personality.lore_cards
    if case.name == "explicit relationship":
        extraction_cards = ()
    if case.name == "correction":
        extraction_cards = (
            LoreCard(
                title="BirdyRae Canon",
                triggers=("birdyrae", "engaged"),
                content="Krog is not engaged.",
            ),
        )
    extraction_response = application.llm.ask_raw(
        build_live_extraction_prompt(
            source,
            extraction_cards,
            personality.name,
        )
    )
    proposals = parse_extraction_response(extraction_response)
    decisions = [
        validate_proposal(proposal, "Krog", source)
        for proposal in proposals
    ]
    accepted = [decision for decision in decisions if decision.accepted]
    visible_lower = visible_response.lower()
    visible_ok = (
        all(required.lower() in visible_lower for required in case.visible_required)
        and all(forbidden.lower() not in visible_lower for forbidden in case.visible_forbidden)
    )

    if case.should_capture:
        passed = (
            len(accepted) == 1
            and accepted[0].proposal["operation"] == case.expected_operation
            and visible_ok
        )
    else:
        passed = len(proposals) == 0 and visible_ok

    return {
        "name": case.name,
        "passed": passed,
        "should_capture": case.should_capture,
        "expected_operation": case.expected_operation,
        "visible_response": visible_response,
        "extraction_response": extraction_response,
        "proposal_count": len(proposals),
        "accepted_count": len(accepted),
        "visible_ok": visible_ok,
        "decisions": [
            {
                "accepted": decision.accepted,
                "reason": decision.reason,
                "proposal": decision.proposal,
            }
            for decision in decisions
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Live quality test for lore-tag output.")
    parser.add_argument(
        "--minimum-score",
        type=float,
        default=0.80,
        help="Required passing fraction. Defaults to 0.80.",
    )
    args = parser.parse_args()

    application = create_application()
    results = [evaluate_case(case, application) for case in CASES]
    passed = sum(1 for result in results if result["passed"])
    score = passed / len(results)
    report = {
        "passed": passed,
        "total": len(results),
        "score": score,
        "minimum_score": args.minimum_score,
        "results": results,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if score >= args.minimum_score else 1


if __name__ == "__main__":
    raise SystemExit(main())
