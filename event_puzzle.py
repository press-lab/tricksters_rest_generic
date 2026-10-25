"""Shared puzzle: a sliding tile puzzle the whole channel solves together.

Four buttons slide a tile into the gap; each button names the direction the tile moves.
Anyone can press. Presses are applied one at a time in the order Discord delivers them,
always to the current board, so ten people pressing at once can't corrupt it (though they
can undo each other's moves). Each person can slide once every 1.5 seconds; extra presses
are ignored silently. When the board is solved, a bigger one starts: 3x3, then 4x4, then
5x5 for every round after that.
"""
from __future__ import annotations

import random

from event_formats import Button, ButtonResult, Event, Format, Outcome, Panel, Press, clean_line, speech_prompt

SIZES = (3, 4, 5)
KEYCAPS = {0: "⬛", 1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣", 5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣"}
SCRAMBLE_MOVES_PER_TILE = 10
PRESS_COOLDOWN_SECONDS = 1.5
COLOR = 0x3B5BDB
ARROWS = {"up": "⬆️", "down": "⬇️", "left": "⬅️", "right": "➡️"}
_UNDO = {"up": "down", "down": "up", "left": "right", "right": "left"}
_BUTTONS = (
    Button("left", "Left", "⬅️", "primary"),
    Button("up", "Up", "⬆️", "primary"),
    Button("down", "Down", "⬇️", "primary"),
    Button("right", "Right", "➡️", "primary"),
)


def solved_board(size: int) -> list[int]:
    return list(range(1, size * size)) + [0]


def size_for_round(round_number: int) -> int:
    return SIZES[min(round_number, len(SIZES)) - 1]


def slide(board: list[int], action: str) -> bool:
    """Slide the tile next to the gap in the given direction into it. False if no tile can move that way."""
    size = int(len(board) ** 0.5)
    offsets = {"up": size, "down": -size, "left": 1, "right": -1}
    gap = board.index(0)
    tile = gap + offsets[action]
    if not 0 <= tile < len(board):
        return False
    if action in ("left", "right") and tile // size != gap // size:
        return False
    board[gap], board[tile] = board[tile], board[gap]
    return True


def scramble(rng: random.Random, size: int = 3) -> list[int]:
    target = solved_board(size)
    board = target[:]
    last = None
    while True:
        for _ in range(SCRAMBLE_MOVES_PER_TILE * size * size):
            options = [m for m in ARROWS if m != (_UNDO[last] if last else None) and slide(board[:], m)]
            last = rng.choice(options)
            slide(board, last)
        if board != target:
            return board


def render(board: list[int]) -> str:
    size = int(len(board) ** 0.5)
    rows = [board[r * size:(r + 1) * size] for r in range(size)]
    if size == 3:
        return "\n".join("".join(KEYCAPS[t] for t in row) for row in rows)
    return "```\n" + "\n".join(" ".join(f"{t:>2}" if t else " ·" for t in row) for row in rows) + "\n```"


class SharedPuzzle(Format):
    name = "shared_puzzle"
    label = "Shared puzzle"
    host_role = "scramble a sliding tile puzzle and dare the whole channel to solve it together"

    def make_script(self, host: str, rng: random.Random, recent_scripts: list[dict], prep: dict | None = None) -> dict:
        return {"board": scramble(rng, SIZES[0]),
                "speech": "I scrambled my puzzle box. Put it back together. All of you. Together. Good luck with that."}

    def ai_prompt(self, host: str, profile: str, script: dict, recent_scripts: list[dict]) -> str:
        return speech_prompt(host, profile, (
            f"In a Discord channel game, {host} has scrambled a sliding tile puzzle and is challenging the whole "
            "channel to solve it together by pressing buttons. Every time they solve it, a bigger one appears."
        ))

    def apply_ai(self, script: dict, data: dict) -> dict:
        return {**script, "speech": clean_line(data.get("speech"), 300)}

    def initial_state(self, script: dict, now: float) -> dict:
        return {"round": 1, "board": list(script["board"]), "moves": 0, "total_moves": 0, "movers": {},
                "round_movers": [], "last_press": {}, "last_move": None, "solves": []}

    def engagement(self, ev: Event) -> int:
        return len(ev.state.get("movers", {}))

    def opening(self, ev: Event) -> str:
        return ev.script["speech"]

    def buttons(self, ev: Event) -> tuple[Button, ...]:
        return _BUTTONS

    def on_button(self, ev: Event, press: Press, rng: random.Random) -> ButtonResult:
        state = ev.state
        if press.action not in ARROWS:
            return ButtonResult(private="That doesn't do anything.")
        uid = str(press.user_id)
        if press.at - state["last_press"].get(uid, 0) < PRESS_COOLDOWN_SECONDS:
            return ButtonResult()
        if not slide(state["board"], press.action):
            return ButtonResult(private="No tile can slide that way right now.")
        state["last_press"][uid] = press.at
        state["moves"] += 1
        state["total_moves"] += 1
        state["last_move"] = {"name": press.user_name, "action": press.action}
        mover = state["movers"].setdefault(uid, {"name": press.user_name, "moves": 0})
        mover["name"] = press.user_name
        mover["moves"] += 1
        if uid not in state["round_movers"]:
            state["round_movers"].append(uid)
        size = int(len(state["board"]) ** 0.5)
        if state["board"] != solved_board(size):
            return ButtonResult(Outcome(changed=True))
        state["solves"].append({"round": state["round"], "size": size, "moves": state["moves"],
                                "people": len(state["round_movers"]), "by": press.user_name})
        state["round"] += 1
        state["board"] = scramble(rng, size_for_round(state["round"]))
        state["moves"] = 0
        state["round_movers"] = []
        state["last_move"] = None
        return ButtonResult(Outcome(changed=True, bump=True))

    def character_context(self, ev: Event, character: str) -> str:
        state = ev.state
        solved = len(state["solves"])
        size = int(len(state["board"]) ** 0.5)
        return (f"TODAY IN THIS CHANNEL: {ev.host} scrambled a sliding tile puzzle everyone is solving together. "
                f"They've solved {solved} so far and are on round {state['round']}, a {size}x{size} board.")

    def panel(self, ev: Event) -> Panel:
        state = ev.state
        size = int(len(state["board"]) ** 0.5)
        top = f"**Round {state['round']}** · {size}x{size}\n{render(state['board'])}\n"
        last = state["last_move"]
        if last:
            top += f"Last move: {ARROWS[last['action']]} by **{last['name']}** · {state['moves']} moves this round\n"
        top += (f"\nGet the tiles back in order, gap in the bottom-right corner. Each button slides a tile into "
                f"the gap. Anyone can play. Solve it and a bigger one appears.")
        fields = []
        if state["solves"]:
            fields.append(("🏆 Solved today", "\n".join(
                f"{s['size']}x{s['size']} in {s['moves']} moves by {s['people']} people, last tile **{s['by']}**"
                for s in state["solves"][-5:]
            )))
        movers = sorted(state["movers"].values(), key=lambda m: m["moves"], reverse=True)[:5]
        if movers:
            fields.append(("🧩 Most slides", "\n".join(f"**{m['name']}** · {m['moves']}" for m in movers)))
        return Panel("🧩 Shared puzzle", top, COLOR, tuple(fields))

    def debug(self, ev: Event) -> str:
        state = ev.state
        return (f"🧩 Round {state['round']}, board now:\n{render(state['board'])}\n{state['moves']} moves this round, "
                f"{state['total_moves']} today by {len(state['movers'])} people. Solved {len(state['solves'])} time(s).")

    def recap(self, ev: Event) -> str:
        state = ev.state
        solves = state["solves"]
        if not solves:
            return f"🌙 **Shared puzzle** is over. Unsolved after {state['total_moves']} moves. {ev.host} looks smug."
        biggest = max(s["size"] for s in solves)
        return (f"🌙 **Shared puzzle** is over. Solved {len(solves)} time(s), up to {biggest}x{biggest}, "
                f"with {state['total_moves']} moves by {len(state['movers'])} people.")
