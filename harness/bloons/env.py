"""The one import for a model: state, every action (flagged if it's legal now), and act(name).

    import sys; sys.path.insert(0, "../harness")
    from bloons.env import ACTIONS, Bot

    bot = Bot("monkey_meadow", "medium", hero="quincy")   # game open on that map
    s = bot.state()            # GameState (s.to_vector() / s.grid_image() for the network)
    bot.take_reward()          # reward since the last take_reward(), over any number of state() calls
                               # (+1 per round survived, -0.05 per life lost, -10 defeat)
    bot.reward                 # just the part from the last state() call
    acts = bot.actions()       # {name: available} in ACTIONS order; list(acts.values()) is the mask
    r = bot.act("upgrade 3 2") # or bot.act(index into ACTIONS) -> ActionResult(ok, reason, cost, value)
    bot.restart()              # new game on the same map (after a win/loss, or mid-game)

Action names (fixed list, so ACTIONS[i] is model output i):
    start_round | hero_level | sell hero
    place <tower> <i> <j>   tower from obs.json tower_kinds, at grid cell column i, row j
    hero <i> <j>            place the hero chosen in Bot(hero=...)
    upgrade <slot> <path>   tower slot 0-29 (GameState.slots), path 0 top / 1 mid / 2 bottom
    sell <slot>
    ability <slot>          ability bar slot
    wait                    do nothing this step (always available; last index)

"Available" is what the harness knows without touching the game (money, crosspath rules,
cooldowns, the placeable masks); the game can still refuse a spot, and act() then returns
ok=False with the reason.
"""
from . import guards, obsvec
from .harness import HERO_TID, BloonsHarness
from .placement import placeable
from .result import ActionResult

SPEC = obsvec.load_spec()
_G = SPEC["grid"]
CELLS = [(i, j) for j in range(_G["ny"]) for i in range(_G["nx"])]
_XY = {c: obsvec.cell_centre(*c, SPEC) for c in CELLS}
ACTIONS = (["start_round", "hero_level", "sell hero"]
           + [f"place {k} {i} {j}" for k in SPEC["tower_kinds"] for i, j in CELLS]
           + [f"hero {i} {j}" for i, j in CELLS]
           + [f"upgrade {s} {p}" for s in range(SPEC["tower_slots"]) for p in range(3)]
           + [f"sell {s}" for s in range(SPEC["tower_slots"])]
           + [f"ability {a}" for a in range(SPEC["ability_slots"])]
           + ["wait"])                           # last, so the indices before it never shift


class Bot:
    def __init__(self, map_name="monkey_meadow", difficulty="easy", hero=None, game=None, sell=True,
                 max_towers=15, **kw):
        """`game`: default the real one (platform.Game); tests pass a fake. `kw` go to BloonsHarness.
        `sell=False` never marks a sell action available; `max_towers`: no place action is
        available once that many towers (hero not counted) are down. Both only mask, so
        ACTIONS and the obs vector keep their sizes."""
        self.allow_sell, self.max_towers = sell, max_towers
        if game is None:
            from .platform import Game
            game = Game()
        self.h = h = BloonsHarness(game, map_name, difficulty, hero=hero, **kw)
        self.last, self.reward, self.lives0, self.pending = None, 0, None, 0
        cell =lambda i, j: _XY[int(i), int(j)]  # noqa: E731
        self.do = {
            "start_round": h.start_round,
            "hero_level": h.buy_hero_level,
            "place": lambda k, i, j: h.place_tower(k, *cell(i, j)),
            "hero": lambda i, j: h.place_hero(*cell(i, j)),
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
            r = self.h.new_game()                # same map/difficulty; never overwrites a save
        if r:
            self.last, self.reward, self.lives0 = None, 0, None
        return r

    def _tid(self, slot):
        return self.h.slots[int(slot)]          # None (empty slot) -> the guard says 'no_tower'

    def state(self):
        """Read the screen: a fresh GameState (also kept as self.last). Call it every step.
        Also sets self.reward, which is the reward earned since the previous state() call."""
        prev, self.last = self.last, self.h.observe()
        self.reward = self._reward(prev, self.last)
        if self.h.prompt_actions.get(self.last.screen):   # level-up, pause, hints...: clear it
            self.h.handle_prompts()                        # and read again; keep both rewards
            prev, self.last = self.last, self.h.observe()
            self.reward += self._reward(prev, self.last)
        self.pending += self.reward
        return self.last

    def take_reward(self):
        """Everything earned since the last take_reward(), however many state() calls that
        spans; then resets to 0. Call it once per stored transition so no reward is lost.
        restart() keeps it, so a defeat's penalty can still be taken after restarting."""
        r, self.pending = self.pending, 0
        return r

    R_ROUND, R_LIFE, R_DEFEAT = 1.0, -0.05, -10.0   # per round survived / per life lost / defeat

    def _reward(self, prev, s):
        """Round end: R_ROUND + R_LIFE per life lost that round. Defeat: R_DEFEAT.
        Lives lost can't exceed the lives you have, so leaking always beats dying.
        Money is never part of it."""
        new_outcome = s.outcome if s.outcome != getattr(prev, "outcome", None) else None
        if new_outcome == "loss":
            self.lives0 = None                   # Continue resets lives; re-read the baseline
            return self.R_DEFEAT
        r = 0
        if s.round_ended or new_outcome == "win":    # the final round ends as 'win', not round_ended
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
        for a in guards.available_actions(h.guard_state()):
            kind = a["action"]
            if kind in ("buy_tower", "place_hero"):
                k = a.get("kind")
                if k and full:
                    continue
                classes = h.mask_classes_of(k or h.hero_choice)
                for (i, j), xy in _XY.items():
                    if placeable(s.placeable, classes, *xy):
                        ok[f"place {k} {i} {j}" if k else f"hero {i} {j}"] = True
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
        """Run one action by name ('place dart_monkey 5 7') or ACTIONS index -> ActionResult."""
        if isinstance(name, int):
            name = ACTIONS[name]
        verb, *args = name.split()
        return self.do[verb](*args)
