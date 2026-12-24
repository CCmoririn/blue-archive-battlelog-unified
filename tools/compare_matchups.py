"""Offline comparison using anonymous public search rows. No network or app state."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from battlelog_defense import OutcomeModel, prepare_dataset, _master_tags
from tools.validate_defense import metrics


def dataset(data, season):
    rows = []
    for a, d, win, date in data[season]:
        row = {'日付': date, '勝敗_2': 'Win' if win else 'Lose'}
        for side, team in [('A', a), ('D', d)]:
            row.update(zip([side + i for i in ('1','2','3','4','SP1','SP2')], team))
        rows.append(row)
    return sorted(prepare_dataset(rows, data['strikerList'], data['specialList'])[0],
                  key=lambda b: b.date)


def split(battles, fraction):
    day = battles[int(len(battles)*fraction)].date[:10]
    return [b for b in battles if b.date[:10] < day], [b for b in battles if b.date[:10] >= day]


def visible(team):
    return team[0], team[4:]


def visibility(train, test):
    # Forecast the attacking STRIKER at each slot, without using the hidden defense.
    overall = [Counter() for _ in range(4)]
    groups = defaultdict(lambda: [Counter() for _ in range(4)])
    for b in train:
        for i, c in enumerate(b.attack[:4]):
            overall[i][c] += 1
            groups[visible(b.defense)][i][c] += 1
    losses = []
    for b in test:
        group = groups.get(visible(b.defense))
        if not group:
            continue
        for i, c in enumerate(b.attack[:4]):
            # One bucket for previously unseen characters.
            prior = (overall[i][c]+1)/(len(train)+len(overall[i])+1)
            conditional = (group[i][c]+20*prior)/(sum(group[i].values())+20)
            losses.append(-np.log([prior, conditional]))
    return len(losses)//4, np.mean(losses, axis=0).round(5).tolist() if losses else []


def compare(data, season):
    games = dataset(data, season)
    development, test = split(games, .8)
    train, dev = split(development, .75)
    master = _master_tags(data['strikerList'])
    print(season, len(games), len(train), len(dev), len(test), test[0].date[:10])
    print('visible coverage, unconditional/conditional slot loss', visibility(development, test))
    for label, fit, check in [('dev', train, dev), ('test', development, test)]:
        counts = Counter(b.defense for b in fit)
        for mode, pos, tags in [('base',False,False), ('positions',True,False),
                                ('range_cover',False,True), ('both',True,True)]:
            model = OutcomeModel(positions=pos, range_cover=tags).fit(fit, master)
            p = model.predict(check)
            values = metrics(check, p)
            # Test a conservative estimate for defenses with little direct support.
            w = np.array([min(1, counts[b.defense]/5) for b in check])
            shrunk = metrics(check, w*p+(1-w)*model.base_rate)
            print(label, mode, *(round(x, 6) for x in
                  [values['log_loss'], values['brier'], shrunk['log_loss']]), flush=True)


if __name__ == '__main__':
    data = json.loads(Path(sys.argv[1]).read_text(encoding='utf8'))
    for season in ('s10', 's11', 's12'):
        compare(data, season)
