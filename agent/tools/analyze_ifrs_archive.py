"""Полный общий конвейер для закреплённого годового PDF из проверенного архива."""

import argparse
import hashlib
import json
import re
from pathlib import Path

from agent.tools.analyze_ifrs import main as analyze
from agent.tools.backfill_ifrs import MANIFEST
from agent.sources.files import MAX_PDF_BYTES


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker',required=True)
    parser.add_argument('--year',required=True,type=int)
    parser.add_argument('--archive',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args(argv)
    entries=[row for row in json.loads(MANIFEST.read_text())['documents']
             if row['ticker']==args.ticker and row['expected_year']==args.year]
    if len(entries)!=1:parser.error('Нужен единственный годовой выпуск из манифеста')
    entry=entries[0];digest=entry.get('pdf_sha256')
    if not isinstance(digest,str) or not re.fullmatch('[0-9a-f]{64}',digest):
        parser.error('Нет закреплённого SHA256 исходного PDF')
    pdf=args.archive/'pdf'/f'{digest}.pdf'
    if (not pdf.is_file() or pdf.stat().st_size>MAX_PDF_BYTES
            or hashlib.sha256(pdf.read_bytes()).hexdigest()!=digest):
        parser.error('Архивный PDF отсутствует, превышает лимит или отличается от закреплённой версии')
    # Обычный анализ сам проверяет контекст, URL, периоды и пустой каталог вывода.
    # Эталоны, схемы конкретного PDF и архивные ответы модели сюда не передаются.
    return analyze([str(pdf),'--ticker',args.ticker,'--year',str(args.year),
                    '--source-url',entry['source_url'],'--output',str(args.output)])


if __name__=='__main__':raise SystemExit(main())
