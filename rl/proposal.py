HEAD_BIN, HEAD_NB = 2, 75
HEAD_NC = HEAD_NB + 1
WIN_ONLY_TIE = 0.01
LAST_ACT = 2


def win_only_worth(max_hp, tie=WIN_ONLY_TIE):
    mx = max(int(max_hp or 1), 1)
    u = [0.0] + [1.0 + tie * min((b * HEAD_BIN - (HEAD_BIN - 1) / 2.0) / mx, 1.0) for b in range(1, HEAD_NB + 1)]
    return dict(u=u, price_u=[0.0] + [1.0] * HEAD_NB, kind="win only")


def fight_objective(scenario, bosses=(), seen=()):
    enc = str(scenario.get("encounter", ""))
    if not enc.endswith("_BOSS"):
        return None, "linear (win +1 + 0.5 x end HP / max HP, loss -1): HP carries to the next fights"
    act = scenario.get("act")
    tie = f"end HP only a {WIN_ONLY_TIE:.0%} tiebreak"
    if act is None:
        return None, "linear (a boss of an unknown act)"
    if act < LAST_ACT:
        return win_only_worth(scenario.get("max_hp")), f"win only (act {act + 1} boss, the ancient's heal follows; {tie})"
    bosses = [b for b in bosses if b]
    if len(bosses) >= 2:
        final = enc == bosses[-1] and enc != bosses[0]
    elif int(scenario.get("ascension") or 0) >= 10:
        final = any(str(e).endswith("_BOSS") and e != enc for e in seen)
    else:
        final = True
    if final:
        return dict(win_only_worth(scenario.get("max_hp")), final=True), f"win only (the run's final boss; {tie})"
    return None, "linear (the first of the two final bosses: HP carries to the second)"
