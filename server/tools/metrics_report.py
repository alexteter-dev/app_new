import argparse
import json

from server import metrics


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--minutes', type=int, default=60)
    ap.add_argument('--source', default=None)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()
    s = metrics.summary(args.minutes, args.source)
    if args.json:
        print(json.dumps(s, ensure_ascii=False, indent=1))
        return
    print('%-8s %-44s %8s %6s %8s %8s %8s %8s' % ('source', 'name', 'count', 'err', 'p50', 'p95', 'p99', 'max'))
    for r in s['rows']:
        print('%-8s %-44s %8d %6d %8.1f %8.1f %8.1f %8.1f' % (r['source'], r['name'][:44], r['count'], r['errors'],
                                                          r['p50_ms'], r['p95_ms'], r['p99_ms'], r['max_ms']))
    if s['gauges']:
        print()
        for k in sorted(s['gauges']):
            print('%-28s %s' % (k, s['gauges'][k]))


if __name__ == '__main__':
    main()
