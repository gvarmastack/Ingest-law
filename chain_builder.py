"""
chain_builder.py
================
STEP 2 of final assembly.

Reads act_compliance_enriched.json and builds the full
dependency graph for every compliance activity.

Sources of dependency data:
  1. depends_on[] / enables[] from Act extraction (Phase 1)
  2. New activities with depends_on[] resolved by assembler
  3. dependencies_revealed[] from Rules enrichment

What it produces:
  - Full upstream chain for every activity
    (all prerequisites, transitively)
  - Full downstream chain for every activity
    (everything this enables, transitively)
  - Validation — broken links, circular dependencies
  - compliance_chains index

Usage:
  python chain_builder.py
      --enriched_file  output/act_compliance_enriched.json
      --output_file    output/act_compliance_chained.json
"""

import json
import argparse
from pathlib import Path
from collections import defaultdict, deque


# ─────────────────────────────────────────────────────────────────────────────
# BUILD GRAPH
# ─────────────────────────────────────────────────────────────────────────────

def build_graph(act_data: dict) -> tuple:
    """
    Build directed dependency graph from all activities.

    Returns:
      activity_index  — {activity_id: activity_dict}
      graph_fwd       — {activity_id: [activities it enables]}
      graph_rev       — {activity_id: [activities it depends on]}
    """
    activity_index = {}
    graph_fwd      = defaultdict(list)  # A → enables → B
    graph_rev      = defaultdict(list)  # A → depends_on → B

    # Collect all activities
    for sec in act_data.get("sections", []):
        for act in sec.get("compliance_activities", []):
            aid = act.get("activity_id")
            if aid:
                activity_index[aid] = act

    # Build edges from depends_on / enables
    for aid, act in activity_index.items():

        # Forward edges from enables[]
        for target in act.get("enables", []):
            if target and target != aid:
                graph_fwd[aid].append(target)
                graph_rev[target].append(aid)

        # Reverse edges from depends_on[]
        for source in act.get("depends_on", []):
            if source and source != aid:
                graph_rev[aid].append(source)
                graph_fwd[source].append(aid)

        # Edges from dependencies_revealed[] in rules_enrichment
        for enrichment in act.get("rules_enrichment", []):
            for dep_sec in enrichment.get("dependencies_revealed", []):
                # dep_sec is like "section 92" or "92"
                dep_sec_no = dep_sec.replace("section ", "").strip()
                # Find activities in that section
                # (lightweight: just note the section dependency)
                # Full resolution happens in final_assembler

    # Deduplicate edges
    for aid in graph_fwd:
        graph_fwd[aid] = list(dict.fromkeys(graph_fwd[aid]))
    for aid in graph_rev:
        graph_rev[aid] = list(dict.fromkeys(graph_rev[aid]))

    print(f"Graph built: {len(activity_index)} nodes, "
          f"{sum(len(v) for v in graph_fwd.values())} edges")
    return activity_index, graph_fwd, graph_rev


# ─────────────────────────────────────────────────────────────────────────────
# COMPUTE FULL CHAINS (BFS)
# ─────────────────────────────────────────────────────────────────────────────

def bfs_chain(start: str, graph: dict, max_depth: int = 20) -> list:
    """
    BFS traversal from start node.
    Returns all reachable nodes (excluding start).
    Stops at max_depth to prevent infinite loops.
    """
    visited = set()
    queue   = deque([(start, 0)])
    chain   = []

    while queue:
        node, depth = queue.popleft()
        if node in visited or depth > max_depth:
            continue
        visited.add(node)
        if node != start:
            chain.append(node)
        for neighbor in graph.get(node, []):
            if neighbor not in visited:
                queue.append((neighbor, depth + 1))

    return chain


def compute_chains(activity_index: dict,
                   graph_fwd: dict,
                   graph_rev: dict) -> tuple:
    """
    Compute full upstream and downstream chains for every activity.
    Returns (upstream_chains, downstream_chains) dicts.
    """
    upstream   = {}  # {aid: [all prerequisites transitively]}
    downstream = {}  # {aid: [all that this enables transitively]}

    for aid in activity_index:
        upstream[aid]   = bfs_chain(aid, graph_rev)
        downstream[aid] = bfs_chain(aid, graph_fwd)

    return upstream, downstream


# ─────────────────────────────────────────────────────────────────────────────
# VALIDATE GRAPH
# ─────────────────────────────────────────────────────────────────────────────

def validate_graph(activity_index: dict,
                   graph_fwd: dict,
                   graph_rev: dict) -> dict:
    """
    Check for:
      - Broken links (references to non-existent activity IDs)
      - Self-loops
      - Cycles (circular dependencies)
    """
    issues = {
        "broken_links": [],
        "self_loops":   [],
        "cycles":       [],
    }

    all_ids = set(activity_index.keys())

    # Check all edges
    for aid in activity_index:
        act = activity_index[aid]

        for target in act.get("enables", []):
            if target and target not in all_ids:
                issues["broken_links"].append({
                    "from": aid, "to": target, "type": "enables"
                })
            if target == aid:
                issues["self_loops"].append(aid)

        for source in act.get("depends_on", []):
            if source and source not in all_ids:
                issues["broken_links"].append({
                    "from": aid, "to": source, "type": "depends_on"
                })

    # Check for cycles using DFS
    WHITE, GREY, BLACK = 0, 1, 2
    color = {aid: WHITE for aid in all_ids}

    def dfs(node):
        color[node] = GREY
        for neighbor in graph_fwd.get(node, []):
            if neighbor not in color:
                continue
            if color[neighbor] == GREY:
                issues["cycles"].append(
                    f"Cycle detected involving {node} → {neighbor}"
                )
            elif color[neighbor] == WHITE:
                dfs(neighbor)
        color[node] = BLACK

    for aid in all_ids:
        if color.get(aid) == WHITE:
            dfs(aid)

    return issues


# ─────────────────────────────────────────────────────────────────────────────
# BUILD COMPLIANCE CHAINS INDEX
# ─────────────────────────────────────────────────────────────────────────────

def build_chains_index(activity_index: dict,
                       upstream: dict,
                       downstream: dict) -> list:
    """
    Build a human-readable compliance chains index.
    A chain is a sequence of activities that must be done in order.
    Identifies chain heads (activities with no prerequisites).
    """
    chains = []
    chain_id = 1

    # Find chain heads — activities with no upstream dependencies
    for aid, act in activity_index.items():
        if not upstream.get(aid) and downstream.get(aid):
            # This is a chain head
            chain = {
                "chain_id":          f"CHAIN_{chain_id:03d}",
                "head_activity":     aid,
                "head_title":        act.get("activity_title",
                                             act.get("action_type", "")[:60]),
                "obligated_party":   act.get("obligated_party"),
                "section_no":        aid.split("_")[0] if "_" in aid else "",
                "chain_length":      len(downstream[aid]) + 1,
                "full_chain_ids":    [aid] + downstream[aid],
            }
            chains.append(chain)
            chain_id += 1

    chains.sort(key=lambda x: x["section_no"])
    return chains


# ─────────────────────────────────────────────────────────────────────────────
# ATTACH CHAIN DATA TO ACTIVITIES
# ─────────────────────────────────────────────────────────────────────────────

def attach_chain_data(act_data: dict,
                      upstream: dict,
                      downstream: dict,
                      validation: dict) -> dict:
    """
    Add full chain data to every activity in the act_data.
    """
    broken_set = set(
        item["from"] for item in validation.get("broken_links", [])
    )

    for sec in act_data.get("sections", []):
        for act in sec.get("compliance_activities", []):
            aid = act.get("activity_id")
            if not aid:
                continue

            act["full_upstream_chain"]   = upstream.get(aid, [])
            act["full_downstream_chain"] = downstream.get(aid, [])
            act["chain_depth"]           = len(upstream.get(aid, []))
            act["dependency_status"]     = (
                "broken" if aid in broken_set else "valid"
            )

            if "data_completeness" not in act:
                act["data_completeness"] = {}
            act["data_completeness"]["chain_built"] = True

    return act_data


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Build dependency chains for all compliance activities"
    )
    p.add_argument("--enriched_file", type=Path, required=True,
                   help="act_compliance_enriched.json")
    p.add_argument("--output_file",   type=Path,
                   default=Path("output/act_compliance_chained.json"),
                   help="Output file path")
    args = p.parse_args()

    args.output_file.parent.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("CHAIN BUILDER")
    print("=" * 60)

    with open(args.enriched_file, encoding="utf-8") as f:
        act_data = json.load(f)

    # Build graph
    print("Building dependency graph...")
    activity_index, graph_fwd, graph_rev = build_graph(act_data)

    # Validate
    print("Validating graph...")
    validation = validate_graph(activity_index, graph_fwd, graph_rev)
    print(f"  Broken links:  {len(validation['broken_links'])}")
    print(f"  Self-loops:    {len(validation['self_loops'])}")
    print(f"  Cycles:        {len(validation['cycles'])}")
    if validation["broken_links"]:
        for bl in validation["broken_links"][:5]:
            print(f"  BROKEN: {bl['from']} → {bl['to']} ({bl['type']})")

    # Compute chains
    print("Computing full chains...")
    upstream, downstream = compute_chains(activity_index, graph_fwd, graph_rev)

    # Stats
    chained = sum(1 for aid in activity_index
                  if upstream.get(aid) or downstream.get(aid))
    print(f"  Activities in chains: {chained}/{len(activity_index)}")
    print(f"  Isolated activities:  {len(activity_index) - chained}")

    # Build chains index
    chains_index = build_chains_index(activity_index, upstream, downstream)
    print(f"  Compliance chains:    {len(chains_index)}")

    # Attach to activities
    act_data = attach_chain_data(act_data, upstream, downstream, validation)

    # Add metadata
    act_data["chain_index"]       = chains_index
    act_data["graph_validation"]  = validation

    # Save
    with open(args.output_file, "w", encoding="utf-8") as f:
        json.dump(act_data, f, indent=2, ensure_ascii=False)

    print()
    print(f"Output saved: {args.output_file}")
    print("=" * 60)


if __name__ == "__main__":
    main()