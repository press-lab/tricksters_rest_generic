"""Bob's canned win lines. Dealt like a shuffled deck: no repeats until all 100 are used."""
from __future__ import annotations

import random

WIN_LINES = [
    "DING DING DING! WE HAVE A WINNER!", "Give it up for our champion!", "HISTORY IN THE MAKING!",
    "(the crowd goes WILD)", "Somebody get this contestant a trophy!", "Survey says... CORRECT!",
    "THAT'S what I'm talking about!", "Lock it in, that's a WINNER!", "Cue the confetti cannons!",
    "Ladies and gentlemen, a GENIUS walks among us!", "Nailed it! Absolutely NAILED it!",
    "Correctamundo!", "The judges are unanimous: CORRECT!", "Ring the bell, Johnny!",
    "Ohhh, that's a big brain play!", "Right on the money!", "Bullseye, baby!",
    "Somebody check this contestant for a cheat sheet! CORRECT!", "That's the one! THAT'S THE ONE!",
    "The studio audience is on its FEET!", "Flawless victory!", "Textbook! Absolutely textbook!",
    "Put that one in the highlight reel!", "Did you see that, folks?! CORRECT!",
    "Big board lights up GREEN!", "Hand this person the microphone, they've earned it!",
    "Answer accepted, ego approved!", "Smooth as butter! Correct!", "A champion is CROWNED!",
    "That's a DING if I've ever heard one!", "Oh, you KNEW that one!", "Clean, crisp, CORRECT!",
    "The lights! The sirens! The glory! CORRECT!", "Someone call the trivia hall of fame!",
    "Spot on! Chef's kiss!", "Correct! Mom would be proud!", "And the crowd ERUPTS!",
    "Like a heat-seeking missile! Correct!", "Points on the board, baby!", "WINNER WINNER!",
    "Not even close to wrong! CORRECT!", "Ice cold! Correct!", "That's a certified banger of an answer!",
    "Get this contestant a sash and a crown!", "Boom! Goes the dynamite! Correct!",
    "Absolutely correct and absolutely fabulous!", "Correct! Sponsored by your enormous brain!",
    "Our producers are weeping with joy! Correct!", "You just made Bob's whole night!",
    "Right answer, right time, right person!", "Survey says: you're a LEGEND!",
    "The band plays your theme song! Correct!", "You're cooking with gas now!", "Mic drop! Correct!",
    "Write that down in permanent marker! Correct!", "No notes! Perfect!", "That's a home run, folks!",
    "Touchdown! Correct!", "Nothing but net!", "Hole in one!", "Checkmate! Correct!",
    "Gold medal performance!", "The machine says YES!", "Green light across the board!",
    "Encyclopedic! Correct!", "Who IS this person?! Correct!", "Trivia royalty in the building!",
    "Spectacular! Stupendous! CORRECT!", "Your neurons are on FIRE!", "Correct! Take a bow!",
    "Bob is SHOOK! Correct!", "Somebody frame that answer!", "The prophecy is fulfilled! Correct!",
    "Correct! The competition trembles!", "Brains AND beauty! Correct!", "Bang! Correct!",
    "That's a W, folks! A big fat W!", "Correct! Tell your friends!", "Too easy for you, huh?!",
    "The scoreboard thanks you!", "Correct! Bob's got goosebumps!", "Unbelievable! Believe it! Correct!",
    "Stamp it, seal it, CORRECT!", "Correct! Let's hear it for the brain!", "A masterclass, folks!",
    "Correct! The trophy case needs more room!", "Lights, camera, CORRECT!",
    "Correct! That one goes on the fridge!", "Somebody stop this person! Correct!",
    "Ka-CHING! Correct!", "That's the jackpot answer!", "Correct! Bob tips his hat!",
    "Big brain energy detected! Correct!", "Correct! Mark it in the history books!",
    "The answer gods smile upon you!", "Precision! Pure precision!", "Correct! Victory lap, go!",
    "Oh, that's beautiful! Correct!", "Correct! Rolling out the red carpet!",
    "Contestant, you are a MENACE! Correct!",
]

STREAK_LINES = ["The streak LIVES!", "Is ANYONE going to stop this?!", "On FIRE, folks!", "Unstoppable!",
                "Heating up! Somebody get a fire extinguisher!", "Back to back to BACK!"]
STEAL_LINES = ["Stolen right out from under 'em!", "A STEAL, folks!", "Snatched it!",
               "Grand theft trivia!", "Swiped it clean!"]


class Deck:
    def __init__(self, lines: list[str]):
        self.lines = list(lines)
        self._pile: list[str] = []
        self._last: str | None = None

    def draw(self) -> str:
        if not self._pile:
            self._pile = random.sample(self.lines, len(self.lines))
            if len(self._pile) > 1 and self._pile[-1] == self._last:
                self._pile[0], self._pile[-1] = self._pile[-1], self._pile[0]
        self._last = self._pile.pop()
        return self._last


WIN = Deck(WIN_LINES)
STREAK = Deck(STREAK_LINES)
STEAL = Deck(STEAL_LINES)


def win_line(event: str = "") -> str:
    if "streak" in event:
        return STREAK.draw()
    if "stole" in event:
        return STEAL.draw()
    return WIN.draw()
