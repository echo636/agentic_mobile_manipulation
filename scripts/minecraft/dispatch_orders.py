"""Compile public work orders and private Cuberite fixtures for multi-wave dispatch."""
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "task_designs/minecraft_dispatch/orders.json"
ITEMS = {"stone": 1, "cobblestone": 4, "sand": 12, "iron_ore": 15, "glass": 20,
         "coal": 263, "diamond": 264, "iron_ingot": 265, "string": 287, "feather": 288,
         "flint": 318, "brick": 336, "clay_ball": 337, "paper": 339, "book": 340,
         "emerald": 388, "quartz": 406}
RECIPES = {"stone": "cobblestone", "glass": "sand", "brick": "clay_ball", "iron_ingot": "iron_ore"}
# x, z, and the block ID of each landmark. No coordinates appear in the public order.
BAYS = [(2, 4, 152, "redstone"), (12, 4, 22, "lapis"), (2, 11, 41, "gold"),
        (12, 11, 57, "diamond")]


def compile_order(spec):
    waves = []
    peak = Counter()
    edits = 0
    previous = [{} for _ in spec["waves"][0]]
    if not 2 <= len(previous) <= len(BAYS):
        raise ValueError("Unsupported number of destinations")
    for wave in spec["waves"]:
        if len(wave) != len(previous):
            raise ValueError("Each wave must cover every destination")
        totals = Counter()
        bays = []
        for text, old in zip(wave, previous):
            bay = {}
            for token in text.split():
                name, _, quantity = token.partition(":")
                count = int(quantity or 1)
                if name not in ITEMS or name in bay or not 1 <= count <= 64:
                    raise ValueError(f"Invalid cargo {token}")
                bay[name] = count
            if not bay:
                raise ValueError("A dispatch bay must contain cargo")
            totals.update(bay)
            edits += sum(bay.get(k, 0) != old.get(k, 0) for k in bay.keys() | old.keys())
            bays.append(bay)
        if bays == previous:
            raise ValueError("Consecutive manifests must differ")
        waves.append(bays)
        previous = bays
        peak |= totals
    stock = Counter()
    for name, count in peak.items():
        stock[RECIPES.get(name, name)] += count
    if any(name in RECIPES for name in peak):
        # Enough fuel to start separate batches even if the furnaces cool between visits.
        stock["coal"] = sum(peak[k] for k in RECIPES)
    if max(stock.values()) > 64:
        raise ValueError("A supply stack exceeds one slot")
    labels = [b[3] for b in BAYS[:len(previous)]]
    lines = [
        "Complete each numbered dispatch in order in this same yard. For each wave, the landmark chests "
        "must simultaneously contain exactly the listed items and nothing else. Their contents carry over; "
        "you may withdraw and redistribute items. You may prepare future work at any time. "
        "When a wave is accepted the next dark block on the low progress board turns gold. "
        "Leave the final manifest in place. The two iron-marked supply chests hold the combined stock. "
        "Each destination chest has a pillar of the material in its name immediately behind it."
    ]
    if "coal" in stock:
        lines.append("Two furnaces are available. With coal, cobblestone makes stone, sand makes glass, "
                     "clay balls make bricks, and iron ore makes iron ingots.")
    for index, wave in enumerate(waves, 1):
        manifest = []
        for label, bay in zip(labels, wave):
            manifest.append(label + " chest: " + ", ".join(f"{v} {k}" for k, v in bay.items()))
        lines.append(f"Wave {index}. " + "; ".join(manifest) + ".")
    return dict(id=spec["id"], home=8, jobs=[], score="dispatch", instruction="\n".join(lines),
                waves=waves, stock=dict(stock), bay_item_changes=edits, title=spec["title"])


def load_dispatch_cases():
    return [compile_order(row) for row in json.loads(CATALOG.read_text())]


def priority_dispatch(priority):
    """Two matched worlds. The player learns the issued priority from the signal pillar."""
    first = ["book", "paper"]
    glass = ["book glass:2", "paper"]
    iron = ["book", "paper iron_ingot:2"]
    final = ["book glass:2", "paper iron_ingot:2"]
    middle = {"red": glass, "blue": iron}[priority]
    case = compile_order(dict(id="dispatch_priority_" + priority, title="Priority amendment",
                              waves=[first, middle, final]))
    # The public task and inventory are identical before the signal in both variants.
    common, _ = case["instruction"].split("Wave 1.", 1)
    case["instruction"] = common + (
        "Wave 1. Redstone chest: one book. Lapis chest: one paper. "
        "The provisional second dispatch adds two glass to redstone. "
        "When wave 1 is accepted, the tall signal directly above the first progress block changes "
        "from iron to either redstone or lapis. Redstone confirms the provisional dispatch; "
        "lapis revises wave 2 to add two iron ingots to lapis instead. Keep the wave 1 cargo in place. "
        "Wave 3. Redstone must contain the book and two glass; lapis the paper and two iron ingots."
    )
    case["signal_block"] = {"red": 152, "blue": 22}[priority]
    return case


def fixture_lua(case):
    def lua_counts(items):
        return "{" + ",".join(f"[{ITEMS[k]}]={v}" for k, v in items.items()) + "}"
    bays = BAYS[:len(case["waves"][0])]
    signal = "signal=%d," % case["signal_block"] if "signal_block" in case else ""
    return ("return { " + signal + "bays={" + ",".join("{%d,%d,%d}" % b[:3] for b in bays) +
            "}, stock={" + ",".join("{%d,%d}" % (ITEMS[k], v) for k, v in sorted(case["stock"].items())) +
            "}, waves={" + ",".join("{" + ",".join(lua_counts(b) for b in w) + "}" for w in case["waves"]) + "} }")
