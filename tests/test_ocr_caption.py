"""Буквенная ошибка OCR не разрешает менять число, короткое слово или подпись native."""

import pytest
from agent.extract.pdf_text import Page
from agent.extract.schemas import ocr_caption_is_cited
from tests.test_extraction_schema import payload,parse,TEXT,cite


@pytest.mark.parametrize('name,quote',[
    ('Обязательства по аренде','Обязательства по зренде 100 90'),
    ('Оборотные активы','Оборотные актнвы 400 350'),
])
def test_one_letter_in_long_ocr_word(name,quote):
    assert ocr_caption_is_cited(name,quote)


@pytest.mark.parametrize('name,quote',[
    ('Обязательства по аренде','Обязательства по арендами 100'),
    ('Обязательства по аренде','Обязательства по арен 100'),
    ('Обязательства по аренде','Обязательства по аренде 100'),
    ('Обязательства по аренде','Обязательства по зренде 100; Обязательства по оренде 90'),
    ('Денежные средства до уплаты','Денежные средства по уплаты 100'),
    ('Активы за 2026 год','Активы за 2025 год 100'),
    ('Итого активы','Итого актнвы 100'),
])
def test_ambiguous_short_or_numerical_variation_is_not_tolerated(name,quote):
    assert not ocr_caption_is_cited(name,quote)


@pytest.mark.parametrize('method,number',[('ocr','400'),('native','400'),('ocr','401')])
def test_parser_preserves_original_quote_and_number_rules(method,number):
    text=TEXT.replace('Оборотные активы 400 350','Оборотные актнвы 400  350')
    data=payload();data['facts'][0].update(item_id='current_assets',original_name='Оборотные активы',
        raw_value=number,evidence=cite('Оборотные актнвы 400  350'))
    if method=='ocr' and number=='400':
        result=parse(data,(Page(1,text,method),))
        assert result.facts[0].raw_value=='400' and result.facts[0].from_ocr
        assert 'актнвы' in result.facts[0].evidence.quote
        assert any('одной буквой' in w for w in result.warnings)
    else:
        with pytest.raises(ValueError):parse(data,(Page(1,text,method),))
