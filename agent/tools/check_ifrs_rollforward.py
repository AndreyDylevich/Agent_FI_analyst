"""Общая опись движения долга/аренды закреплённого PDF, без SQLite и схем компании."""
import argparse
import hashlib
import json
import shutil
from datetime import date
from pathlib import Path
from agent import config
from agent.classify import classify_document
from agent.extract.llm import GigaChatProvider,ProviderError
from agent.extract.pdf_text import read_pdf
from agent.extract.rollforward_inventory import run_rollforward_inventory,find_regions,TOPICS
from agent.metrics.engine import Period
from agent.sources.files import MAX_PDF_BYTES,checked_url,download_pdf
from agent.tools.backfill_ifrs import MANIFEST

class NoProvider:
    def extract(self,*args):raise ProviderError('API отключён для cached-only/отсутствующей таблицы')

def main(argv=None):
    companies={c['ticker']:c for c in config.load('watchlist')['companies']}
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker',choices=sorted(companies),required=True)
    parser.add_argument('--year',type=int,required=True)
    parser.add_argument('--topic',choices=TOPICS,default='debt')
    parser.add_argument('--archive',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--cached-only',action='store_true')
    parser.add_argument('--reuse-from',type=Path)
    parser.add_argument('--inventory-version',type=int,choices=[1,2,3,4,5,6,7,8])
    ocr=parser.add_mutually_exclusive_group()
    ocr.add_argument('--ocr-pages',type=Path,help='Неизменённый исходный снимок OCR закреплённого PDF')
    ocr.add_argument('--ocr-archive',type=Path,help='Архив с единственным ocr_original_pages.json этого PDF')
    args=parser.parse_args(argv)
    if args.output.exists() and any(args.output.iterdir()):parser.error('Нужен новый каталог проверки')
    if args.cached_only and not args.reuse_from:parser.error('cached-only требует reuse-from')
    args.output.mkdir(parents=True,exist_ok=True)
    result={'ok':False,'ticker':args.ticker,'topic':args.topic,'financial_audit_complete':False,
        'canonical_values_promoted':False,'comparability_approved':False,'messages_sent':0}
    try:
        entries=[r for r in json.loads(MANIFEST.read_text())['documents'] if r['ticker']==args.ticker and r['expected_year']==args.year]
        if len(entries)!=1:raise ValueError('Нужен единственный закреплённый источник года')
        entry=entries[0];company=companies[args.ticker];expected=entry['pdf_sha256']
        ir=next(p for p in company['ir_pages'] if p['url']==entry['source_page'])
        checked_url(entry['source_url'],set(ir['allowed_hosts']))
        if args.archive:
            originals=sorted(args.archive.rglob(expected+'.pdf'))
            if not originals or any(p.stat().st_size>MAX_PDF_BYTES or hashlib.sha256(p.read_bytes()).hexdigest()!=expected for p in originals):
                raise ValueError('Архив не содержит неизменённый PDF закреплённого SHA256/размера')
            path=args.output/'pdf'/originals[0].name;path.parent.mkdir(exist_ok=True);shutil.copyfile(originals[0],path)
        else:path=Path(download_pdf(entry['source_url'],args.output/'pdf',set(ir['allowed_hosts'])).path)
        pdf=read_pdf(path,use_ocr=False)
        if pdf.sha256!=expected:raise ValueError('Версия PDF изменилась; запрос к модели запрещён')
        from agent.extract.rollforward_ocr import from_file,from_archive
        if args.ocr_pages:pdf=from_file(pdf,args.ocr_pages)
        elif args.ocr_archive:pdf=from_archive(pdf,args.ocr_archive)
        elif args.cached_only and json.loads((args.reuse_from/'rollforward_inventory_check.json').read_text()).get('source_text'):
            pdf=from_file(pdf,args.reuse_from/'pages.json')
        title=classify_document(entry['discovery_hint'],pdf.pages[0].text,recognition='pdf_first_page')
        if (title.doc_type!='ifrs' or title.standard!='IFRS' or title.period_type!='FY' or title.period_end!=f'{args.year}-12-31'
            or title.needs_review or title.basis!='pdf_first_page'):raise ValueError('Тип/год не подтверждены оригинальным титулом')
        period=Period(date(args.year,1,1),date(args.year,12,31),'FY')
        from agent.extract.rollforward_inventory import VERSION
        regions,_=find_regions(pdf,args.topic,period,version=args.inventory_version or VERSION)
        options={'ticker':args.ticker,'entity_token':company.get('document_identity_token',company['legal_name']),
            'period':period,'topic':args.topic,'output':args.output/'inventory','reuse_from':args.reuse_from,'cached_only':args.cached_only,'inventory_version':args.inventory_version}
        if args.cached_only or not regions:result=run_rollforward_inventory(pdf,NoProvider(),**options)
        else:
            with GigaChatProvider.from_env() as provider:result=run_rollforward_inventory(pdf,provider,**options)
        result['source_url']=entry['source_url']
    except Exception as error:result['error']=f'{type(error).__name__}: {error}'
    (args.output/'rollforward_source_check.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str)+'\n')
    print(f"{args.ticker}/{args.topic}: опись {'проверена' if result['ok'] else 'требует проверки'}; канонические статусы не менялись",flush=True)
    return 0 if result['ok'] else 1

if __name__=='__main__':raise SystemExit(main())
