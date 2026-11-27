"""The one import for a model: state, every action (flagged if it's legal now), and act(name).

    import sys; sys.path.insert(0, "../harness")
    from bloons.env import ACTIONS, Bot

    bot = Bot("monkey_meadow", "medium", hero="quincy")   # game open on that map
    s = bot.state()            # GameState (s.to_vector() / s.grid_image() for the network)
    bot.take_reward()          # reward since the last take_reward(), over any number of state() calls
                               # (+1 per round survived, -0.10 per life lost, -10 defeat)
    bot.reward                 # just the part from the last state() call
    acts = bot.actions()       # {name: available} in ACTIONS order; list(acts.values()) is the mask
    r = bot.act("upgrade 3 2") # or bot.act(index into ACTIONS) -> ActionResult(ok, reason, cost, value)
    bot.restart()              # new game on the same map (after a win/loss, or mid-game)
    maps, difficulties = Bot.options()   # what Bot(map, difficulty) can be started on

Action names (fixed list, so ACTIONS[i] is model output i):
    start_round | hero_level | sell hero
    select <tower>|hero     pick what the next 'place' puts down (tower from obs.json tower_kinds,
                            or the hero chosen in Bot(hero=...)); harness-side, no game click.
                            Shown in the obs vector's 'selected' segment.
    place <i> <j>           place the selected tower at grid cell column i, row j; clears it on success
    upgrade <slot> <path>   tower slot 0-29 (GameState.slots), path 0 top / 1 mid / 2 bottom
    sell <slot>
    ability <slot>          ability bar slot
    wait                    do nothing this step (always available; last index)

"Available" is what the harness knows without touching the game (money, crosspath rules,
cooldowns, the placeable masks); the game can still refuse a spot, and act() then returns
ok=False with the reason.
"""
import json
import time
from pathlib import Path

from . import guards, obsvec
from .harness import DIFFICULTIES, HERO_TID, BloonsHarness, playable_maps
from .placement import placeable
from .result import ActionResult

SPEC = obsvec.load_spec()
_G = SPEC["grid"]
CELLS = [(i, j) for j in range(_G["ny"]) for i in range(_G["nx"])]
_XY = {c: obsvec.cell_centre(*c, SPEC) for c in CELLS}
ACTIONS = (["start_round", "hero_level", "sell hero"]
           + [f"select {k}" for k in SPEC["tower_kinds"] + ["hero"]]
           + [f"place {i} {j}" for i, j in CELLS]
           + [f"upgrade {s} {p}" for s in range(SPEC["tower_slots"]) for p in range(3)]
           + [f"sell {s}" for s in range(SPEC["tower_slots"])]
           + [f"ability {a}" for a in range(SPEC["ability_slots"])]
           + ["wait"])                           # last, so the indices before it never shift


class Bot:
    selected = None                              # a tower kind or 'hero': what 'place i j' puts down
    log, game_reward, steps, fails = None, 0.0, 0, 0   # games.jsonl and this game's running totals

    def __init__(self, map_name="monkey_meadow", difficulty="easy", hero=None, game=None, sell=True,
                 max_towers=9, max_per_kind=2, overwrite_save=True, log="auto", **kw):
        """`game`: default the real one (platform.Game); tests pass a fake. `kw` go to BloonsHarness.
        `sell=False` never marks a sell action available; `max_towers`: no place action is
        available once that many towers (hero not counted) are down; `max_per_kind`: a tower
        kind can't be selected once that many of it are down. All only mask, so
        ACTIONS and the obs vector keep their sizes. `overwrite_save`: h.new_game() and
        restart() replace an existing save on the map instead of failing 'save_exists'.
        `log`: JSON-lines file getting one line per round end and per game end (win/loss);
        'auto' = harness/logs/games.jsonl with the real game, none with a test fake."""
        if log == "auto":
            log = Path(__file__).resolve().parents[1] / "logs" / "games.jsonl" if game is None else None
        self.log = log
        self.game_reward, self.steps, self.fails = 0.0, 0, 0
        self.allow_sell, self.max_towers, self.max_per_kind = sell, max_towers, max_per_kind
        if game is None:
            from .platform import Game
            game = Game()
        self.h = h = BloonsHarness(game, map_name, difficulty, hero=hero, **kw)
        h.overwrite_save = overwrite_save
        self.last, self.reward, self.lives0, self.pending = None, 0, None, 0
        cell =lambda i, j: _XY[int(i), int(j)]  # noqa: E731
        self.do = {
            "start_round": h.start_round,
            "hero_level": h.buy_hero_level,
            "select": self._select,
            "place": lambda i, j: self._place(*cell(i, j)),
            "upgrade": lambda s, p: h.upgrade(self._tid(s), int(p)),
            "sell": lambda s: h.sell(HERO_TID if s == "hero" else self._tid(s)),
            "ability": lambda a: h.use_ability(int(a)),
            "wait": lambda: ActionResult(True, "wait", 0),
        }

    def restart(self):
        """Restart the current game (from play, pause or the defeat screen) -> ActionResult.
        Clears the reward baseline so the new game doesn't inherit the old one's lives."""
        r = self.h.restart()
        if not r and r.reason.startswith("not_in_game"):   # victory screens have no Restart
            r = self.h.new_game()                # same map/difficulty; overwrites per Bot(overwrite_save)
        if r:
            self.last, self.reward, self.lives0, self.selected = None, 0, None, None
            self.game_reward, self.steps, self.fails = 0.0, 0, 0
        return r

    @staticmethod
    def options():
        """(maps, difficulties) a game can be started on: every map with a data file and
        easy / medium / hard. Bot.options() works without a game open."""
        return playable_maps(), list(DIFFICULTIES)

    def _select(self, k):
        self.selected = k
        return ActionResult(True, "selected", 0)

    def _place(self, x, y):
        k = self.selected
        if k is None:
            return ActionResult(False, "nothing_selected")
        r = self.h.place_hero(x, y) if k == "hero" else self.h.place_tower(k, x, y)
        if r:
            self.selected = None
        return r

    def _tid(self, slot):
        return self.h.slots[int(slot)]          # None (empty slot) -> the guard says 'no_tower'

    def state(self):
        """Read the screen: a fresh GameState (also kept as self.last). Call it every step.
        Also sets self.reward, which is the reward earned since the previous state() call."""
        start = prev = self.last
        self.last = self.h.observe()
        self.reward = self._reward(prev, self.last)
        if self.h.prompt_actions.get(self.last.screen):   # level-up, pause, hints...: clear it
            self.h.handle_prompts()                        # and read again; keep both rewards
            prev, self.last = self.last, self.h.observe()
            self.reward += self._reward(prev, self.last)
        self.pending += self.reward
        self.last.selected = self.selected
        self._log(start, self.last)
        return self.last

    def _log(self, prev, s):
        """One line on a game's first read, each round counted and its win/loss (once: outcome
        is sticky); a loss also saves a screenshot next to the log."""
        self.game_reward += self.reward
        ended = s.outcome if s.outcome != getattr(prev, "outcome", None) else None
        rounds = s.rounds_done > getattr(prev, "rounds_done", 0)
        event = ended or ("start" if prev is None else "round" if rounds else None)
        if not self.log or not event:
            return
        h = self.h
        line = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event, "screen": s.screen,
                "map": h.map_name, "difficulty": h.difficulty, "rounds_done": s.rounds_done,
                "lives": s.lives, "money": s.money, "towers": len(h.registry),
                "game_reward": round(self.game_reward, 3), "steps": self.steps, "failed_acts": self.fails}
        Path(self.log).parent.mkdir(parents=True, exist_ok=True)
        if ended == "loss":
            line["shot"] = self._shot(Path(self.log).parent / f"loss_{time.strftime('%Y%m%d_%H%M%S')}_{h.map_name}.png")
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        if ended:
            self.game_reward, self.steps, self.fails = 0.0, 0, 0

    def _shot(self, path):
        """Half-size screenshot of the game -> its file name, or None if no frame."""
        import cv2
        f = self.h.game.grab()
        if f is None:
            return None
        img = f.content_bgr()
        cv2.imwrite(str(path), cv2.resize(img, None, fx=0.5, fy=0.5))
        return path.name

    def take_reward(self):
        """Everything earned since the last take_reward(), however many state() calls that
        spans; then resets to 0. Call it once per stored transition so no reward is lost.
        restart() keeps it, so a defeat's penalty can still be taken after restarting."""
        r, self.pending = self.pending, 0
        return r

    R_ROUND, R_LIFE, R_DEFEAT = 1.0, -0.10, -10.0   # per round survived / per life lost / defeat

    def _reward(self, prev, s):
        """Round end: R_ROUND + R_LIFE per life lost that round. Defeat: R_DEFEAT.
        Lives lost can't exceed the lives you have, so leaking always beats dying.
        Money is never part of it."""
        new_outcome = s.outcome if s.outcome != getattr(prev, "outcome", None) else None
        if new_outcome == "loss":
            self.lives0 = None                   # Continue resets lives; re-read the baseline
            return self.R_DEFEAT
        r = 0
        # the final round ends as 'win', sometimes after its own round_ended: pay it once
        won_new_round = new_outcome == "win" and s.rounds_done > getattr(prev, "rounds_done", 0)
        if s.round_ended or won_new_round:
            # ponytail: unreadable lives count as no lives lost; the HUD filter makes that rare
            lost = max(0, self.lives0 - s.lives) if None not in (s.lives, self.lives0) else 0
            r = self.R_ROUND + self.R_LIFE * lost
        if s.lives is not None and (s.round_ended or self.lives0 is None):
            self.lives0 = s.lives                # baseline = lives at the last round end
        return r

    def actions(self):
        """{name: available} for every name in ACTIONS, from the last state()."""
        s = self.last or self.state()
        h = self.h
        ok = dict.fromkeys(ACTIONS, False)
        ok["wait"] = True                        # always legal, so the mask is never all False
        slot = {t: i for i, t in enumerate(h.slots) if t is not None} | {HERO_TID: "hero"}
        full = len(slot) - 1 >= self.max_towers         # -1: the hero entry
        kinds = [t.kind for tid, t in h.registry.items() if tid != HERO_TID]
        for a in guards.available_actions(h.guard_state()):
            kind = a["action"]
            if kind in ("buy_tower", "place_hero"):
                k = a.get("kind") or "hero"
                if k != "hero" and (full or kinds.count(k) >= self.max_per_kind):
                    continue
                classes = h.mask_classes_of(h.hero_choice if k == "hero" else k)
                cells = [c for c, xy in _XY.items() if placeable(s.placeable, classes, *xy)]
                if cells and k != self.selected:     # reselecting is a wasted step
                    ok[f"select {k}"] = True
                if k == self.selected:
                    for i, j in cells:
                        ok[f"place {i} {j}"] = True
            elif kind == "upgrade":
                ok[f"upgrade {slot.get(a['tid'])} {a['path']}"] = True
            elif kind == "sell":
                if self.allow_sell:
                    ok[f"sell {slot.get(a['tid'])}"] = True
            elif kind == "use_ability":
                ok[f"ability {a['slot']}"] = True
            else:                                # start_round, buy_hero_level
                ok[{"buy_hero_level": "hero_level"}.get(kind, kind)] = True
        return {n: ok[n] for n in ACTIONS}       # drops past-the-list names (21st tower, 9th ability)

    def act(self, name):
        """Run one action by name ('select dart_monkey', then 'place 5 7') or ACTIONS index -> ActionResult."""
        if isinstance(name, int):
            name = ACTIONS[name]
        verb, *args = name.split()
        r = self.do[verb](*args)
        self.steps += 1
        self.fails += not r
        return r
