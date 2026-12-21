import copy
import json
import unittest
from datetime import datetime

from app.dingtalk_notifications import summaries
from app.notification_cards import card_body
from app.report_presentation import display_text, markdown_text
from app.store import TZ


class PresentationTests(unittest.TestCase):
    def test_visible_chinese_survives_and_missing_characters_remain_explicit(self):
        self.assertEqual(display_text('中文\ufeff\u200b\u202e：已给建议\x00\r\n 下一步\ufffd'),
                         '中文：已给建议\n下一步〔原文缺字〕')
        self.assertEqual(display_text('a\ud800b'), 'a〔原文缺字〕b')

    def test_media_xml_is_replaced_without_exposing_payload(self):
        text='进展：<?xml version="1.0"?><msg><videomsg aeskey="secret-value"/></msg>待核'
        self.assertEqual(display_text(text),'进展：〔媒体内容，见原始记录〕待核')
        self.assertNotIn('secret-value',display_text(text))
        self.assertEqual(markdown_text('[不应成为链接](https://example.com)'), r'\[不应成为链接\](https://example.com)')

    def test_card_keeps_whole_item_blocks_and_marks_omitted_detail(self):
        blocks = ['#### 重点待跟进']
        for n in range(30):
            blocks.append(f'**事项{n}**\n当前：'+('合成进展。'*12)+f'\n下一步：核对本项结果{n}。')
        card=json.loads(card_body('合成日报\n'+'\n\n'.join(blocks),'https://example.com','a'*32))
        text=card['notification_card']['msgParam']['text']
        self.assertLessEqual(len(text),1800)
        self.assertIn('其余明细',text)
        self.assertIn('详细日报',text)
        for n in range(30):
            if f'**事项{n}**' in text:
                self.assertIn(f'核对本项结果{n}。',text)
        self.assertNotIn('#### 重点待跟进\n\n卡片仅',text)

    def test_detailed_notifications_keep_distinct_fact_next_step_and_owner(self):
        item={'id':'synthetic-detail','title':'合成设备反馈','category':'问题','status':'处理中','owner':'张英',
              'first_seen':'2026-11-04T09:00:00+08:00','last_seen':'2026-11-04T10:00:00+08:00',
              'summary':'动作检查已进行，最终效果仍待核实。','next_step':'张英：张英协调取得同设备复测结果。','evidence':[]}
        snapshot={'items':[item],'period':{'cutoff':'2026-11-04T10:00:00+08:00'},'office_staff':['张英'],
                  'after_sales':{'cases':[{'id':'synthetic-old','company':'大洋','product':'合成坐骑','period':'2026-09',
                       'observed':'历史异常仍待核对。','handling':'已给建议。','next_action':'核对当前结果。',
                       'status':'已给建议','owner':None,'include_in_total':True,'tracking_started_at':'2026-09-01T09:00:00+08:00'}]}}
        before=copy.deepcopy(snapshot)
        value=summaries(snapshot,'https://example.com',datetime(2026,11,4,16,10,tzinfo=TZ))
        self.assertEqual(snapshot,before)
        for text in value.values():
            self.assertIn('当前：动作检查已进行，最终效果仍待核实。',text)
            self.assertIn('下一步：协调取得同设备复测结果。',text)
            self.assertIn('张英 1 项（生产 1、售后 0）',text)
            self.assertIn('资料月份：2026-09',text)
            self.assertNotIn('张英：张英',text)
            self.assertNotIn('今日整理已更新',text)


if __name__ == '__main__':
    unittest.main()
