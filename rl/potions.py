import re

# A live Sim's belt index is the game's slot (Sim() places scenario potions by slot, sync follows the game).


def text_index(text):
    m = re.match(r"potion (\d+)", str(text))
    return int(m.group(1)) if m else None


def held_indices(sim, keep):
    if keep is True:
        return [i for i, _ in sim.belt()]
    if isinstance(keep, (set, frozenset)):
        return [i for i, pid in sim.belt() if pid in keep]
    return []
