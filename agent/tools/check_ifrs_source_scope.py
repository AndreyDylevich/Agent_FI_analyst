"""Read-only presentation inventory. No model calls, OCR or financial admission."""
import argparse
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from agent.extract import note_scope, rollforward_ocr, source_scope
from agent.extract.pdf_text import find_sections, read_pdf


def audit(pdf, *, note_scope_version=7):
    ledger=source_scope.inventory(pdf)
    main=source_scope.primary_view(pdf,ledger)
    before,after=find_sections(pdf),note_scope.select_sections(main,version=note_scope_version)
    report={'version':1,'pdf_sha256':pdf.sha256,'physical_pages':len(pdf.pages),
        'recognition_methods':dict(Counter(p.method for p in pdf.pages)),
        'source_presentation_scope':ledger,
        'original_locator_candidates':asdict(before),
        'primary_locator_candidates':asdict(after),
        'excluded_locator_candidates':{k:sorted(set(before.groups[k])-set(after.groups[k])) for k in before.groups},
        f'primary_note_regions_v{note_scope_version}':[asdict(s) for s in note_scope.note_spans(main,version=note_scope_version)],
        'unresolved_pages':sorted({r['page'] for r in ledger['regions'] if r['scope'].startswith('unresolved_')} |
                                  {p.number for p in pdf.pages if p.method=='unreadable'}),
        'candidate_addresses_only':True,'absence_in_source_not_inferred':True,
        'full_source_coverage_accepted':False,'financial_admission':False,'provider_calls':0,'new_ocr_calls':0}
    if note_scope_version>=8:report.update(note_scope_version=note_scope_version,context_topic_candidates=note_scope.context_mentions(main,version=note_scope_version))
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf',type=Path,required=True)
    parser.add_argument('--ocr-snapshot',type=Path)
    parser.add_argument('--note-scope-version',type=int,choices=[7,8],default=7)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    if args.output.exists():raise ValueError('Опись не перезаписывается')
    pdf=read_pdf(args.pdf,use_ocr=False)
    if args.ocr_snapshot:pdf=rollforward_ocr.from_file(pdf,args.ocr_snapshot)
    report=audit(pdf,note_scope_version=args.note_scope_version)
    report['source_pdf_path']=str(args.pdf)
    if args.ocr_snapshot:
        import hashlib
        report['raw_ocr_snapshot']={'path':str(args.ocr_snapshot),
            'file_sha256':hashlib.sha256(args.ocr_snapshot.read_bytes()).hexdigest(),
            'descriptor':rollforward_ocr.descriptor(pdf)}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print('Опись сохранена; финансовая приёмка не выполнялась')
    return 0


if __name__=='__main__':raise SystemExit(main())
