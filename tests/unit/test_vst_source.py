from decimal import Decimal
from pathlib import Path

import pytest

from app.importers.vst_source import read_source, validate_analysis, mock_prices


SOURCE = Path('docs/NewSample/ไฟล์เช็คสินค้าและสต็อก VST 17-9-2026(No Price).xlsx')




def test_analysis_requires_every_source_row_and_verbatim_evidence():
    rows = [dict(source_id='one', brand_name='Lenovo Com NB', product_code='CODE',
        product_name='ThinkPad Intel Core Ultra 7 32GB RAM 512GB SSD', row_hash='a' * 64)]
    result = {'rows': [{'source_id': 'one', 'row_hash': 'a' * 64, 'attributes': [
        {'key': 'installed_ram_gb', 'value_type': 'number', 'value_json': '32', 'unit': 'GB', 'evidence': '32GB RAM'}]}]}
    assert validate_analysis(rows, result)[0]['attributes']['installed_ram_gb'] == 32
    with pytest.raises(ValueError, match='coverage'):
        validate_analysis(rows, {'rows': []})
    result['rows'][0]['attributes'][0]['evidence'] = '64GB RAM'
    with pytest.raises(ValueError, match='evidence'):
        validate_analysis(rows, result)


def test_mock_profit_reconciles_and_preserves_price_provenance():
    prices = mock_prices('Notebook', 'CODE')
    assert prices['pricing_source'] == 'MOCK'
    assert prices['selling_price'] == prices['purchase_price'] * Decimal('1.10')
    assert prices['profit_amount'] == prices['selling_price'] - prices['purchase_price']
    assert prices['profit_percent'] == Decimal('10')


def test_source_preserves_extra_columns_and_reordered_headers(tmp_path):
    from openpyxl import Workbook
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(['Qty Balance', 'Product Name', 'Product Code', 'Brand Name', 'Refresh Rate'])
    sheet.append([2, 'Monitor', 'PART', 'Lenovo', '144 Hz'])
    path = tmp_path / 'source.xlsx'
    workbook.save(path)
    row = read_source(path)['rows'][0]
    assert row['product_code'] == 'PART'
    assert row['raw_values'] == {'Qty Balance': 2, 'Product Name': 'Monitor',
        'Product Code': 'PART', 'Brand Name': 'Lenovo', 'Refresh Rate': '144 Hz'}


def test_analysis_rejects_invented_part_number():
    row = dict(source_id='one', brand_name='Lenovo', product_code='PART',
        product_name='Monitor', row_hash='a' * 64)
    response = {'rows': [{'source_id': 'one', 'row_hash': row['row_hash'], 'attributes': [
        {'key': 'manufacturer_part_number', 'value_type': 'text', 'value_json': '"FAKE-PART"',
         'unit': None, 'evidence': 'Monitor'}]}]}
    with pytest.raises(ValueError, match='Identity attribute'):
        validate_analysis([row], response)


def test_analysis_accepts_explicit_tb_to_gb_conversion():
    row = dict(source_id='one', brand_name='Lenovo', product_code='PART',
        product_name='SSD 1TB', row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'ssd_gb','value_type':'number','value_json':'1024','unit':'GB','evidence':'SSD 1TB'}]}]}
    assert validate_analysis([row], response)[0]['attributes']['ssd_gb'] == 1024


def test_analysis_accepts_explicit_kva_to_va_conversion():
    row = dict(source_id='one', brand_name='APC', product_code='PART',
        product_name='UPS 5kVA', row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'ups_capacity_va','value_type':'number','value_json':'5000','unit':'VA','evidence':'5kVA'}]}]}
    assert validate_analysis([row], response)[0]['attributes']['ups_capacity_va'] == 5000


@pytest.mark.parametrize('evidence', ['8GB LPDDR5 on board + LPDDR5 8GB', 'DDR4 8GB*2', '8GBx2'])
def test_analysis_sums_explicit_installed_ram_modules(evidence):
    row = dict(source_id='one', brand_name='Asus', product_code='PART',
        product_name=evidence, row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'installed_ram_gb','value_type':'number','value_json':'16','unit':'GB','evidence':evidence}]}]}
    assert validate_analysis([row], response)[0]['attributes']['installed_ram_gb'] == 16


def test_analysis_normalizes_explicit_gigabit_ethernet():
    row = dict(source_id='one',brand_name='Brother',product_code='PART',
        product_name='Gigabit ethernet',row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'ethernet_speed_gbps','value_type':'number','value_json':'1','unit':'Gbps','evidence':'Gigabit ethernet'}]}]}
    assert validate_analysis([row], response)[0]['attributes']['ethernet_speed_gbps'] == 1


def test_analysis_preserves_memory_below_one_gb():
    row = dict(source_id='one',brand_name='Canon',product_code='PART',
        product_name='ram32mb',row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'installed_ram_gb','value_type':'number','value_json':'0.03125','unit':'GB','evidence':'ram32mb'}]}]}
    assert validate_analysis([row], response)[0]['attributes']['installed_ram_gb'] == 0.03125


def test_source_anomaly_does_not_guess_a_replacement_capacity():
    from app.importers.vst_source import source_anomalies
    attributes = {'category':'Desktop','ssd_gb':524288}
    assert source_anomalies(attributes)
    assert attributes['ssd_gb'] == 524288
    assert not source_anomalies({'category':'Desktop','ssd_gb':1024})
    assert source_anomalies({'category':'Desktop'},'Dell 512TBSSD')


def test_analysis_accepts_thousands_of_printed_pages():
    row = dict(source_id='one',brand_name='FujiFilm',product_code='PART',
        product_name='Toner Cartridge (1.4K)',row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'yield_pages','value_type':'number','value_json':'1400','unit':'pages','evidence':'1.4K'}]}]}
    assert validate_analysis([row], response)[0]['attributes']['yield_pages'] == 1400


def test_analysis_accepts_ram_modules_adjacent_to_memory_type():
    row = dict(source_id='one',brand_name='HP',product_code='PART',
        product_name='2x8GBDDR5',row_hash='a'*64)
    response = {'rows':[{'source_id':'one','row_hash':row['row_hash'],'attributes':[
        {'key':'installed_ram_gb','value_type':'number','value_json':'16','unit':'GB','evidence':'2x8GBDDR5'}]}]}
    assert validate_analysis([row], response)[0]['attributes']['installed_ram_gb'] == 16
