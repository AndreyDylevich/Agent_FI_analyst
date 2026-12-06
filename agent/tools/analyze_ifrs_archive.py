"""Полный общий конвейер для закреплённого годового PDF из проверенного архива."""

import argparse
import hashlib
import json
import re
import tempfile
from pathlib import Path

from agent import config
from agent.tools.analyze_ifrs import main as analyze
from agent.tools.backfill_ifrs import MANIFEST
from agent.sources.files import MAX_PDF_BYTES,download_pdf


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker',required=True)
    parser.add_argument('--year',required=True,type=int)
    parser.add_argument('--archive',type=Path,help='Без архива скачивается закреплённый официальный выпуск')
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--ocr-dpi',type=int,choices=[320,400],default=320)
    parser.add_argument('--ocr-review',type=Path)
    args=parser.parse_args(argv)
    if args.output.exists() and (not args.output.is_dir() or any(args.output.iterdir())):
        parser.error('Нужен новый/пустой каталог вывода')
    entries=[row for row in json.loads(MANIFEST.read_text())['documents']
             if row['ticker']==args.ticker and row['expected_year']==args.year]
    if len(entries)!=1:parser.error('Нужен единственный годовой выпуск из манифеста')
    entry=entries[0];digest=entry.get('pdf_sha256')
    if not isinstance(digest,str) or not re.fullmatch('[0-9a-f]{64}',digest):
        parser.error('Нет закреплённого SHA256 исходного PDF')
    if args.archive:
        return _analyze(args,entry,args.archive/'pdf'/f'{digest}.pdf',parser)
    companies=[c for c in config.load('watchlist')['companies'] if c['ticker']==args.ticker]
    if len(companies)!=1:parser.error('Неизвестная компания')
    hosts={host for page in companies[0]['ir_pages'] for host in page.get('allowed_hosts',[])}
    with tempfile.TemporaryDirectory(prefix='fi-annual-analysis-') as directory:
        downloaded=download_pdf(entry['source_url'],Path(directory),hosts)
        return _analyze(args,entry,Path(downloaded.path),parser)


def _analyze(args,entry,pdf,parser):
    """Неверная новая версия не передаётся модели независимо от способа получения."""
    if (not pdf.is_file() or pdf.stat().st_size>MAX_PDF_BYTES
            or hashlib.sha256(pdf.read_bytes()).hexdigest()!=entry['pdf_sha256']):
        parser.error('Архивный PDF отсутствует, превышает лимит или отличается от закреплённой версии')
    # Обычный анализ сам проверяет контекст, URL, периоды и пустой каталог вывода.
    # Эталоны, схемы конкретного PDF и архивные ответы модели сюда не передаются.
    options=['--ocr-dpi',str(args.ocr_dpi)] if args.ocr_dpi!=320 else []
    if args.ocr_review:options.extend(['--ocr-review',str(args.ocr_review)])
    return analyze([str(pdf),'--ticker',args.ticker,'--year',str(args.year),
                    '--source-url',entry['source_url'],'--output',str(args.output),*options])


if __name__=='__main__':raise SystemExit(main())
