"""Read-only complete-row equity composition; no model, OCR repair or financial admission."""
import argparse
import json
from datetime import date
from pathlib import Path

from agent.extract import equity_composition, rollforward_ocr
from agent.extract.pdf_text import read_pdf
from agent.metrics.engine import Period


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf',type=Path,required=True)
    parser.add_argument('--ocr-snapshot',type=Path)
    parser.add_argument('--year',type=int,required=True)
    parser.add_argument('--period',choices=['FY','H1','Q1','9M'],default='FY')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--composition-version',type=int,choices=[1,2],default=1)
    args=parser.parse_args(argv)
    if args.output.exists():raise ValueError('Composition report is immutable; choose a new output file')
    pdf=read_pdf(args.pdf,use_ocr=False)
    if args.ocr_snapshot:pdf=rollforward_ocr.from_file(pdf,args.ocr_snapshot)
    month,day={'FY':(12,31),'H1':(6,30),'Q1':(3,31),'9M':(9,30)}[args.period]
    report=equity_composition.inventory(pdf,Period(date(args.year,1,1),date(args.year,month,day),args.period),**({'version':2} if args.composition_version==2 else {}))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x') as stream:json.dump(report,stream,ensure_ascii=False,indent=2);stream.write('\n')
    print('Equity composition candidate windows:',len(report['windows']),'; no financial admission')
    return 0


if __name__=='__main__':raise SystemExit(main())
