#!/usr/bin/env python3
"""
Debug script for understanding ResolutionTooDeep cases.

This script provides detailed logging of resolution decisions to help identify
why certain cases hit max_rounds without resolving.

Usage:
    python3 -m pipstyle.debug_resolution --node-id 1567308 --root-node-id 4281348 --subgraph notebook_subgraph
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from typing import Any, Collection, Dict, List, Optional, Set

try:
    from pymongo import MongoClient
    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False
    print("Warning: pymongo not available", file=sys.stderr)

from pipstyle.loader import ResolutionContext, load_context
from pipstyle.provider import (
    DBProvider,
    PREFERENCE_STRATEGY_ORIGINAL,
    PREFERENCE_STRATEGY_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
)
from pipstyle.structures import Candidate, Requirement
from pipstyle.resolvelib.reporters import BaseReporter
from pipstyle.resolvelib.resolvers import (
    ResolutionImpossible,
    ResolutionTooDeep,
    Resolver,
)
from pipstyle.resolvelib.structs import RequirementInformation, State


class DetailedDebugReporter(BaseReporter[Requirement, Candidate, int]):
    """Reporter that logs detailed resolution decisions for debugging."""
    
    def __init__(self, ctx: ResolutionContext, output_file: Optional[str] = None):
        self.ctx = ctx
        self.output_file = output_file
        self.fp = open(output_file, 'w') if output_file else sys.stdout
        
        # Tracking
        self.rounds: List[Dict[str, Any]] = []
        self.current_round: Optional[Dict[str, Any]] = None
        self.pinned_packages: Dict[int, List[int]] = defaultdict(list)  # name_id -> list of node_ids tried
        self.conflict_history: List[Dict[str, Any]] = []
        self.state_snapshots: List[Dict[str, Any]] = []  # Periodic snapshots
        
    def _get_package_name(self, name_id: int) -> str:
        """Get package name from name_id if available."""
        # Try to get from context if we have node_name_id reverse lookup
        # For now, just return name_id
        return f"name_id:{name_id}"
    
    def _get_node_info(self, node_id: int) -> str:
        """Get info about a node."""
        if node_id >= len(self.ctx.node_time):
            return f"node_id:{node_id}(invalid)"
        time = self.ctx.node_time[node_id]
        name_id = self.ctx.node_name_id[node_id] if node_id < len(self.ctx.node_name_id) else None
        return f"node_id:{node_id}(name_id:{name_id},time:{time})"
    
    def starting(self) -> None:
        self.fp.write("=" * 80 + "\n")
        self.fp.write("RESOLUTION STARTING\n")
        self.fp.write("=" * 80 + "\n\n")
        self.fp.flush()
    
    def starting_round(self, index: int) -> None:
        self.current_round = {
            "round": index + 1,
            "pins": [],
            "conflicts": [],
            "requirements_added": [],
        }
        if (index + 1) % 1000 == 0:
            self.fp.write(f"\n[Round {index + 1}] Starting...\n")
            self.fp.flush()
    
    def ending_round(self, index: int, state: State[Requirement, Candidate, int]) -> None:
        if self.current_round:
            self.rounds.append(self.current_round)
            
            # Periodic detailed snapshots
            if (index + 1) % 5000 == 0:
                self._snapshot_state(state, index + 1)
            
            # Summary every 1000 rounds
            if (index + 1) % 1000 == 0:
                self._print_round_summary(index + 1, state)
        
        self.current_round = None
    
    def ending(self, state: State[Requirement, Candidate, int]) -> None:
        self.fp.write("\n" + "=" * 80 + "\n")
        self.fp.write("RESOLUTION SUCCEEDED\n")
        self.fp.write("=" * 80 + "\n")
        self._print_final_state(state)
        self.fp.flush()
        if self.output_file:
            self.fp.close()
    
    def adding_requirement(self, requirement: Requirement, parent: Candidate | None) -> None:
        if self.current_round:
            parent_info = self._get_node_info(parent.node_id) if parent else "ROOT"
            self.current_round["requirements_added"].append({
                "name_id": requirement.name_id,
                "parent": parent_info,
            })
    
    def resolving_conflicts(self, causes: Collection[RequirementInformation[Requirement, Candidate]]) -> None:
        conflict_info = {
            "round": self.current_round["round"] if self.current_round else 0,
            "causes": [],
        }
        
        for cause in causes:
            req_info = {
                "requirement_name_id": cause.requirement.name_id,
                "parent": self._get_node_info(cause.parent.node_id) if cause.parent else "ROOT",
            }
            conflict_info["causes"].append(req_info)
        
        self.conflict_history.append(conflict_info)
        
        if self.current_round:
            self.current_round["conflicts"].append(conflict_info)
        
        # Print conflict details
        self.fp.write(f"\n[Round {conflict_info['round']}] CONFLICT DETECTED:\n")
        for cause in conflict_info["causes"]:
            self.fp.write(f"  - Requirement name_id:{cause['requirement_name_id']} from {cause['parent']}\n")
        self.fp.flush()
    
    def rejecting_candidate(self, criterion: Any, candidate: Candidate) -> None:
        # Track rejected candidates
        name_id = candidate.name_id
        if candidate.node_id not in self.pinned_packages[name_id]:
            self.pinned_packages[name_id].append(candidate.node_id)
    
    def pinning(self, candidate: Candidate) -> None:
        name_id = candidate.name_id
        node_id = candidate.node_id
        
        if self.current_round:
            self.current_round["pins"].append({
                "name_id": name_id,
                "node_id": node_id,
                "node_info": self._get_node_info(node_id),
            })
        
        # Track all attempts
        if node_id not in self.pinned_packages[name_id]:
            self.pinned_packages[name_id].append(node_id)
        
        self.fp.write(f"[Round {self.current_round['round'] if self.current_round else '?'}] PINNING: {self._get_node_info(node_id)} (name_id:{name_id})\n")
        self.fp.flush()
    
    def _snapshot_state(self, state: State[Requirement, Candidate, int], round_num: int) -> None:
        """Take a detailed snapshot of current state."""
        snapshot = {
            "round": round_num,
            "pinned_count": len(state.mapping),
            "criteria_count": len(state.criteria),
            "pinned_packages": {},
            "top_conflicted": [],
        }
        
        # Get pinned packages
        for name_id, candidate in state.mapping.items():
            snapshot["pinned_packages"][name_id] = {
                "node_id": candidate.node_id,
                "node_info": self._get_node_info(candidate.node_id),
            }
        
        # Find packages with most conflicts (most attempts)
        conflict_counts = {
            name_id: len(node_ids) 
            for name_id, node_ids in self.pinned_packages.items()
        }
        top_conflicted = sorted(conflict_counts.items(), key=lambda x: x[1], reverse=True)[:10]
        snapshot["top_conflicted"] = [
            {"name_id": name_id, "attempts": count}
            for name_id, count in top_conflicted
        ]
        
        self.state_snapshots.append(snapshot)
        
        self.fp.write(f"\n{'='*80}\n")
        self.fp.write(f"STATE SNAPSHOT at Round {round_num}\n")
        self.fp.write(f"{'='*80}\n")
        self.fp.write(f"Pinned packages: {snapshot['pinned_count']}\n")
        self.fp.write(f"Criteria (requirements): {snapshot['criteria_count']}\n")
        self.fp.write(f"\nTop conflicted packages (most attempts):\n")
        for item in snapshot["top_conflicted"]:
            self.fp.write(f"  name_id:{item['name_id']}: {item['attempts']} attempts\n")
        self.fp.write(f"\nCurrently pinned:\n")
        for name_id, info in list(snapshot["pinned_packages"].items())[:20]:  # First 20
            self.fp.write(f"  name_id:{name_id} -> {info['node_info']}\n")
        if len(snapshot["pinned_packages"]) > 20:
            self.fp.write(f"  ... and {len(snapshot['pinned_packages']) - 20} more\n")
        self.fp.write(f"{'='*80}\n\n")
        self.fp.flush()
    
    def _print_round_summary(self, round_num: int, state: State[Requirement, Candidate, int]) -> None:
        """Print summary every N rounds."""
        total_conflicts = len(self.conflict_history)
        recent_conflicts = sum(1 for c in self.conflict_history if c["round"] > round_num - 1000)
        
        self.fp.write(f"\n[Summary at Round {round_num}]\n")
        self.fp.write(f"  Total conflicts so far: {total_conflicts}\n")
        self.fp.write(f"  Conflicts in last 1000 rounds: {recent_conflicts}\n")
        self.fp.write(f"  Currently pinned: {len(state.mapping)} packages\n")
        self.fp.write(f"  Active criteria: {len(state.criteria)} requirements\n")
        
        # Check for potential cycles (packages pinned multiple times)
        cycle_suspects = []
        for name_id, attempts in self.pinned_packages.items():
            if len(attempts) > 5:  # Tried many versions
                cycle_suspects.append((name_id, len(attempts)))
        
        if cycle_suspects:
            self.fp.write(f"  Potential cycle suspects (many version attempts):\n")
            for name_id, count in sorted(cycle_suspects, key=lambda x: x[1], reverse=True)[:5]:
                self.fp.write(f"    name_id:{name_id}: {count} different versions tried\n")
        
        self.fp.write("\n")
        self.fp.flush()
    
    def _print_final_state(self, state: State[Requirement, Candidate, int]) -> None:
        """Print final state when resolution succeeds."""
        self.fp.write(f"Final pinned packages: {len(state.mapping)}\n")
        self.fp.write(f"Total rounds: {len(self.rounds)}\n")
        self.fp.write(f"Total conflicts: {len(self.conflict_history)}\n")
        self.fp.write("\nPinned packages:\n")
        for name_id, candidate in state.mapping.items():
            self.fp.write(f"  name_id:{name_id} -> {self._get_node_info(candidate.node_id)}\n")
    
    def print_analysis(self) -> None:
        """Print analysis after resolution completes (or fails)."""
        if not self.output_file:
            return
        
        # Reopen for append
        with open(self.output_file, 'a') as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write("POST-RESOLUTION ANALYSIS\n")
            f.write("=" * 80 + "\n\n")
            
            # Conflict rate over time
            f.write("Conflict rate over time:\n")
            conflicts_per_1000 = defaultdict(int)
            for conflict in self.conflict_history:
                round_num = conflict["round"]
                bucket = (round_num // 1000) * 1000
                conflicts_per_1000[bucket] += 1
            
            for bucket in sorted(conflicts_per_1000.keys()):
                f.write(f"  Rounds {bucket}-{bucket+999}: {conflicts_per_1000[bucket]} conflicts\n")
            
            # Most conflicted packages
            f.write("\nMost conflicted packages (most version attempts):\n")
            conflict_counts = {
                name_id: len(node_ids) 
                for name_id, node_ids in self.pinned_packages.items()
            }
            top_conflicted = sorted(conflict_counts.items(), key=lambda x: x[1], reverse=True)[:20]
            for name_id, count in top_conflicted:
                f.write(f"  name_id:{name_id}: {count} different versions tried\n")
            
            # Recent conflicts
            f.write("\nLast 10 conflicts:\n")
            for conflict in self.conflict_history[-10:]:
                f.write(f"  Round {conflict['round']}: {len(conflict['causes'])} causes\n")
            
            # Early warning signs
            f.write("\n" + "=" * 80 + "\n")
            f.write("EARLY WARNING SIGNS FOR ResolutionTooDeep\n")
            f.write("=" * 80 + "\n\n")
            
            # Check conflict rate
            if len(self.conflict_history) > 0:
                avg_conflicts_per_round = len(self.conflict_history) / max(1, self.rounds[-1]["round"] if self.rounds else 1)
                f.write(f"Average conflicts per round: {avg_conflicts_per_round:.4f}\n")
                if avg_conflicts_per_round > 0.3:
                    f.write("  ⚠️  HIGH conflict rate - resolution likely to hit max_rounds\n")
            
            # Check for packages with many attempts
            high_attempt_packages = [
                (name_id, count) for name_id, count in conflict_counts.items() if count > 10
            ]
            if high_attempt_packages:
                f.write(f"\nPackages with >10 version attempts (potential cycle suspects): {len(high_attempt_packages)}\n")
                f.write("  ⚠️  These packages may be in cycles or have complex constraints\n")
            
            # Check conflict rate trend
            if len(conflicts_per_1000) >= 2:
                recent_buckets = sorted(conflicts_per_1000.keys())[-3:]
                recent_conflicts = [conflicts_per_1000[b] for b in recent_buckets]
                if len(recent_conflicts) >= 2 and recent_conflicts[-1] > recent_conflicts[0] * 1.5:
                    f.write("\n  ⚠️  Conflict rate is INCREASING over time - resolution getting worse\n")
                elif len(recent_conflicts) >= 2 and recent_conflicts[-1] < recent_conflicts[0] * 0.5:
                    f.write("\n  ✓ Conflict rate is DECREASING - resolution may eventually succeed\n")


def debug_resolve(
    ctx: ResolutionContext,
    node_id: int,
    root_node_id: int,
    root_name_id: int,
    time: Optional[int] = None,
    max_rounds: int = 200_000,
    output_file: Optional[str] = None,
    preference_strategy: str = PREFERENCE_STRATEGY_ORIGINAL,
) -> None:
    """Run resolution with detailed debugging."""
    
    # Calculate time if not provided
    if time is None:
        tn = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
        tr = ctx.node_time[root_node_id] if root_node_id < len(ctx.node_time) else None
        if tn is None or tr is None:
            print(f"Error: Cannot determine time for node_id={node_id} or root_node_id={root_node_id}")
            return
        time = max(tn, tr)
    
    start_name_id = ctx.node_name_id[node_id] if node_id < len(ctx.node_name_id) else None
    if start_name_id is None:
        print(f"Error: Cannot determine name_id for node_id={node_id}")
        return
    
    print(f"Debugging resolution:")
    print(f"  node_id: {node_id}")
    print(f"  root_node_id: {root_node_id}")
    print(f"  root_name_id: {root_name_id}")
    print(f"  start_name_id: {start_name_id}")
    print(f"  time: {time}")
    print(f"  max_rounds: {max_rounds}")
    print(f"  preference_strategy: {preference_strategy}")
    if output_file:
        print(f"  Output file: {output_file}")
    print()
    
    # Create provider and reporter
    provider = DBProvider(
        ctx=ctx,
        start_node_id=node_id,
        root_node_id=root_node_id,
        root_name_id=root_name_id,
        t=time,
        failure_cache=None,  # No caching for debugging
        cache_hit_counter=None,
        preference_strategy=preference_strategy,
    )
    
    reporter = DetailedDebugReporter(ctx, output_file=output_file)
    resolver = Resolver(provider, reporter)
    root_requirement = Requirement(name_id=start_name_id, parent=None)
    
    try:
        result = resolver.resolve(requirements=[root_requirement], max_rounds=max_rounds)
        print("\n✓ Resolution SUCCEEDED")
        reporter.print_analysis()
    except ResolutionImpossible as e:
        print(f"\n✗ Resolution IMPOSSIBLE")
        print(f"  Rounds: {reporter.rounds[-1]['round'] if reporter.rounds else 0}")
        print(f"  Conflicts: {len(reporter.conflict_history)}")
        reporter.print_analysis()
    except ResolutionTooDeep as e:
        print(f"\n✗ Resolution TOO DEEP (hit max_rounds={max_rounds})")
        print(f"  Rounds: {len(reporter.rounds)}")
        print(f"  Conflicts: {len(reporter.conflict_history)}")
        reporter.print_analysis()
    except Exception as e:
        print(f"\n✗ Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        reporter.print_analysis()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Debug resolution for a specific node to understand ResolutionTooDeep cases"
    )
    parser.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    parser.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    parser.add_argument("--subgraphs-db", default="subgraphs", help="Database name for subgraph collections")
    
    parser.add_argument("--subgraph", required=True, help="Subgraph collection name")
    parser.add_argument("--node-id", type=int, required=True, help="Node ID to resolve")
    parser.add_argument("--root-node-id", type=int, required=True, help="Root node ID to pin")
    parser.add_argument("--root-bit-index", type=int, default=None, help="Root bit index (for loading root info)")
    
    parser.add_argument("--output", default=None, help="Output file for detailed logs (default: stdout)")
    parser.add_argument("--max-rounds", type=int, default=200_000, help="Max resolution rounds")
    parser.add_argument("--chunk-cache-cap", type=int, default=200_000, help="LRU cap for chunk cache")
    parser.add_argument("--header-cache-cap", type=int, default=500_000, help="LRU cap for header cache")
    parser.add_argument("--chunk-cache-size-threshold", type=int, default=200, help="Only cache chunk 0 when len(dst_ids) < this (default 200)")
    parser.add_argument(
        "--preference-strategy",
        type=str,
        default=PREFERENCE_STRATEGY_ORIGINAL,
        choices=[PREFERENCE_STRATEGY_ORIGINAL, PREFERENCE_STRATEGY_CANDIDATE_COUNT, PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT],
        help=f"Preference strategy for name_id selection: {PREFERENCE_STRATEGY_ORIGINAL} (vanilla), {PREFERENCE_STRATEGY_CANDIDATE_COUNT} (fewer candidates first), {PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT} (hops + candidate count)"
    )
    
    args = parser.parse_args()
    
    if not _HAS_PYMONGO:
        print("Error: pymongo is required", file=sys.stderr)
        sys.exit(1)
    
    # Load context
    print("Loading resolution context...")
    client = MongoClient(args.mongo_uri)
    subgraphs_db = client[args.subgraphs_db]
    
    ctx = load_context(
        mongo_uri=args.mongo_uri,
        pypi_db=args.pypi_db,
        chunk_cache_cap=args.chunk_cache_cap,
        header_cache_cap=args.header_cache_cap,
        chunk_cache_size_threshold=args.chunk_cache_size_threshold,
    )
    
    # Get root_name_id - try from node_id first, then from meta if needed
    root_name_id = None
    if args.root_node_id < len(ctx.node_name_id):
        root_name_id = ctx.node_name_id[args.root_node_id]
    
    if root_name_id is None and args.root_bit_index is not None:
        # Fallback: try to get from meta collection
        try:
            from packaging.utils import canonicalize_name
            meta_coll = subgraphs_db.get_collection(f"{args.subgraph}__meta")
            meta = meta_coll.find_one({})
            if meta:
                root_pkg = meta.get("pkg")
                if root_pkg:
                    root_pkg_canon = canonicalize_name(root_pkg)
                    name_to_id = {v: k for k, v in ctx.name_id_to_name.items()}
                    root_name_id = name_to_id.get(root_pkg_canon)
        except Exception as e:
            print(f"Warning: Could not get root_name_id from meta: {e}")
    
    if root_name_id is None:
        print(f"Error: Cannot determine root_name_id.")
        print(f"  root_node_id={args.root_node_id} is out of range or has no name_id")
        if args.root_bit_index is None:
            print(f"  Try providing --root-bit-index to load from meta collection")
        sys.exit(1)
    
    print(f"Loaded context: {len(ctx.node_time)} nodes")
    print()
    
    # Run debug resolution
    debug_resolve(
        ctx=ctx,
        node_id=args.node_id,
        root_node_id=args.root_node_id,
        root_name_id=root_name_id,
        time=None,  # Auto-calculate
        max_rounds=args.max_rounds,
        output_file=args.output,
        preference_strategy=args.preference_strategy,
    )


if __name__ == "__main__":
    main()
