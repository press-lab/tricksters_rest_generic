"""Shared puzzle: a 3x3 sliding tile puzzle the whole channel solves together.

Four buttons slide a tile into the gap. Anyone can press; the panel updates live. Each
button names the direction the tile moves.
"""
from __future__ import annotations

import random

from event_formats import Button, ButtonResult, Event, Format, Outcome, Panel, Press, clean_line, speech_prompt

SIZE = 3
SOLVED = list(range(1, SIZE * SIZE)) + [0]
TILES = {0: "⬛", 1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣", 5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣"}
SCRAMBLE_MOVES = 80
PRESS_COOLDOWN_SECONDS = 1.5
COLOR = 0x3B5BDB
# Button action -> offset from the gap to the tile that slides into it.
MOVES = {"up": SIZE, "down": -SIZE, "left": 1, "right": -1}
_BUTTONS = (
    Button("left", "Left", "⬅️", "primary"),
    Button("up", "Up", "⬆️", "primary"),
    Button("down", "Down", "⬇️", "primary"),
    Button("right", "Right", "➡️", "primary"),
)


def slide(board: list[int], action: str) -> bool:
    gap = board.index(0)
    tile = gap + MOVES[action]
    if not 0 <= tile < len(board):
        return False
    if action in ("left", "right") and tile // SIZE != gap // SIZE:
        return False
    board[gap], board[tile] = board[tile], board[gap]
    return True


def scramble(rng: random.Random) -> list[int]:
    board = SOLVED[:]
    undo = {"up": "down", "down": "up", "left": "right", "right": "left"}
    last = None
    while True:
        for _ in range(SCRAMBLE_MOVES):
            options = [m for m in MOVES if m != (undo[last] if last else None) and slide(board[:], m)]
            last = rng.choice(options)
            slide(board, last)
        if board != SOLVED:
            return board


def render(board: list[int]) -> str:
    return "\n".join("".join(TILES[t] for t in board[r * SIZE:(r + 1) * SIZE]) for r in range(SIZE))


class SharedPuzzle(Format):
    name = "shared_puzzle"
    label = "Shared puzzle"

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        return {"board": scramble(rng),
                "speech": "I scrambled my puzzle box. Put it back together. All of you. Together. Good luck with that."}

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        return speech_prompt(host, profile, (
            f"In a Discord channel game, {host} has scrambled a sliding tile puzzle and is challenging the whole "
            "channel to solve it together by pressing buttons."
        ))

    def apply_ai(self, script: dict, data: dict) -> dict:
        return {**script, "speech": clean_line(data.get("speech"), 300)}

    def initial_state(self, script: dict, now: float) -> dict:
        return {"board": list(script["board"]), "moves": 0, "movers": {}, "last_press": {}, "solved_by": None}

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("movers", {}))

    def opening(self, ev: Event) -> str:
        return ev.script["speech"]

    def buttons(self, ev: Event) -> tuple[Button, ...]:
        return () if ev.state["solved_by"] else _BUTTONS

    def on_button(self, ev: Event, press: Press, rng: random.Random) -> ButtonResult:
        state = ev.state
        if state["solved_by"] or press.action not in MOVES:
            return ButtonResult(private="The puzzle's already solved.")
        uid = str(press.user_id)
        if press.at - state["last_press"].get(uid, 0) < PRESS_COOLDOWN_SECONDS:
            return ButtonResult(private="Easy! One slide at a time.")
        if not slide(state["board"], press.action):
            return ButtonResult(private="No tile can slide that way.")
        state["last_press"][uid] = press.at
        state["moves"] += 1
        mover = state["movers"].setdefault(uid, {"name": press.user_name, "moves": 0})
        mover["name"] = press.user_name
        mover["moves"] += 1
        if state["board"] == SOLVED:
            state["solved_by"] = press.user_name
            return ButtonResult(Outcome(changed=True, announce=(
                f"🧩 **Solved!** {len(state['movers'])} people, {state['moves']} moves. "
                f"**{press.user_name}** slid the last tile."
            )))
        return ButtonResult(Outcome(changed=True))

    def character_context(self, ev: Event, character: str) -> str:
        done = "It's been solved." if ev.state["solved_by"] else "It isn't solved yet."
        return f"TODAY IN THIS CHANNEL: {ev.host} scrambled a sliding tile puzzle everyone is solving together. {done}"

    def panel(self, ev: Event) -> Panel:
        state = ev.state
        top = render(state["board"])
        if state["solved_by"]:
            top += f"\n\n🏆 Solved in {state['moves']} moves. Last tile: **{state['solved_by']}**."
        else:
            top += "\n\nGet the tiles back in order 1 to 8. Each button slides a tile into the gap. Anyone can play."
        fields = []
        movers = sorted(state["movers"].values(), key=lambda m: m["moves"], reverse=True)[:5]
        if movers:
            fields.append(("🧩 Most slides", "\n".join(f"**{m['name']}** · {m['moves']}" for m in movers)))
        return Panel("🧩 Shared puzzle", top, COLOR, tuple(fields))

    def status_line(self, ev: Event) -> str:
        if ev.state["solved_by"]:
            return f"🧩 Puzzle solved in {ev.state['moves']} moves"
        return f"🧩 Puzzle: {ev.state['moves']} moves so far"

    def nickname(self, ev: Event) -> str:
        return f"🧩 {ev.host}"

    def recap(self, ev: Event) -> str:
        state = ev.state
        if state["solved_by"]:
            return f"🌙 **Shared puzzle** is over. Solved in {state['moves']} moves by {len(state['movers'])} people."
        return f"🌙 **Shared puzzle** is over. Unsolved after {state['moves']} moves. {ev.host} looks smug."
