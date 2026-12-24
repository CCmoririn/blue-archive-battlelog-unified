"""Expanding-window evaluation of unfiltered top-five recommendations.

Run: python -B tools/evaluate_rankings.py SNAPSHOT REPORT_DIR
Only aggregate counts are written. Completed folds can be reused after interruption.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from battlelog_defense import (OutcomeModel, _master_tags, score_distribution,
                               use_placement_matchups)
from tools.compare_matchups import dataset, split


def windows(games):
    cuts = sorted({len(split(games, i / 10)[0]) for i in range(4, 10)} | {len(games)})
    for start, end in zip(cuts, cuts[1:]):
        if start:
            yield games[:start], games[start:end]


def rankings(train, master, matched=None):
    counts = Counter(b.defense for b in train)
    wins = Counter(b.defense for b in train if b.win)
    defenses = sorted(counts)
    targets = sorted({b.attack for b in train})
    weights = np.full(len(targets), 1 / len(targets))
    prior = sum(wins.values()) / len(train)

    def order(values):
        scores = dict(zip(defenses, values))
        return sorted(defenses, key=lambda d: (-scores[d], -counts[d], d))

    result = {
        'raw': order([wins[d] / counts[d] for d in defenses]),
        'smoothed': order([(wins[d] + 8*prior) / (counts[d]+8) for d in defenses]),
        'frequent': order([counts[d] for d in defenses]),
    }
    for enabled in (False, True):
        if enabled and not use_placement_matchups(train):
            stats = previous
        else:
            model = OutcomeModel(positions=enabled, range_cover=enabled).fit(train, master)
            matrix = model.predict_matrix(targets, defenses)
            stats = [score_distribution(p, weights) for p in matrix.T]
        if matched is not None:
            for attack, (games, wins_by_team) in matched.items():
                row = matrix[targets.index(attack)]
                ordered = [team for team in order(row) if team in games]
                for i, a in enumerate(ordered):
                    for b in ordered[i+1:]:
                        diff = wins_by_team[a]*games[b] - wins_by_team[b]*games[a]
                        if diff:
                            key = 'matched_v2' if enabled else 'matched_v1'
                            result.setdefault(key, Counter()).update(pairs=1, good=int(diff > 0))
        if not enabled:
            previous = stats
            result['v1'] = order([s['score'] for s in stats])
        else:
            result['v2'] = order([s['score'] for s in stats])
            # Keep scores intact. Check whether a separate evidence-first list
            # would cover more observed matchups without hiding sparse teams.
            for minimum in (3, 5):
                result[f'min{minimum}'] = sorted(result['v2'], key=lambda d: counts[d] < minimum)
            result['mean'] = order([s['mean'] for s in stats])
            result['tail50'] = order([.5*(s['mean']+s['tail']) for s in stats])
    return result


def matched_attacks(train, future):
    """Rank against a specified six-person attack known before the cutoff.

    Compare one team pair once per attack within each window. Equal observed
    rates provide no order. Outcomes for unseen teams are never imputed.
    """
    counts = Counter(b.defense for b in train)
    known = {b.attack for b in train}
    games, wins = {}, {}
    for b in future:
        if b.attack in known and b.defense in counts:
            games.setdefault(b.attack, Counter())[b.defense] += 1
            wins.setdefault(b.attack, Counter())[b.defense] += b.win
    return {a: (games[a], wins[a]) for a in games if len(games[a]) >= 2}


def evaluate(order, future):
    # Missing teams have unknown outcomes. Never replace them with later ranks.
    totals = Counter(b.defense for b in future)
    wins = Counter(b.defense for b in future if b.win)
    top = [d for d in order[:5] if totals[d]]
    seen = [d for d in order if totals[d]]
    out = dict(slots=min(5, len(order)), observed=len(top),
               games=sum(totals[d] for d in top), wins=sum(wins[d] for d in top),
               rate_sum=sum(wins[d]/totals[d] for d in top),
               first_games=totals[order[0]], first_wins=wins[order[0]],
               first_seen=int(bool(totals[order[0]])),
               known_games=sum(totals[d] for d in seen), known_wins=sum(wins[d] for d in seen),
               known_teams=len(seen), known_rate_sum=sum(wins[d]/totals[d] for d in seen))
    good = pairs = 0
    for i, a in enumerate(seen):
        for b in seen[i+1:]:
            diff = wins[a]*totals[b] - wins[b]*totals[a]
            if diff:
                pairs += 1
                good += int(diff > 0)
    return dict(out, good=good, pairs=pairs)


def run(snapshot, directory):
    inputs = [snapshot, Path(__file__), ROOT/'battlelog_defense.py',
              ROOT/'tools/compare_matchups.py', ROOT/'battlelog_storage.py']
    digest = hashlib.sha256()
    for path in inputs:
        digest.update(path.read_bytes())
    directory = directory / digest.hexdigest()[:16]
    directory.mkdir(parents=True, exist_ok=True)
    data = json.loads(snapshot.read_text(encoding='utf8'))
    master = _master_tags(data['strikerList'])
    print(directory, flush=True)
    for season in ('s10', 's11', 's12'):
        summary = {}
        for train, future in windows(dataset(data, season)):
            path = directory / f'{season}-{len(train)}.json'
            if not path.exists():
                matched = matched_attacks(train, future)
                scores = {name: order if name.startswith('matched_') else evaluate(order, future)
                          for name, order in rankings(train, master, matched).items()}
                report = dict(start=future[0].date[:10], n=len(future),
                              wins=sum(b.win for b in future), scores=scores)
                temp = path.with_suffix('.tmp')
                temp.write_text(json.dumps(report), encoding='utf8')
                temp.replace(path)
            for name, stats in json.loads(path.read_text())['scores'].items():
                summary.setdefault(name, Counter()).update(stats)
        for name, s in summary.items():
            if name.startswith('matched_'):
                print(season, name, s['good'], s['pairs'])
                continue
            print(season, name, f"top1: {s['first_wins']}/{s['first_games']}",
                  f"seen: {s['observed']}/{s['slots']}", f"wins: {s['wins']}/{s['games']}",
                  'macro:', round(s['rate_sum']/s['observed'], 4) if s['observed'] else None,
                  'pairs:', round(s['good']/s['pairs'], 4) if s['pairs'] else None, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    run(args.snapshot, args.directory)
