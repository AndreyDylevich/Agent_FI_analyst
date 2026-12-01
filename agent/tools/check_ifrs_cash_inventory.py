"""Диагностическая опись всех строк ОДДС закреплённого PDF, без SQLite и разметки компании."""

import argparse
import hashlib
import json
import shutil
from datetime import date
from pathlib import Path

from agent import config
from agent.classify import classify_document
from agent.extract.cash_inventory import run_cash_inventory
from agent.extract.llm import GigaChatProvider,ProviderError
from agent.extract.pdf_text import read_pdf
from agent.metrics.engine import Period
from agent.sources.files import MAX_PDF_BYTES,checked_url,download_pdf
from agent.tools.backfill_ifrs import MANIFEST


class NoProvider:
    def extract(self,*args):raise ProviderError('API модели отключён для cached-only')


def main(argv=None):
    companies={c['ticker']:c for c in config.load('watchlist')['companies']}
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker',choices=sorted(companies),required=True)
    parser.add_argument('--year',type=int,required=True)
    parser.add_argument('--archive',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--cached-only',action='store_true')
    parser.add_argument('--reuse-from',type=Path)
    args=parser.parse_args(argv)
    if args.output.exists() and any(args.output.iterdir()):parser.error('Нужен новый каталог проверки')
    if args.cached_only and not args.reuse_from:parser.error('cached-only требует reuse-from')
    args.output.mkdir(parents=True,exist_ok=True)
    result={'ok':False,'ticker':args.ticker,'financial_audit_complete':False,
        'canonical_values_promoted':False,'comparability_approved':False,'messages_sent':0}
    try:
        entries=[r for r in json.loads(MANIFEST.read_text())['documents'] if r['ticker']==args.ticker and r['expected_year']==args.year]
        if len(entries)!=1:raise ValueError('Нужен единственный закреплённый источник года')
        entry=entries[0];company=companies[args.ticker];expected=entry['pdf_sha256']
        source=next(p for p in company['ir_pages'] if p['url']==entry['source_page'])
        checked_url(entry['source_url'],set(source['allowed_hosts']))
        if args.archive:
            original=args.archive/'pdf'/f'{expected}.pdf'
            if original.stat().st_size>MAX_PDF_BYTES or hashlib.sha256(original.read_bytes()).hexdigest()!=expected:
                raise ValueError('Архивный PDF не соответствует SHA256/размеру закреплённого источника')
            path=args.output/'pdf'/original.name;path.parent.mkdir(exist_ok=True)
            shutil.copyfile(original,path)
        else:
            path=Path(download_pdf(entry['source_url'],args.output/'pdf',set(source['allowed_hosts'])).path)
        pdf=read_pdf(path,use_ocr=False)
        if pdf.sha256!=expected:raise ValueError('Версия PDF изменилась; запрос к модели запрещён')
        title=classify_document(entry['discovery_hint'],pdf.pages[0].text,recognition='pdf_first_page')
        if (title.doc_type!='ifrs' or title.standard!='IFRS' or title.period_type!='FY'
                or title.period_end!=f'{args.year}-12-31' or title.needs_review or title.basis!='pdf_first_page'):
            raise ValueError('Компания/тип/год не подтверждены оригинальным титулом')
        period=Period(date(args.year,1,1),date(args.year,12,31),'FY')
        options={'ticker':args.ticker,'entity_token':company.get('document_identity_token',company['legal_name']),
                 'period':period,'output':args.output/'inventory','reuse_from':args.reuse_from,'cached_only':args.cached_only}
        if args.cached_only:result=run_cash_inventory(pdf,NoProvider(),**options)
        else:
            with GigaChatProvider.from_env() as provider:result=run_cash_inventory(pdf,provider,**options)
        result['source_url']=entry['source_url']
    except Exception as error:
        result['error']=f'{type(error).__name__}: {error}'
    (args.output/'cash_inventory_source_check.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str)+'\n')
    print(f"{args.ticker}: опись {'проверена' if result['ok'] else 'требует проверки'}; полнота финансовой приёмки не объявляется",flush=True)
    return 0 if result['ok'] else 1


if __name__=='__main__':raise SystemExit(main())
