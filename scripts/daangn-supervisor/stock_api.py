"""Read-only MUSINSA detail API using the deployed autotune transport.

The local Docker admin connection runs the existing server-side API client;
it neither reads cookies nor changes the running app, orders or backend files.
No browser/DOM fallback is attempted after an API failure.
"""
import json
import os
import re
import subprocess

SOURCE = re.compile(r'^https://www\.musinsa\.com/products/(\d+)/?$')
PREFIX = 'SAMBA_STOCK_API_RESULT:'

# Reuse the same deployed session/headers as MusinsaClient. Restrict the remote
# program to one public detail GET and a compact, non-sensitive JSON result.
PROGRAM = r'''
import asyncio,json
from backend.domain.samba.proxy.musinsa import MusinsaClient,_musinsa_session
async def lookup(pid):
 out={'source':'musinsa_api','requested_goods_no':pid}
 try:
  client=MusinsaClient()
  async with _musinsa_session(15,connect=5) as http:
   response=await asyncio.wait_for(http.get(client.BASE_DETAIL+'/'+pid,headers=client._headers()),20)
   out['http_status']=response.status_code
   if response.status_code==200:
    payload=response.json()
    meta=payload.get('meta') or {}
    data=payload.get('data') or {}
    if not isinstance(data,dict) or not isinstance(meta,dict):raise ValueError('invalid_api_shape')
    price=data.get('goodsPrice') or {}
    if not isinstance(price,dict):raise ValueError('invalid_price_shape')
    out.update(result=meta.get('result'),goods_no=data.get('goodsNo'),
     goods_sale_type=data.get('goodsSaleType'),is_out_of_stock=data.get('isOutOfStock'),
     price_is_sale=price.get('isSale'),is_sale=data.get('isSale'),
     price=price.get('salePrice'),style_no=data.get('styleNo'))
   else:out['blocked']=True
 except Exception as exc:
  out.update(error_type=type(exc).__name__,blocked=True)
 print('SAMBA_STOCK_API_RESULT:'+json.dumps(out,ensure_ascii=False),flush=True)
'''


def classify(expected_url, snapshot):
    expected = SOURCE.fullmatch(expected_url)
    if not expected or not isinstance(snapshot, dict):
        return 'unverified'
    if (snapshot.get('source') != 'musinsa_api' or snapshot.get('http_status') != 200
            or snapshot.get('result') != 'SUCCESS' or snapshot.get('blocked')
            or snapshot.get('error_type')):
        return 'unverified'
    goods_no = snapshot.get('goods_no')
    if type(goods_no) not in (int, str) or str(goods_no) != expected.group(1):
        return 'unverified'
    sale_type = snapshot.get('goods_sale_type')
    out = snapshot.get('is_out_of_stock')
    # Both top-level and price-level isSale may be False for available goods.
    # Autotune's saleStatus also deliberately ignores this price-related flag.
    # A source outage, missing record, reservation or unknown state is not sold.
    if sale_type == 'SOLDOUT' and out is True:
        return 'sold_out'
    price = snapshot.get('price')
    if (sale_type == 'SALE' and out is False
            and type(price) in (int, float) and price > 0):
        return 'available'
    return 'unverified'


class ApiClient:
    request_interval = 0.2  # Same serial minimum as the MUSINSA autotune plugin.
    source_name = 'musinsa_api'

    def __init__(self, runner=None):
        self.runner = runner or subprocess.run

    def snapshot(self, url):
        match = SOURCE.fullmatch(url)
        if not match:
            raise ValueError('invalid_source_url')
        pid = match.group(1)
        command = ['docker', 'exec', '-i', 'local-samba-api-1',
                   '/app/backend/.venv/bin/python', '-']
        result = self.runner(command, input=PROGRAM + '\nasyncio.run(lookup(' + json.dumps(pid) + '))\n',
                             capture_output=True, text=True, encoding='utf-8',
                             timeout=30, shell=False,
                             creationflags=0x08000000 if os.name == 'nt' else 0)
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError('api_transport_failed')
        lines = [line[len(PREFIX):] for line in result.stdout.splitlines() if line.startswith(PREFIX)]
        if len(lines) != 1:
            raise ValueError('invalid_api_result')
        try:
            payload = json.loads(lines[0])
        except (ValueError, TypeError):
            raise ValueError('invalid_api_json') from None
        if not isinstance(payload, dict) or payload.get('source') != self.source_name:
            raise ValueError('invalid_api_result')
        if str(payload.get('requested_goods_no', pid)) != pid:
            raise ValueError('wrong_requested_source')
        if payload.get('http_status') == 200 and str(payload.get('goods_no')) != pid:
            raise ValueError('wrong_api_source')
        return payload

    def close(self):
        pass  # Each bounded read owns its Docker process; no shared service ends.
