"""Use the same work fingerprints as 02 to plan only unfinished categories."""
import json
from datetime import datetime, timezone
import os
from pathlib import Path

from incremental_category_search import due, load_json, search_entries


def catalog_progress(parameters, configs, states, *, only_due=False):
    stamp = datetime.now(timezone.utc).isoformat()
    files = sorted(parameters.glob("*.json"))
    if not files:
        raise ValueError(f"No category parameters in {parameters}")
    result = {}
    for path in files:
        category = path.stem
        works = load_json(path, {}).get("works", [])
        if not works or not (configs / path.name).is_file():
            raise ValueError(f"Missing works or configuration for {category}")
        policy = load_json(configs / path.name, {})
        previous = load_json(states / path.name, {})
        entries = search_entries(works, policy, previous)
        pending = sum((due(entry,stamp) if only_due else entry["status"]=="pending") for entry in entries.values())
        result[category] = (len(entries), pending)
    return result


if __name__ == "__main__":
    progress = catalog_progress(Path("parameters/catalog/zh-Hans"), Path("config/categories"),
                                Path("state/search/zh-Hans"),only_due=True)
    categories = [category for category, (_, pending) in progress.items() if pending]
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"categories={json.dumps(categories)}\n")
        # Increase the batch size when only a few categories are left.
        output.write(f"batch_size={90 if len(categories) <= 4 else 30}\n")
    for category, (total, pending) in progress.items():
        print(f"{category}: {pending}/{total} pending")
