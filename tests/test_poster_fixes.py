"""海报任务回传及长文本排版回归，不调用真实 API。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
from uuid import uuid4

from matplotlib.figure import Figure
from PIL import Image
import requests
import webhook
from bots.daily import parser as daily_parser, renderer as daily
from bots.elec_load import parser as warning_parser
from bots.elec_load.winter import WINTER_EXAMPLE

DAILY = {
    'forecast_date':'2026年12月22日', 'report_date':'2026年12月21日',
    'forecast':[
        {'label':'12月22日(星期二)','value':'11.41','heating_value':'1.82','heating_ratio':'15.9%'},
        {'label':'未来七天','value':'12.02','heating_value':'2.22','heating_ratio':'18.8%'},
        {'label':'预警信息','value':'预计明天最大负荷创冬季新高','is_alert':True},
    ],
    'review':[{'date':'12月20日(星期日)','actual':'11.08','forecast':'11.55','accuracy':'95.8%',
               'reason':'雪停转晴后体感温度回升影响，叠加周日居民负荷非常规下降。'}],
}
ROOT = Path(__file__).resolve().parents[2]/'_temp'/'poster_fix_tests'


class PosterRepairTests(unittest.TestCase):
    def test_long_text_grows_rows_without_dropping_characters(self):
        text='降雪停止后气温回升，居民及工业取暖负荷低于预期，叠加周末生产节奏变化。'*6
        layout=daily._cell_layout(text,daily.rv_cw[4],daily.REASON_FONT_PX)
        self.assertEqual(''.join(layout['lines']),text)
        self.assertGreater(layout['height'],daily.RV_ROW)
        arr=daily._pil_cell(text,daily.rv_cw[4],layout['height'],daily.REASON_FONT_PX,daily.DARK,'#FFFFFF')
        self.assertEqual(arr.shape[:2],(layout['height'],daily.rv_cw[4]))
        with self.assertRaises(ValueError):
            daily._pil_cell(text,daily.rv_cw[4],daily.RV_ROW,daily.REASON_FONT_PX,daily.DARK,'#FFFFFF')

    def test_daily_render_is_larger_for_long_reason_and_alert(self):
        data=deepcopy(DAILY)
        data['forecast'][-1]['value']='预计最大负荷创冬季新高，请关注持续降温及采暖负荷变化。'*6
        data['review'][0]['reason']*=5
        images=[]
        original=Figure.savefig
        def save(figure,*args,**kwargs):
            target=io.BytesIO(); original(figure,target,format='png',dpi=100)
            with Image.open(target) as im: images.append(im.size)
        with patch.object(Figure,'savefig',save):
            daily.render_daily_png(data,str(Path(__file__).resolve().parents[1]/'output'/'not_written.png'))
        self.assertEqual(images[0][0],1925)
        self.assertGreater(images[0][1],2420)
        self.assertGreaterEqual(daily.ALERT_FONT_PX,50)
        self.assertEqual(sum(daily.rv_cw),daily.TBL_W)

    def test_webhook_acknowledges_before_network_for_both_bots(self):
        for mode in ('daily','elec_load'):
            body={'header':{'event_type':'im.message.receive_v1'},'event':{'sender':{'sender_type':'user'},'message':{'chat_id':'test','chat_type':'group','message_id':'poster-'+mode,'mentions':[{'key':'@_user_1'}],'message_type':'text','content':json.dumps({'text':'@_user_1 测试输入'})}}}
            class Request:
                async def json(self): return body
            bg=webhook.BackgroundTasks()
            with patch.object(webhook,'get_token',side_effect=AssertionError('请求线程不应联网')):
                response=asyncio.run(webhook._handle_webhook(Request(),bg,mode))
            self.assertEqual(response.status_code,200)
            self.assertEqual(len(bg.tasks),1)
            self.assertIs(bg.tasks[0].func,webhook.process_in_background)

    def test_warning_failure_replies_with_warning_token(self):
        with patch.object(webhook,'get_token',return_value='warning-token') as get, patch.object(webhook,'send_message') as send, patch.object(webhook,'parse_elec_load',side_effect=TimeoutError('read timed out')):
            webhook.process_in_background('输入','test','elec_load')
        self.assertTrue(get.call_args.kwargs['elec_load'])
        self.assertFalse(get.call_args.kwargs['weekly'])
        last=send.call_args.args
        self.assertEqual(last[3],'warning-token')
        self.assertIn('解析数据',last[2]['text'])
        self.assertIn('超时',last[2]['text'])

    def test_success_uses_unique_job_and_cleans_up(self):
        paths=[]
        def render(data,output_path):
            paths.append(output_path); Path(output_path).write_bytes(b'test-image');return output_path
        with patch.object(webhook,'POSTER_TEMP_ROOT',ROOT), patch.object(webhook,'get_token',return_value='warning-token'), patch.object(webhook,'parse_elec_load',return_value=deepcopy(WINTER_EXAMPLE)), patch.object(webhook,'render_elec_load_png',side_effect=render), patch.object(webhook,'upload_image',return_value='image-key'), patch.object(webhook,'send_message') as send:
            for _ in range(2): webhook.process_in_background('输入','test','elec_load')
        self.assertNotEqual(paths[0],paths[1])
        self.assertTrue(all(not Path(p).exists() for p in paths))
        self.assertFalse(ROOT.exists())
        self.assertEqual(sum(c.args[1]=='image' for c in send.call_args_list),2)

    def test_upload_failure_is_reported_and_output_is_cleaned(self):
        def render(data,output_path):
            Path(output_path).write_bytes(b'test-image');return output_path
        with patch.object(webhook,'POSTER_TEMP_ROOT',ROOT), patch.object(webhook,'get_token',return_value='warning-token'), patch.object(webhook,'parse_elec_load',return_value={}), patch.object(webhook,'render_elec_load_png',side_effect=render), patch.object(webhook,'upload_image',side_effect=ValueError('飞书拒绝图片')), patch.object(webhook,'send_message') as send:
            webhook.process_in_background('输入','test','elec_load')
        self.assertIn('上传图片失败',send.call_args.args[2]['text'])
        self.assertFalse(ROOT.exists())

    def test_feishu_error_code_is_not_silently_ignored(self):
        response=Mock(); response.json.return_value={'code':230001,'msg':'权限不足'}
        with patch.object(webhook.requests,'post',return_value=response):
            with self.assertRaisesRegex(ValueError,'权限不足'):
                webhook.send_message('test','text',{'text':'test'},'test-token')

    def test_api_timeouts_are_explicit_and_not_retried(self):
        for module in (daily_parser,warning_parser):
            with patch.object(module,'OpenAI') as sdk:
                sdk.return_value.chat.completions.create.side_effect=TimeoutError('test timeout')
                parse=module.parse_daily_report if module is daily_parser else module.parse_elec_load
                with self.assertRaises(TimeoutError): parse('输入')
                self.assertEqual(sdk.call_args.kwargs['timeout'],60.0)
                self.assertEqual(sdk.call_args.kwargs['max_retries'],0)
                self.assertEqual(sdk.return_value.chat.completions.create.call_count,1)

    def test_truncated_daily_model_response_is_rejected(self):
        reply=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(DAILY)),finish_reason='length')])
        with patch.object(daily_parser,'OpenAI') as sdk:
            sdk.return_value.chat.completions.create.return_value=reply
            with self.assertRaisesRegex(ValueError,'未完整'):
                daily_parser.parse_daily_report('输入')

    def _full_pipeline(self, concurrent=False):
        """接口模拟，实际执行两个解析器、绘图及任务清理，检查 PNG 和回传归属。"""
        warning=deepcopy(WINTER_EXAMPLE)
        warning.update(report_date='2026年11月25日',date_label='11月25日',next_date_label='11月25日',
                       today_max_company='10.30',today_max_grid='12.93',winter_max_company='10.31',
                       prev_max_company='10.31',prev_max_grid='12.95',next_max_company='10.15',next_max_grid='12.75')
        warning['note']='今年度冬以来，公司经营区最大负荷未创新高；分省看，3个省级电网累计9次创冬季新高，其中甘肃（3次）、宁夏（2次）、西藏（4次）；3个省级电网累计8次创历史新高，其中甘肃（3次）、宁夏（1次）、西藏（4次）。'
        warning['coal'].update(date_label='11月24日',import_price='1282',import_price_change='-14',port_price='1004',port_price_change='-2')
        warning_text=('2026年11月25日，公司经营区和全国最大负荷分别为10.30、12.93亿千瓦，当日削峰数据均暂无。'
                      '度冬以来最大负荷分别为10.31、12.99亿千瓦，公司经营区最大削峰35.0万千瓦，全国暂无；整体创冬季新高次数均为0次。'
                      '前一日最大负荷分别为10.31、12.95亿千瓦，预计11月25日最大负荷分别为10.15、12.75亿千瓦。'+warning['note']+
                      '电煤统计截至11月24日，国网含蒙西电煤可用32天，较上期不变；进口电煤Q7000K采购价格指数1282元/吨，较上期下降14元/吨；秦皇岛港5500大卡下水煤现货平仓价1004元/吨，较上期下降2元/吨。')
        # 截图中的报送日期和预测日期相同，这里保留输入以测试传输链路；不声称模型已核实日期。
        daily_text=('2026年12月21日报送，预测22日最大负荷11.41亿千瓦，取暖负荷1.82亿千瓦，占比15.9%；'
                    '未来七天最大负荷12.02亿千瓦，取暖负荷2.22亿千瓦，占比18.8%。预警：预计明天最大负荷创冬季新高。'
                    '12月20日实际11.08亿千瓦，预测11.55亿千瓦，准确率95.8%。偏差原因：'+DAILY['review'][0]['reason'])
        clients=[]
        for data in (DAILY,warning):
            reply=SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',message=SimpleNamespace(content=json.dumps(data,ensure_ascii=False)))])
            client=Mock(); client.chat.completions.create.return_value=reply;clients.append(client)
        uploads=[]
        def upload(path,token):
            with Image.open(path) as image:
                image.load(); uploads.append((token,image.size,str(path)))
            return 'mock-'+token
        def token(**kwargs):
            return 'warning-token' if kwargs.get('elec_load') else 'daily-token'
        with ExitStack() as stack:
            stack.enter_context(patch.object(daily_parser,'OpenAI',return_value=clients[0]))
            stack.enter_context(patch.object(warning_parser,'OpenAI',return_value=clients[1]))
            stack.enter_context(patch.object(webhook,'get_token',side_effect=token))
            stack.enter_context(patch.object(webhook,'POSTER_TEMP_ROOT',ROOT))
            stack.enter_context(patch.object(webhook,'upload_image',side_effect=upload))
            send=stack.enter_context(patch.object(webhook,'send_message'))
            stack.enter_context(patch.object(webhook.requests,'post',side_effect=AssertionError('本地测试禁止真实联网')))
            jobs=[(daily_text,'daily-chat','daily'),(warning_text,'warning-chat','elec_load')]
            if concurrent:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures=[pool.submit(webhook.process_in_background,*args) for args in jobs]
                    for future in futures: future.result(timeout=30)
            else:
                for text,chat_id,mode in jobs:
                    body={'header':{'event_type':'im.message.receive_v1'},'event':{'sender':{'sender_type':'user'},'message':{'chat_id':chat_id,'chat_type':'group','message_id':uuid4().hex,'mentions':[{'key':'@_user_1'}],'message_type':'text','content':json.dumps({'text':'@_user_1 '+text})}}}
                    class Request:
                        async def json(self): return body
                    bg=webhook.BackgroundTasks()
                    self.assertEqual(asyncio.run(webhook._handle_webhook(Request(),bg,mode)).status_code,200)
                    asyncio.run(bg())
            image_messages=[c.args for c in send.call_args_list if c.args[1]=='image']
            self.assertEqual(len(image_messages),2)
            for chat_id,_,content,credential in image_messages:
                self.assertEqual(credential,'warning-token' if chat_id=='warning-chat' else 'daily-token')
                self.assertEqual(content['image_key'],'mock-'+credential)
            self.assertFalse(any('❌' in c.args[2].get('text','') for c in send.call_args_list))
        self.assertEqual(len(uploads),2)
        self.assertEqual({t:size[0] for t,size,p in uploads},{'daily-token':1925,'warning-token':1920})
        self.assertTrue(all(size[1]>=2420 for t,size,p in uploads))
        self.assertTrue(all(not Path(p).exists() for t,size,p in uploads))
        self.assertFalse(ROOT.exists())
        self.assertEqual(clients[0].chat.completions.create.call_args.kwargs['messages'][1]['content'],daily_text)
        self.assertIn(warning_text,clients[1].chat.completions.create.call_args.kwargs['messages'][1]['content'])

    def test_complete_message_to_image_pipeline(self):
        self._full_pipeline()

    def test_two_concurrent_posters_use_separate_files(self):
        self._full_pipeline(concurrent=True)


if __name__=='__main__': unittest.main()
