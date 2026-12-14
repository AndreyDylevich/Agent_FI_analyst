"""Read-only equity owner/date coverage, without issuer profiles or model calls."""
import argparse
import hashlib
import json
from datetime import date
from pathlib import Path

from agent import config
from agent.extract import equity_coverage, rollforward_ocr
from agent.extract.pdf_text import read_pdf
from agent.metrics.engine import Period


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf', type=Path, required=True)
    parser.add_argument('--ocr-snapshot', type=Path)
    parser.add_argument('--year', type=int, required=True)
    parser.add_argument('--version', type=int, choices=[1, 2, 3, 4, 5], default=1,
                        help='4 adds read-only raw OCR cell addresses; no financial admission')
    parser.add_argument('--period', choices=['FY', 'H1', 'Q1', '9M'], default='FY')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise ValueError('Coverage report is immutable; choose a new output file')
    pdf = read_pdf(args.pdf, use_ocr=False)
    if args.ocr_snapshot:
        pdf = rollforward_ocr.from_file(pdf, args.ocr_snapshot)
    month, day = {'FY': (12, 31), 'H1': (6, 30), 'Q1': (3, 31), '9M': (9, 30)}[args.period]
    period = Period(date(args.year, 1, 1), date(args.year, month, day), args.period)
    items = {k: v for k, v in config.extraction_items().items() if 'equity' in config.source_forms(v)}
    report = equity_coverage.audit(pdf, period, items, version=args.version)
    report['source'] = {'pdf': str(args.pdf), 'pdf_sha256': hashlib.sha256(args.pdf.read_bytes()).hexdigest()}
    if args.ocr_snapshot:
        report['source'].update(raw_ocr_snapshot=str(args.ocr_snapshot),
                               raw_ocr_sha256=hashlib.sha256(args.ocr_snapshot.read_bytes()).hexdigest())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2);stream.write('\n')
    print('Equity source addresses saved; no financial admission:', report['state_counts'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
